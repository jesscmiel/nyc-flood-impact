"""Flood-aware cuOpt dispatch: impedance law, NYC graph, API, CPU fallback."""

from __future__ import annotations

import math

import numpy as np
import pytest
from fastapi.testclient import TestClient

from api.server import create_app
from optimization.cuopt_routing import (
    BLOCKED_WEIGHT,
    CUOPT_AVAILABLE,
    DEFAULT_SOLVER_BACKEND,
    HOSPITAL_IDS,
    VEHICLE_H_MAX,
    annotate_edge_weights,
    edge_travel_minutes,
    load_emergency_road_graph,
    solve_flood_aware_dispatch,
)

ROOT_KEYS = (
    "solver_backend",
    "routes",
    "total_eta_min",
    "dry_baseline_eta_min",
    "detour_delay_min",
    "blocked_segments_count",
    "rerouted_orders",
    "infeasible_orders",
    "impact_summary",
    "blocked_corridors",
)


def _dry_grid() -> list[dict]:
    cells = []
    for lon in np.linspace(-74.16, -73.75, 8):
        for lat in np.linspace(40.54, 40.88, 8):
            cells.append({"lon": float(lon), "lat": float(lat), "h_hourly": [0.01] * 25})
    return cells


def _storm_cells(spikes: list[tuple[float, float, float]], *, hour: int = 14) -> list[dict]:
    cells = _dry_grid()
    for lon, lat, depth in spikes:
        series = [0.02] * 25
        series[hour] = depth
        cells.append({"lon": lon, "lat": lat, "h_hourly": series})
    return cells


def test_impedance_law_matches_spec() -> None:
    dry, blocked = edge_travel_minutes(10.0, 0.04, 0.25)
    assert blocked is False
    assert dry == pytest.approx(10.0)

    wet, blocked = edge_travel_minutes(10.0, 0.125, 0.25)
    assert blocked is False
    # t_dry * (1 + 4.5 * (h / h_max)^2) = 10 * (1 + 4.5 * 0.25) = 21.25
    assert wet == pytest.approx(21.25)

    weight, blocked = edge_travel_minutes(10.0, 0.25, 0.25)
    assert blocked is True
    assert weight == pytest.approx(BLOCKED_WEIGHT)


def test_emergency_graph_is_connected_and_cached(tmp_path) -> None:
    graph = load_emergency_road_graph(tmp_path, refresh=True)
    cache = tmp_path / "outputs" / "cache" / "nyc_emergency_road_graph.json"
    assert cache.exists()
    blob = cache.read_text(encoding="utf-8")
    for token in (
        "FDR Drive",
        "West Side Hwy",
        "Canal St",
        "Chambers St",
        "125th St",
        "BQE",
        "Gowanus",
        "Red Hook",
        "Atlantic Ave",
        "Flatbush Ave",
        "Long Island Expy",
        "Queens Blvd",
        "Northern Blvd",
        "Flushing",
        "Cross Bronx",
        "Major Deegan",
        "Verrazzano",
        "Bellevue Hospital",
        "NYU Langone",
        "Woodhull",
        "Coney Island Hospital",
        "Elmhurst Hospital",
    ):
        assert token in blob, token
    assert len(graph["depots"]) == 4
    assert len(graph["hospitals"]) == 5
    assert len(graph["nodes"]) >= 60
    # Both directions of every arterial.
    assert len(graph["edges"]) == len(set((e["u"], e["v"]) for e in graph["edges"]))
    assert all(e["t_dry_min"] > 0 for e in graph["edges"])


def test_deep_water_blocks_ambulance_but_not_swift_water() -> None:
    graph = load_emergency_road_graph(refresh=False)
    red_hook = next(e for e in graph["edges"] if e["u"] == "red_hook_yard" and e["v"] == "gowanus_3rd")
    lon, lat = red_hook["midpoint"]
    cells = _storm_cells([(lon, lat, 0.50)])
    ambulance = annotate_edge_weights(graph, cells, hour=14, vehicle_type="ambulance")
    swift = annotate_edge_weights(graph, cells, hour=14, vehicle_type="swift_water_truck")
    amb_edge = next(e for e in ambulance if e["id"] == red_hook["id"])
    swift_edge = next(e for e in swift if e["id"] == red_hook["id"])
    assert amb_edge["blocked"] is True
    assert amb_edge["weight_min"] == pytest.approx(BLOCKED_WEIGHT)
    assert swift_edge["blocked"] is False
    assert swift_edge["weight_min"] > swift_edge["t_dry_min"]
    assert swift_edge["depth_m"] == pytest.approx(0.50, abs=0.05)


