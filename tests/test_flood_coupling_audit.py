"""Audit tests: Live StormScope → NYC flood coupling, dry gating, Historical Ida monotonicity, step-index plumbing.

Units used throughout: rain mm/hr, depth m, time = 10-minute frame index (Historical 0..144, Live 0..n-1).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pytest

from forcing import live_stormscope as lss
from forcing.live_stormscope import (
    flood_depth_from_rain,
    sewer_blockage_gain,
    sewer_capacity_mm_hr,
)

NYC_CENTER = (-74.00, 40.70)  # lon, lat of the injected storm
N_STEPS = 19  # interactive 3 h preset


# ───────────────────────────── helpers ─────────────────────────────
def zr_mm_hr(dbz: float) -> float:
    """Independent Marshall–Palmer-style Z = 200 R^1.6 (mm/hr); matches the production conversion."""
    return float((10.0 ** (dbz / 10.0) / 200.0) ** (1.0 / 1.6))


def _fake_stormscope(peak_dbz: float, *, n: int = N_STEPS, center=NYC_CENTER, sigma: float = 0.06, ramp: int = 3) -> dict[str, Any]:
    lons = np.linspace(-75.5, -72.5, 300, dtype=np.float32)
    lats = np.linspace(39.8, 41.6, 180, dtype=np.float32)
    L, B = np.meshgrid(lons, lats)  # rows = latitude (south → north) exactly like the production canvas
    blob = np.exp(-(((L - center[0]) / sigma) ** 2 + ((B - center[1]) / sigma) ** 2))
    radar = np.zeros((n, len(lats), len(lons)), dtype=np.float32)
    for t in range(n):
        radar[t] = peak_dbz * blob * min(1.0, t / ramp)
    radar[radar < 10.0] = 0.0
    precip = np.where(radar >= 10.0, np.clip((10.0 ** (radar / 10.0) / 200.0) ** 0.625, 0.0, 80.0), 0.0).astype(np.float32)
    return {
        "engine": "TEST fake StormScope",
        "lons": lons,
        "lats": lats,
        "radar_dbz": radar,
        "precip_mmhr": precip,
        "n_steps": n,
        "lead_minutes": [10 * i for i in range(n)],
        "valid_time_utc": "2026-12-09T20:00:00+00:00",
        "dry_clear": False,  # NWS-derived flag must not matter
        "latency_ms": 1.0,
    }


@pytest.fixture()
def live_scene(monkeypatch):
    """Factory: build the Live scene from an injected StormScope field + controlled NWS/tide conditions."""
    import forecast.stormscope_nowcast as snc

    def build(peak_dbz: float, *, sewer: int = 0, tide_m: float = 0.55, nws_dry: bool = False, **kw):
        ss = _fake_stormscope(peak_dbz, **kw)
        monkeypatch.setattr(snc, "generate_nowcast_frames", lambda **_k: ss)
        cond = {
            "ok": True, "source": "test", "qpf_mmhr": 0.0, "qpf_in_hr": 0.0, "qpf_hourly": [0.0] * 25,
            "observed_tide_m": tide_m, "radar_dbz_now": 0.0, "dry_clear": nws_dry, "short_forecast": "test",
            "temp_c": 5.0, "alerts": [], "live_weather_summary": "test", "nws_headline": "test",
        }
        monkeypatch.setattr(lss, "fetch_live_nyc_conditions", lambda **_k: cond)
        return lss.build_live_stormscope_scene(sewer_clogging=sewer, allow_network=False, force_refresh=True)

    return build


def _peak_depth(scene: dict[str, Any]) -> float:
    return max((max(c["h_hourly"]) for c in scene["flood_cells"]), default=0.0)


# ───────────────────── depth model: units, limits, monotonicity ─────────────────────
def test_depth_model_zero_rain_is_exactly_dry_even_with_high_tide() -> None:
    d = flood_depth_from_rain(np.zeros((N_STEPS, 4, 4)), dt_h=1 / 6, clog_pct=60, tide_m=2.0)
    assert float(d.max()) == 0.0, "tide / sewer load alone must never create ponding (no phantom water)"


def test_depth_model_t0_is_dry_and_series_is_finite() -> None:
    r = np.full((N_STEPS, 3, 3), 60.0)
    d = flood_depth_from_rain(r, dt_h=1 / 6)
    assert np.all(d[0] == 0.0) and np.isfinite(d).all()
    assert (np.diff(d[:, 0, 0]) >= -1e-9).all(), "constant heavy rain → depth non-decreasing"


def test_depth_model_nan_rain_does_not_poison_state() -> None:
    r = np.full((6, 2, 2), 50.0)
    r[2, 0, 0] = np.nan
    d = flood_depth_from_rain(r, dt_h=1 / 6)
    assert np.isfinite(d).all()


def test_depth_monotone_in_rain_sewer_and_tide() -> None:
    def peak(rain: float, clog: float = 0.0, tide: float = 0.0) -> float:
        return float(flood_depth_from_rain(np.full((N_STEPS, 1, 1), rain), dt_h=1 / 6, clog_pct=clog, tide_m=tide).max())

    rains = [peak(r) for r in (10, 25, 45, 60, 80)]
    assert all(b > a for a, b in zip(rains, rains[1:])), rains
    sewers = [peak(45, c) for c in (0, 30, 60)]
    assert all(b > a for a, b in zip(sewers, sewers[1:])), sewers
    tides = [peak(45, 0, t) for t in (0.0, 1.0, 1.8)]
    assert all(b >= a for a, b in zip(tides, tides[1:])) and tides[-1] > tides[0], tides
    assert sewer_capacity_mm_hr(0) == pytest.approx(44.5)  # 1.75 in/hr NYC DEP design inlet rate
    assert sewer_capacity_mm_hr(60) < sewer_capacity_mm_hr(30) < sewer_capacity_mm_hr(0)


def test_depth_model_is_time_step_consistent() -> None:
    """Same storm sampled at 10-min vs hourly steps must give the same peak depth (dt-aware, not per-step constants): 12×10 min == 2×1 h of accumulation."""
    fine = float(flood_depth_from_rain(np.full((13, 1, 1), 60.0), dt_h=1 / 6).max())
    coarse = float(flood_depth_from_rain(np.full((3, 1, 1), 60.0), dt_h=1.0).max())
    assert coarse == pytest.approx(fine, rel=0.1)


def test_sewer_blockage_gain_bounds() -> None:
    assert sewer_blockage_gain(0) == 1.0
    assert 1.0 < sewer_blockage_gain(30) < sewer_blockage_gain(60) <= 1.3


# ───────────────────────── Live: StormScope → NYC flood coupling ─────────────────────────
def test_live_rain_unit_orientation_and_series_length(live_scene) -> None:
    scene = live_scene(50.0)
    expected = zr_mm_hr(50.0)  # ≈ 48 mm/hr at the storm core
    assert scene["live_status"]["lead_minutes"] == [10 * i for i in range(N_STEPS)]
    # series are one value per 10-min lead, NOT stretched to 145 steps
    assert all(len(c["h_hourly"]) == N_STEPS for c in scene["flood_cells"])
    cell = max(scene["flood_cells"], key=lambda c: max(c["precip_mmhr_hourly"]))
    assert max(cell["precip_mmhr_hourly"]) == pytest.approx(expected, rel=0.35), "mm/hr unit chain broken"
    assert abs(cell["lon"] - NYC_CENTER[0]) < 0.04 and abs(cell["lat"] - NYC_CENTER[1]) < 0.04, "lat/lon orientation flipped"
    # the telemetry pill series is the StormScope NYC mean (mm/hr), time-varying, and in/hr = mm/hr / 25.4
    ls = scene["live_status"]
    rain = ls["qpf_mmhr_hourly"]
    assert rain[0] == 0.0 and rain[-1] > 0.0 and len(rain) == N_STEPS
    assert ls["qpf_in_hr_hourly"][-1] == pytest.approx(rain[-1] / 25.4, abs=1e-3)
    assert scene["hydrograph"]["rain_mmhr"] == rain
    assert scene["hydrograph"]["surge_m"] == [pytest.approx(0.55, abs=1e-6)] * N_STEPS  # observed tide, no invented surge


def test_live_depth_follows_timestep_rain(live_scene) -> None:
    scene = live_scene(52.0)
    cell = max(scene["flood_cells"], key=lambda c: max(c["h_hourly"]))
    h, p = cell["h_hourly"], cell["precip_mmhr_hourly"]
    assert h[0] == 0.0
    first_rain = next(i for i, v in enumerate(p) if v > 1.0)
    assert all(v == 0.0 for v in h[: first_rain + 1]), "depth must lag rain by one step, never lead it"
    assert h[-1] > h[first_rain + 1] > 0.0
    assert max(h) <= lss.MAX_DEPTH_M and all(math.isfinite(v) for v in h)


def test_live_dry_baseline_has_zero_phantom_flooding(live_scene) -> None:
    scene = live_scene(0.0)
    ls = scene["live_status"]
    assert ls["dry_clear"] is True
    assert _peak_depth(scene) == 0.0
    assert all(max(c["susceptibility_hourly"]) == 0.0 for c in scene["flood_cells"])
    assert max(scene["hydrograph"]["rain_mmhr"]) == 0.0 and ls["qpf_in_hr"] == 0.0
    assert not [a for a in scene["assets"] if (a.get("peak_depth_m") or 0) > 0]


def test_live_nws_dry_flag_cannot_veto_stormscope_rain(live_scene) -> None:
    scene = live_scene(50.0, nws_dry=True)
    assert scene["live_status"]["dry_clear"] is False
    assert _peak_depth(scene) > 0.0


def test_live_no_phantom_depth_from_tide_away_from_rain(live_scene) -> None:
    scene = live_scene(50.0, tide_m=1.8, sigma=0.04)
    far = [c for c in scene["flood_cells"] if abs(c["lon"] - NYC_CENTER[0]) > 0.22 or abs(c["lat"] - NYC_CENTER[1]) > 0.17]
    assert far, "test grid must contain cells away from the storm"
    assert max(max(c["h_hourly"]) for c in far) == 0.0
    assert max(max(c["susceptibility_hourly"]) for c in far) == 0.0


def test_live_peak_depth_monotone_in_rain_intensity(live_scene) -> None:
    peaks = [_peak_depth(live_scene(d)) for d in (38.0, 45.0, 50.0, 55.0)]
    assert peaks[0] < peaks[1] < peaks[2] < peaks[3], peaks


def test_live_peak_depth_monotone_in_sewer_load(live_scene) -> None:
    peaks = [_peak_depth(live_scene(46.0, sewer=s)) for s in (0, 30, 60)]
    assert peaks[0] < peaks[1] < peaks[2], peaks


def test_live_scene_has_no_nan(live_scene) -> None:
    scene = live_scene(50.0, sewer=30)

    def walk(o: Any) -> None:
        if isinstance(o, float):
            assert math.isfinite(o)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)

    walk(scene["flood_cells"])
    walk(scene["hydrograph"])
    walk(scene["live_status"])


def test_nowcast_flood_depth_raster_matches_flood_cell_physics() -> None:
    """The Flood Depth raster layer and the flood cells must use the same rain→depth model."""
    from forecast.stormscope_nowcast import nyc_flood_depth_cube

    lons = np.linspace(-75.5, -72.5, 120, dtype=np.float32)
    lats = np.linspace(39.8, 41.6, 80, dtype=np.float32)
    rain = np.zeros((N_STEPS, 80, 120), dtype=np.float32)
    rain[3:, :, :] = 50.0
    depth, _lo, _la = nyc_flood_depth_cube(rain, lons, lats, n=16)
    assert depth.shape == (N_STEPS, 16, 16) and np.isfinite(depth).all()
    assert float(depth[:3].max()) == 0.0
    assert float(depth[-1].max()) > float(depth[4].max()) > 0.0
    dry, _, _ = nyc_flood_depth_cube(np.zeros_like(rain), lons, lats, n=16)
    assert float(dry.max()) == 0.0


# ───────────────── step-index plumbing (cuOpt / Cosmos / series length) ─────────────────
def test_nearest_cell_depth_keeps_live_native_length() -> None:
    from api import server as S

    cells = [{"lon": -74.0, "lat": 40.7, "h_hourly": [0.0] * 9 + [0.4] * 10}]
    out = S._nearest_cell_depth_hourly(-74.0, 40.7, cells)
    assert len(out) == N_STEPS and out[8] == 0.0 and out[9] == pytest.approx(0.4), "live series must not be stretched over 24 h"
    hourly = [{"lon": -74.0, "lat": 40.7, "h_hourly": [0.0] * 25}]
    assert len(S._nearest_cell_depth_hourly(-74.0, 40.7, hourly)) == S.HIST_N_STEPS


def _uniform_cells(series: list[float]) -> list[dict[str, Any]]:
    return [
        {"lon": float(lo), "lat": float(la), "h_hourly": list(series)}
        for lo in np.linspace(-74.25, -73.70, 6)
        for la in np.linspace(40.50, 40.90, 6)
    ]


def test_cuopt_step_indexes_ten_minute_frames_and_is_monotone() -> None:
    from optimization.cuopt_routing import solve_flood_aware_dispatch

    series = [0.0] * 145
    for i in range(145):  # ramp to a 0.60 m flood peaking at T+14h10m (step 85)
        series[i] = round(0.60 * max(0.0, 1.0 - abs(i - 85) / 85.0), 4)
    cells = _uniform_cells(series)
    blocked = {}
    for step in (0, 44, 85):  # T+0, T+7h20m, Peak T+14h10m
        r = solve_flood_aware_dispatch(hour=min(24, step // 6), step=step, flood_cells=cells, vehicle_type="ambulance", solver_backend="cpu_fallback")
        blocked[step] = r["blocked_segments_count"]
        assert r["step"] == step and r["lead_minutes"] == step * 10
    assert blocked[0] <= blocked[44] <= blocked[85], blocked
    assert blocked[85] > blocked[0], blocked
    # a heavier vehicle tolerates more water → never more blocked edges than the ambulance
    heavy = solve_flood_aware_dispatch(hour=14, step=85, flood_cells=cells, vehicle_type="swift_water_truck", solver_backend="cpu_fallback")
    assert heavy["blocked_segments_count"] <= blocked[85]


def test_cuopt_legacy_hour_maps_to_ten_minute_frame() -> None:
    from optimization.cuopt_routing import _hour_depth

    cell = {"h_hourly": [float(i) for i in range(145)]}
    assert _hour_depth(cell, 14) == 84.0, "hour 14 on a 145-frame series is frame 84 (was silently frame 14 = T+2h20m)"
    assert _hour_depth(cell, 14, step=85) == 85.0
    assert _hour_depth({"h_hourly": [float(i) for i in range(25)]}, 14) == 14.0  # legacy hourly series unchanged


def test_routing_and_cosmos_requests_accept_ten_minute_step() -> None:
    from api.server import CosmosAnalyzeRequest, RoutingOptimizeRequest

    assert RoutingOptimizeRequest(step=85).step == 85
    assert CosmosAnalyzeRequest(step=85).step == 85
    with pytest.raises(Exception):
        RoutingOptimizeRequest(step=500)


# ───────────────────────── Historical Ida (S01/S06/S07, P10/P50/P90, sewer 0/30/60) ─────────────────────────
@pytest.fixture(scope="module")
def ida():
    from api import server as S

    cache: dict[tuple, dict[str, Any]] = {}

    def get(scenario: str = "S01", quantile: str = "P50", sewer: int = 0) -> dict[str, Any]:
        key = (scenario, quantile, sewer)
        if key not in cache:
            cache[key] = S._build_cockpit_payload(
                event_id="ida_2021", scenario=scenario, quantile=quantile, hour=14, sewer_clogging=sewer, mode="historical"
            )
        return cache[key]

    return get


def _cell_peak_at(scene: dict[str, Any], step: int) -> float:
    return max(c["h_hourly"][step] for c in scene["flood_cells"])


def _wet_assets(scene: dict[str, Any], step: int, kinds=("subway", "hospital", "substation")) -> int:
    return sum(
        1 for a in scene["assets"]
        if str(a.get("type")) in kinds and (a.get("depth_hourly") or [0.0] * 145)[step] >= 0.15
    )


STEPS = (0, 44, 85)  # T+0, T+7h20m, Peak T+14h10m


def test_ida_t0_is_dry_and_depth_rises_to_peak(ida) -> None:
    sc = ida()
    assert all(len(c["h_hourly"]) == 145 for c in sc["flood_cells"])
    d0, d44, d85 = (_cell_peak_at(sc, s) for s in STEPS)
    assert d0 == 0.0, "no phantom baseline water at T+0"
    assert 0.0 < d44 < d85
    assert sc["kpis"]["peak_depth_m"] >= d85 > 0.0
    assert sc["kpis"]["peak_depth_m"] < 4.0, "peak must not sit on the clip ceiling"


@pytest.mark.parametrize("step", STEPS)
def test_ida_depth_and_breaches_monotone_in_quantile(ida, step) -> None:
    peaks = [_cell_peak_at(ida(quantile=q), step) for q in ("P10", "P50", "P90")]
    wet = [_wet_assets(ida(quantile=q), step) for q in ("P10", "P50", "P90")]
    if step == 0:
        assert peaks == [0.0, 0.0, 0.0]
    else:
        assert peaks[0] < peaks[1] < peaks[2], peaks
    assert wet[0] <= wet[1] <= wet[2], wet


@pytest.mark.parametrize("step", STEPS)
def test_ida_depth_breaches_arterials_monotone_in_sewer_load(ida, step) -> None:
    scenes = [ida(sewer=s) for s in (0, 30, 60)]
    peaks = [_cell_peak_at(sc, step) for sc in scenes]
    wet = [_wet_assets(sc, step) for sc in scenes]
    art = [(sc["kpis"]["flooded_arterials_by_step"] or [0] * 145)[step] for sc in scenes]
    if step:
        assert peaks[0] < peaks[1] < peaks[2], peaks
    assert wet[0] <= wet[1] <= wet[2], wet
    assert art[0] <= art[1] <= art[2], art
    totals = [sc["kpis"]["flooded_arterials_total"] for sc in scenes]
    assert totals[0] <= totals[1] <= totals[2]


def test_ida_green_infrastructure_reduces_depth(ida) -> None:
    gi, no_gi = ida(scenario="S06"), ida(scenario="S07")
    assert _cell_peak_at(gi, 85) < _cell_peak_at(no_gi, 85)
    assert _wet_assets(gi, 85) <= _wet_assets(no_gi, 85)


def test_ida_unsupported_quantile_is_rejected_not_downgraded() -> None:
    from fastapi.testclient import TestClient

    from api.server import create_app

    r = TestClient(create_app()).get("/api/scene", params={"event_id": "ida_2021", "quantile": "P99"})
    assert r.status_code == 400, "P99 must not silently become P50"


def test_ida_triage_ranking_is_depth_sorted_and_monotone(ida) -> None:
    def triage(sc: dict[str, Any], step: int) -> list[tuple[str, float]]:
        rows = [
            (a["id"], float((a.get("depth_hourly") or [0.0] * 145)[step]))
            for a in sc["assets"]
            if str(a.get("type")) in ("subway", "hospital", "substation")
        ]
        return sorted([r for r in rows if r[1] >= 0.15], key=lambda r: -r[1])

    for step in (44, 85):
        ranks = [triage(ida(sewer=s), step) for s in (0, 30, 60)]
        assert [len(r) for r in ranks] == sorted(len(r) for r in ranks)
        for r in ranks:
            assert [d for _i, d in r] == sorted((d for _i, d in r), reverse=True)
        # an asset flooded at lower load stays flooded at higher load
        assert {i for i, _ in ranks[0]} <= {i for i, _ in ranks[1]} <= {i for i, _ in ranks[2]}


def test_ida_cuopt_dispatch_responds_to_depth_over_time(ida) -> None:
    from optimization.cuopt_routing import solve_flood_aware_dispatch

    cells = ida(quantile="P90", sewer=60)["flood_cells"]
    blocked = []
    for step in STEPS:
        r = solve_flood_aware_dispatch(hour=min(24, step // 6), step=step, flood_cells=cells, vehicle_type="ambulance", solver_backend="cpu_fallback")
        blocked.append(r["blocked_segments_count"])
    assert blocked[0] <= blocked[1] <= blocked[2], blocked
    low = solve_flood_aware_dispatch(hour=14, step=85, flood_cells=ida(quantile="P10", sewer=0)["flood_cells"], solver_backend="cpu_fallback")
    assert low["blocked_segments_count"] <= blocked[2]


# ───────────────────── Live cockpit payload: arterials / breaches ─────────────────────
def _live_cockpit(monkeypatch, peak_dbz: float, sewer: int = 0, tide_m: float = 0.55) -> dict[str, Any]:
    import forecast.stormscope_nowcast as snc
    import ingestion.nyc_311 as n311
    from api import server as S

    ss = _fake_stormscope(peak_dbz)
    monkeypatch.setattr(snc, "generate_nowcast_frames", lambda **_k: ss)
    cond = {
        "ok": True, "source": "test", "qpf_mmhr": 0.0, "qpf_in_hr": 0.0, "qpf_hourly": [0.0] * 25, "observed_tide_m": tide_m,
        "radar_dbz_now": 0.0, "dry_clear": False, "short_forecast": "test", "temp_c": 5.0, "alerts": [],
        "live_weather_summary": "test", "nws_headline": "test",
    }
    monkeypatch.setattr(lss, "fetch_live_nyc_conditions", lambda **_k: cond)
    monkeypatch.setattr(n311, "fetch_flood_311_reports", lambda **_k: {"type": "FeatureCollection", "features": [], "n_reports": 0})
    lss._LIVE_SCENE_CACHE.clear()
    return S._build_cockpit_payload(event_id="live", mode="live", sewer_clogging=sewer)


def test_live_cockpit_dry_has_no_arterials_or_breaches(monkeypatch) -> None:
    sc = _live_cockpit(monkeypatch, 0.0)
    assert sc["live_status"]["dry_clear"] is True
    assert [a for a in sc["assets"] if a.get("type") == "road"] == []
    assert sc["kpis"]["flooded_arterials_total"] == 0
    assert sc["compromised_roads_geojson"]["features"] == []
    assert max(max(a.get("depth_hourly") or [0.0]) for a in sc["assets"]) == 0.0


def test_live_cockpit_arterials_scale_with_rain_and_sewer(monkeypatch) -> None:
    light = _live_cockpit(monkeypatch, 40.0)
    heavy = _live_cockpit(monkeypatch, 55.0)
    heavy_sewer = _live_cockpit(monkeypatch, 55.0, sewer=60)
    for sc in (light, heavy, heavy_sewer):
        roads = [a for a in sc["assets"] if a.get("type") == "road"]
        assert all(len(a["depth_hourly"]) == N_STEPS for a in roads), "road series must follow the 10-min live frame count"
        by = sc["kpis"]["flooded_arterials_by_step"]
        assert by == sorted(by) or by[-1] >= by[0]
    tot = [sc["kpis"]["flooded_arterials_total"] for sc in (light, heavy, heavy_sewer)]
    assert tot[0] <= tot[1] <= tot[2], tot
    assert _peak_depth(light) < _peak_depth(heavy) < _peak_depth(heavy_sewer)


# ───────────────────────────── Cosmos response over the Ida timeline ─────────────────────────────
def test_offline_cosmos_preset_depth_is_monotone_to_the_ida_peak(monkeypatch) -> None:
    """The env-gated OFFLINE preset model (not the real VLM) must still be storm-hour monotone."""
    monkeypatch.setenv("COSMOS_ALLOW_DETERMINISTIC", "1")
    from vision.cosmos_transit_monitor import TRANSIT_CAMERAS, CosmosTransitAnalyzer

    an = CosmosTransitAnalyzer(prefer_live=False)
    means = []
    for step in STEPS:  # T+0, T+7h20m, Peak T+14h10m → hours 0, 7, 14
        ds = [an.analyze(c, hour=step // 6).estimated_depth_m for c in TRANSIT_CAMERAS]
        means.append(sum(ds) / len(ds))
    assert means[0] < means[1] < means[2], means


def test_cosmos_endpoint_maps_ten_minute_step_to_storm_hour(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import vision.cosmos_frames as F
    import vision.cosmos_reason2_vlm as V
    import vision.cosmos_transit_monitor as M
    from api.server import create_app

    seen: list[tuple[int, str]] = []
    frame = M.VideoFramePacket(index=0, timestamp_s=0.0, timestamp_label="00:00", rgb=np.zeros((32, 32, 3), np.uint8))
    monkeypatch.setattr(
        F, "acquire_frames",
        lambda **k: {"frames": [frame], "source_type": "archived_ida_footage", "source_label": "t", "source_ref": "t", "acquire_ms": 0.0},
    )
    monkeypatch.setattr(V, "load_cosmos_reason2_2b", lambda **k: {})
    monkeypatch.setattr(V, "release_cosmos_vram", lambda: {"released": True, "freed_mib": 0.0})
    monkeypatch.setattr(M, "analyze_video_frames", lambda fr, *, camera_id, hour, **k: seen.append((int(hour), camera_id)) or [])
    c = TestClient(create_app())
    for step, hour in ((0, 0), (44, 7), (85, 14)):
        assert c.post("/api/cosmos/analyze", json={"step": step}).status_code == 200
        assert seen[-1][0] == hour, (step, seen)