def _fdr_closure_cells() -> list[dict]:
    """Close FDR between Houston and 23rd. Bellevue stays reachable via 34th / 125th."""
    graph = load_emergency_road_graph(refresh=False)
    spikes = [
        (edge["midpoint"][0], edge["midpoint"][1], 0.40)
        for edge in graph["edges"]
        if edge["u"] == "fdr_houston" and edge["v"] == "fdr_23"
    ]
    return _storm_cells(spikes)


def test_cpu_fallback_routes_hospitals_and_reports_detour() -> None:
    result = solve_flood_aware_dispatch(
        hour=14,
        flood_cells=_fdr_closure_cells(),
        vehicle_type="ambulance",
        solver_backend="cpu_fallback",
    )
    for key in ROOT_KEYS:
        assert key in result
    assert result["solver_backend"] == "cpu_fallback"
    assert result["h_max_m"] == VEHICLE_H_MAX["ambulance"]
    assert result["blocked_segments_count"] >= 1
    assert any(c["name"] == "FDR Drive" for c in result["blocked_corridors"])
    assert result["detour_delay_min"] > 0.5
    assert result["infeasible_orders"] == []
    served = {oid for route in result["routes"] for oid in route["order_ids"]}
    assert served == set(HOSPITAL_IDS)
    assert result["hospitals_reachable_pct"] == pytest.approx(100.0)
    for route in result["routes"]:
        assert len(route["coordinates"]) >= 2
        assert all(len(pt) == 2 for pt in route["coordinates"])
        assert math.isfinite(route["eta_min"])
        assert route["eta_min"] < 1_000
    assert "flood detour" in result["impact_summary"]
    assert "hospitals reachable" in result["impact_summary"]
    assert result["total_eta_min"] > result["dry_baseline_eta_min"]


def test_citywide_flood_marks_orders_infeasible() -> None:
    cells = []
    for lon in np.linspace(-74.20, -73.70, 6):
        for lat in np.linspace(40.50, 40.90, 6):
            cells.append({"lon": float(lon), "lat": float(lat), "h_hourly": [1.5] * 25})
    result = solve_flood_aware_dispatch(
        hour=14,
        flood_cells=cells,
        vehicle_type="ambulance",
        solver_backend="cpu_fallback",
    )
    assert result["routes"] == []
    assert len(result["infeasible_orders"]) == len(HOSPITAL_IDS)
    assert result["blocked_segments_count"] > 10


def test_default_backend_matches_cuopt_install() -> None:
    if CUOPT_AVAILABLE:
        assert DEFAULT_SOLVER_BACKEND == "nvidia_cuopt_gpu"
    else:
        assert DEFAULT_SOLVER_BACKEND == "cpu_fallback"


@pytest.mark.skipif(not CUOPT_AVAILABLE, reason="cuopt-cu13 is not installed")
def test_rtx4090_cuopt_solves_ambulance_dispatch() -> None:
    import torch
    from cuopt import distance_engine, routing

    assert routing is not None and distance_engine is not None
    if not torch.cuda.is_available():
        import pytest

        pytest.skip("CUDA runtime unavailable in this environment")
    result = solve_flood_aware_dispatch(
        hour=14,
        flood_cells=_fdr_closure_cells(),
        vehicle_type="ambulance",
    )
    if result.get("solver_backend") != "nvidia_cuopt_gpu":
        import pytest

        pytest.skip(f"cuOpt GPU backend unavailable: {result.get('gpu_error')}")
    assert result["solver_backend"] == "nvidia_cuopt_gpu", result.get("gpu_error")
    assert result["matrix_source"] == "cuopt.distance_engine.WaypointMatrix"
    assert result["routes"]
    assert all(len(route["coordinates"]) >= 2 for route in result["routes"])
    assert result["infeasible_orders"] == []


def test_api_routing_optimize() -> None:
    client = TestClient(create_app())
    response = client.post(
        "/api/routing/optimize",
        json={
            "event_id": "ida_2021",
            "mode": "historical",
            "scenario": "S01",
            "quantile": "P50",
            "sewer_clogging": 0,
            "hour": 14,
            "vehicle_type": "ambulance",
            "apply_active_intervention": True,
        },
    )
    assert response.status_code == 200, response.text[:500]
    body = response.json()
    for key in ROOT_KEYS:
        assert key in body
    assert body["event_id"] == "ida_2021"
    assert body["hour"] == 14
    assert body["vehicle_type"] == "ambulance"
    assert body["apply_active_intervention"] is True
    assert body["solver_backend"] in {"nvidia_cuopt_gpu", "cpu_fallback"}
    assert isinstance(body["routes"], list)
    assert "min flood detour" in body["impact_summary"]

    bad = client.post("/api/routing/optimize", json={"vehicle_type": "helicopter", "hour": 14})
    assert bad.status_code == 422
