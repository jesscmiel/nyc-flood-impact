"""Flood-aware FDNY / EMS / DEP dispatch on the NYC emergency arterial graph.

Default solver on the RTX 4090 is NVIDIA cuOpt (``cuopt-cu13``):

    pip install --extra-index-url=https://pypi.nvidia.com cuopt-cu13

``cuopt.distance_engine.WaypointMatrix`` builds the GPU transit-time matrix
from the time-dependent SFINCS depth field, and ``cuopt.routing.Solve``
assigns multi-vehicle routes. Workstations and CI images without cuOpt use
``solver_backend="cpu_fallback"`` (SciPy MILP assignment + NetworkX / SciPy
Dijkstra). That fallback is never the default when ``cuopt`` imports.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

REPO_ROOT = Path(__file__).resolve().parents[2]
GRAPH_CACHE_REL = "outputs/cache/nyc_emergency_road_graph.json"
GRAPH_VERSION = 1

BLOCKED_WEIGHT = 1.0e7
WET_ONSET_M = 0.05
PENALTY_COEFF = 4.5
DEEP_FLOOD_M = 0.30
REACHABLE_WEIGHT = BLOCKED_WEIGHT * 0.5

VEHICLE_H_MAX: dict[str, float] = {
    "ambulance": 0.25,
    "swift_water_truck": 0.65,
    "dep_pump_truck": 0.45,
}

# Highway / bridge / tunnel design speeds (km/h). Arterials are slower.
_SPEED_KMH = {"highway": 72.0, "bridge": 56.0, "arterial": 36.0}

# (id, name, lon, lat, kind, borough)
_NODES: list[tuple[str, str, float, float, str, str]] = [
    ("wsh_battery", "West Side Hwy & Battery", -74.0172, 40.7030, "arterial", "manhattan"),
    ("wsh_chambers", "West Side Hwy & Chambers", -74.0148, 40.7158, "arterial", "manhattan"),
    ("wsh_canal", "West Side Hwy & Canal", -74.0122, 40.7262, "arterial", "manhattan"),
    ("wsh_34", "West Side Hwy & 34th", -74.0068, 40.7552, "arterial", "manhattan"),
    ("wsh_59", "West Side Hwy & 59th", -73.9985, 40.7715, "arterial", "manhattan"),
    ("wsh_125", "Henry Hudson Pkwy & 125th", -73.9582, 40.8182, "arterial", "manhattan"),
    ("trans_manhattan", "Trans-Manhattan Expressway", -73.9380, 40.8455, "arterial", "manhattan"),
    ("125_adam", "125th St & Adam Clayton Powell", -73.9468, 40.8108, "arterial", "manhattan"),
    ("125_fdr", "125th St & FDR Drive", -73.9320, 40.8040, "arterial", "manhattan"),
    ("fdr_96", "FDR Drive & 96th", -73.9515, 40.7855, "arterial", "manhattan"),
    ("fdr_59", "FDR Drive & 59th", -73.9605, 40.7605, "arterial", "manhattan"),
    ("fdr_34", "FDR Drive & 34th", -73.9720, 40.7445, "arterial", "manhattan"),
    ("fdr_23", "FDR Drive & 23rd", -73.9748, 40.7365, "arterial", "manhattan"),
    ("bellevue", "Bellevue Hospital", -73.9752, 40.7392, "hospital", "manhattan"),
    ("nyu_langone", "NYU Langone", -73.9742, 40.7421, "hospital", "manhattan"),
    ("fdr_houston", "FDR Drive & Houston", -73.9778, 40.7208, "arterial", "manhattan"),
    ("fdr_south", "FDR Drive & South St", -74.0045, 40.7012, "arterial", "manhattan"),
    ("canal_west", "Canal St & Hudson", -74.0088, 40.7230, "arterial", "manhattan"),
    ("canal_broadway", "Canal St subway", -74.0012, 40.7186, "pump", "manhattan"),
    ("canal_essex", "Canal St & Essex", -73.9902, 40.7155, "arterial", "manhattan"),
    ("chambers_broadway", "Chambers St & Broadway", -74.0060, 40.7150, "arterial", "manhattan"),
    ("chambers_centre", "Chambers St & Centre", -74.0015, 40.7134, "arterial", "manhattan"),
    ("lower_manhattan_ems", "FDNY EMS Station 4 — Lower Manhattan", -74.0068, 40.7108, "depot", "manhattan"),
    ("brooklyn_bridge_m", "Brooklyn Bridge — Manhattan plaza", -74.0042, 40.7062, "arterial", "manhattan"),
    ("manhattan_bridge_m", "Manhattan Bridge — Manhattan plaza", -73.9906, 40.7072, "arterial", "manhattan"),
    ("battery_tunnel_m", "Hugh L. Carey Tunnel — Manhattan portal", -74.0132, 40.7012, "arterial", "manhattan"),
    ("williamsburg_m", "Williamsburg Bridge — Manhattan plaza", -73.9730, 40.7135, "arterial", "manhattan"),
    ("les_shelter", "Henry Street Settlement shelter", -73.9865, 40.7138, "shelter", "manhattan"),
    ("south_ferry_sub", "South Ferry subway / Whitehall substation", -74.0130, 40.7015, "pump", "manhattan"),
    ("brooklyn_bridge_bk", "Brooklyn Bridge — Brooklyn plaza", -73.9935, 40.7010, "arterial", "brooklyn"),
    ("manhattan_bridge_bk", "Manhattan Bridge — Brooklyn plaza", -73.9872, 40.7038, "arterial", "brooklyn"),
    ("williamsburg_bk", "Williamsburg Bridge — Brooklyn plaza", -73.9605, 40.7100, "arterial", "brooklyn"),
    ("bqe_brooklyn_hts", "BQE — Brooklyn Heights", -73.9978, 40.6968, "arterial", "brooklyn"),
    ("battery_tunnel_bk", "Hugh L. Carey Tunnel — Brooklyn portal", -74.0145, 40.6928, "arterial", "brooklyn"),
    ("bqe_atlantic", "BQE & Atlantic Ave", -73.9905, 40.6880, "arterial", "brooklyn"),
    ("atlantic_flatbush", "Atlantic Ave & Flatbush Ave", -73.9778, 40.6842, "arterial", "brooklyn"),
    ("atlantic_woodhull", "Atlantic Ave & Franklin", -73.9500, 40.6865, "arterial", "brooklyn"),
    ("woodhull", "NYC Health + Hospitals/Woodhull", -73.9428, 40.6992, "hospital", "brooklyn"),
    ("flatbush_church", "Flatbush Ave & Church Ave", -73.9495, 40.6505, "arterial", "brooklyn"),
    ("flatbush_kings", "Flatbush Ave & Kings Hwy", -73.9585, 40.6295, "arterial", "brooklyn"),
    ("coney_hospital", "Coney Island Hospital", -73.9752, 40.5858, "hospital", "brooklyn"),
    ("bqe_gowanus", "BQE — Gowanus", -73.9988, 40.6788, "arterial", "brooklyn"),
    ("gowanus_3rd", "Gowanus 3rd Ave pump / Smith-9th", -73.9892, 40.6745, "pump", "brooklyn"),
    ("red_hook_yard", "DEP Gowanus / Red Hook Yard", -74.0095, 40.6748, "depot", "brooklyn"),
    ("hamilton_bqe", "Hamilton Ave & BQE", -74.0075, 40.6725, "arterial", "brooklyn"),
    ("red_hook_shelter", "Red Hook Recreation Center shelter", -74.0022, 40.6728, "shelter", "brooklyn"),
    ("bqe_sunset", "Gowanus Expy — Sunset Park", -74.0165, 40.6555, "arterial", "brooklyn"),
    ("verrazzano_bk", "Verrazzano-Narrows Bridge — Brooklyn", -74.0385, 40.6065, "arterial", "brooklyn"),
    ("qmt_m", "Queens-Midtown Tunnel — Manhattan portal", -73.9685, 40.7455, "arterial", "manhattan"),
    ("qmt_q", "Queens-Midtown Tunnel — Queens portal", -73.9515, 40.7428, "arterial", "queens"),
    ("bqe_lic", "BQE — Long Island City", -73.9485, 40.7485, "arterial", "queens"),
    ("lic_depot", "DEP Long Island City Depot", -73.9385, 40.7488, "depot", "queens"),
    ("lie_vandam", "Long Island Expy & Van Dam", -73.9335, 40.7410, "arterial", "queens"),
    ("lie_woodhaven", "Long Island Expy & Woodhaven", -73.8635, 40.7345, "arterial", "queens"),
    ("qblvd_sunnyside", "Queens Blvd — Sunnyside", -73.9245, 40.7435, "arterial", "queens"),
    ("qblvd_elmhurst", "Queens Blvd & Broadway", -73.8815, 40.7372, "arterial", "queens"),
    ("elmhurst_hospital", "Elmhurst Hospital", -73.8802, 40.7450, "hospital", "queens"),
    ("northern_queensboro", "Northern Blvd & Queensboro Plaza", -73.9375, 40.7555, "arterial", "queens"),
    ("northern_woodside", "Northern Blvd — Woodside", -73.9025, 40.7535, "arterial", "queens"),
    ("flushing_main", "Flushing–Main St subway", -73.8305, 40.7595, "pump", "queens"),
    ("flushing_shelter", "Flushing Armory shelter", -73.8335, 40.7635, "shelter", "queens"),
    ("bqe_astoria", "BQE — Astoria", -73.9280, 40.7685, "arterial", "queens"),
    ("rfk_queens", "RFK Bridge — Queens", -73.9215, 40.7795, "arterial", "queens"),
    ("rfk_bronx", "RFK Bridge — Bronx", -73.9185, 40.8035, "arterial", "bronx"),
    ("major_deegan_138", "Major Deegan & 138th", -73.9305, 40.8105, "arterial", "bronx"),
    ("south_bronx_hub", "FDNY EMS South Bronx Hub", -73.9180, 40.8168, "depot", "bronx"),
    ("cross_bronx_deegan", "Cross Bronx & Major Deegan", -73.9245, 40.8345, "arterial", "bronx"),
    ("cross_bronx_3rd", "Cross Bronx & 3rd Ave", -73.9055, 40.8315, "arterial", "bronx"),
    ("hunts_point_sub", "Hunts Point substation pump", -73.8865, 40.8120, "pump", "bronx"),
    ("verrazzano_si", "Verrazzano-Narrows Bridge — Staten Island", -74.0555, 40.6055, "arterial", "staten_island"),
    ("sie_lily", "Staten Island Expy & Lily Pond", -74.0710, 40.5945, "arterial", "staten_island"),
    ("si_east_shore", "Staten Island East Shore pump", -74.0780, 40.5785, "pump", "staten_island"),
]

# Undirected segments. Each becomes a pair of directed edges.
_SEGMENTS: list[tuple[str, str, str, str]] = [
    ("wsh_battery", "wsh_chambers", "West Side Hwy", "highway"),
    ("wsh_chambers", "wsh_canal", "West Side Hwy", "highway"),
    ("wsh_canal", "wsh_34", "West Side Hwy", "highway"),
    ("wsh_34", "wsh_59", "West Side Hwy", "highway"),
    ("wsh_59", "wsh_125", "Henry Hudson Pkwy", "highway"),
    ("wsh_125", "trans_manhattan", "Trans-Manhattan Expressway", "highway"),
    ("trans_manhattan", "cross_bronx_deegan", "Cross Bronx Expy", "highway"),
    ("wsh_125", "125_adam", "125th St", "arterial"),
    ("125_adam", "125_fdr", "125th St", "arterial"),
    ("125_fdr", "fdr_96", "FDR Drive", "highway"),
    ("fdr_96", "fdr_59", "FDR Drive", "highway"),
    ("fdr_59", "fdr_34", "FDR Drive", "highway"),
    ("fdr_34", "fdr_23", "FDR Drive", "highway"),
    ("fdr_23", "fdr_houston", "FDR Drive", "highway"),
    ("fdr_houston", "fdr_south", "FDR Drive", "highway"),
    ("fdr_south", "wsh_battery", "Battery Park Underpass", "arterial"),
    ("fdr_23", "bellevue", "Bellevue Hospital approach", "arterial"),
    ("fdr_34", "nyu_langone", "NYU Langone approach", "arterial"),
    ("wsh_canal", "canal_west", "Canal St", "arterial"),
    ("canal_west", "canal_broadway", "Canal St", "arterial"),
    ("canal_broadway", "canal_essex", "Canal St", "arterial"),
    ("canal_essex", "fdr_houston", "Canal St", "arterial"),
    ("canal_essex", "manhattan_bridge_m", "Manhattan Bridge approach", "arterial"),
    ("wsh_chambers", "chambers_broadway", "Chambers St", "arterial"),
    ("chambers_broadway", "chambers_centre", "Chambers St", "arterial"),
    ("chambers_centre", "brooklyn_bridge_m", "Chambers St", "arterial"),
    ("chambers_centre", "lower_manhattan_ems", "FDNY EMS Station 4 spur", "arterial"),
    ("lower_manhattan_ems", "fdr_south", "Park Row", "arterial"),
    ("fdr_south", "brooklyn_bridge_m", "Brooklyn Bridge approach", "arterial"),
    ("fdr_south", "battery_tunnel_m", "Hugh L. Carey Tunnel approach", "arterial"),
    ("wsh_battery", "battery_tunnel_m", "West St", "arterial"),
    ("wsh_battery", "south_ferry_sub", "South Ferry approach", "arterial"),
    ("fdr_south", "south_ferry_sub", "South St", "arterial"),
    ("fdr_houston", "williamsburg_m", "Delancey St", "arterial"),
    ("williamsburg_m", "les_shelter", "Henry St", "arterial"),
    ("brooklyn_bridge_m", "brooklyn_bridge_bk", "Brooklyn Bridge", "bridge"),
    ("manhattan_bridge_m", "manhattan_bridge_bk", "Manhattan Bridge", "bridge"),
    ("battery_tunnel_m", "battery_tunnel_bk", "Hugh L. Carey Tunnel", "bridge"),
    ("williamsburg_m", "williamsburg_bk", "Williamsburg Bridge", "bridge"),
    ("fdr_34", "qmt_m", "Queens-Midtown Tunnel approach", "arterial"),
    ("qmt_m", "qmt_q", "Queens-Midtown Tunnel", "bridge"),
    ("fdr_59", "northern_queensboro", "Queensboro Bridge", "bridge"),
    ("125_fdr", "rfk_queens", "RFK Bridge", "bridge"),
    ("rfk_queens", "rfk_bronx", "RFK Bridge", "bridge"),
    ("brooklyn_bridge_bk", "bqe_brooklyn_hts", "BQE", "highway"),
    ("manhattan_bridge_bk", "bqe_brooklyn_hts", "Flatbush Ave", "arterial"),
    ("bqe_brooklyn_hts", "battery_tunnel_bk", "BQE", "highway"),
    ("bqe_brooklyn_hts", "bqe_atlantic", "BQE", "highway"),
    ("bqe_atlantic", "bqe_gowanus", "BQE", "highway"),
    ("bqe_gowanus", "hamilton_bqe", "BQE", "highway"),
    ("hamilton_bqe", "battery_tunnel_bk", "Hamilton Ave", "arterial"),
    ("hamilton_bqe", "red_hook_yard", "Van Brunt St", "arterial"),
    ("red_hook_yard", "gowanus_3rd", "Creamer St", "arterial"),
    ("gowanus_3rd", "bqe_gowanus", "3rd Ave", "arterial"),
    ("gowanus_3rd", "red_hook_shelter", "Mill St", "arterial"),
    ("bqe_atlantic", "atlantic_flatbush", "Atlantic Ave", "arterial"),
    ("atlantic_flatbush", "atlantic_woodhull", "Atlantic Ave", "arterial"),
    ("atlantic_woodhull", "woodhull", "Flushing Ave", "arterial"),
    ("atlantic_flatbush", "flatbush_church", "Flatbush Ave", "arterial"),
    ("flatbush_church", "flatbush_kings", "Flatbush Ave", "arterial"),
    ("flatbush_kings", "coney_hospital", "Ocean Pkwy", "arterial"),
    ("bqe_gowanus", "bqe_sunset", "Gowanus Expy", "highway"),
    ("bqe_sunset", "verrazzano_bk", "Gowanus Expy", "highway"),
    ("williamsburg_bk", "woodhull", "Broadway", "arterial"),
    ("williamsburg_bk", "bqe_lic", "BQE", "highway"),
    ("qmt_q", "bqe_lic", "BQE", "highway"),
    ("bqe_lic", "lic_depot", "Borden Ave", "arterial"),
    ("lic_depot", "lie_vandam", "Long Island Expy", "highway"),
    ("lie_vandam", "lie_woodhaven", "Long Island Expy", "highway"),
    ("bqe_lic", "qblvd_sunnyside", "Queens Blvd", "arterial"),
    ("qblvd_sunnyside", "qblvd_elmhurst", "Queens Blvd", "arterial"),
    ("qblvd_elmhurst", "elmhurst_hospital", "Broadway", "arterial"),
    ("qblvd_elmhurst", "lie_woodhaven", "Woodhaven Blvd", "arterial"),
    ("bqe_lic", "northern_queensboro", "Northern Blvd", "arterial"),
    ("northern_queensboro", "northern_woodside", "Northern Blvd", "arterial"),
    ("northern_woodside", "flushing_main", "Northern Blvd", "arterial"),
    ("flushing_main", "flushing_shelter", "Main St", "arterial"),
    ("northern_woodside", "elmhurst_hospital", "Roosevelt Ave", "arterial"),
    ("bqe_lic", "bqe_astoria", "BQE", "highway"),
    ("bqe_astoria", "rfk_queens", "Grand Central Pkwy", "highway"),
    ("rfk_bronx", "major_deegan_138", "Major Deegan Expy", "highway"),
    ("major_deegan_138", "south_bronx_hub", "3rd Ave", "arterial"),
    ("major_deegan_138", "cross_bronx_deegan", "Major Deegan Expy", "highway"),
    ("cross_bronx_deegan", "cross_bronx_3rd", "Cross Bronx Expy", "highway"),
    ("cross_bronx_3rd", "hunts_point_sub", "Bruckner Expy", "highway"),
    ("south_bronx_hub", "hunts_point_sub", "Bruckner Expy", "highway"),
    ("verrazzano_bk", "verrazzano_si", "Verrazzano-Narrows Bridge", "bridge"),
    ("verrazzano_si", "sie_lily", "Staten Island Expy", "highway"),
    ("sie_lily", "si_east_shore", "Father Capodanno Blvd", "arterial"),
]

DEPOT_IDS: tuple[str, ...] = (
    "lower_manhattan_ems",
    "red_hook_yard",
    "lic_depot",
    "south_bronx_hub",
)
HOSPITAL_IDS: tuple[str, ...] = (
    "bellevue",
    "nyu_langone",
    "woodhull",
    "coney_hospital",
    "elmhurst_hospital",
)
PUMP_IDS: tuple[str, ...] = (
    "canal_broadway",
    "gowanus_3rd",
    "flushing_main",
    "hunts_point_sub",
    "south_ferry_sub",
    "si_east_shore",
)
SHELTER_IDS: tuple[str, ...] = (
    "les_shelter",
    "red_hook_shelter",
    "flushing_shelter",
)
ORDERS_BY_VEHICLE: dict[str, tuple[str, ...]] = {
    "ambulance": HOSPITAL_IDS,
    "swift_water_truck": HOSPITAL_IDS + PUMP_IDS,
    "dep_pump_truck": PUMP_IDS + SHELTER_IDS,
}

# Local footprint of the desk's active Red Hook / Gowanus berm. Zero anchors
# keep the IDW correction from bleeding across the whole city.
_ACTIVE_INTERVENTION_CORE: list[dict[str, float]] = [
    {"lon": -74.0095, "lat": 40.6748, "delta_h_m": -0.55},
    {"lon": -74.0022, "lat": 40.6728, "delta_h_m": -0.40},
    {"lon": -73.9892, "lat": 40.6745, "delta_h_m": -0.35},
    {"lon": -73.9988, "lat": 40.6788, "delta_h_m": -0.25},
    {"lon": -74.0055, "lat": 40.7070, "delta_h_m": -0.18},
]

_GRAPH_MEM: dict[str, dict[str, Any]] = {}


def _probe_cuopt() -> tuple[bool, str | None]:
    try:
        from cuopt import distance_engine, routing  # noqa: F401

        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


CUOPT_AVAILABLE, CUOPT_IMPORT_ERROR = _probe_cuopt()


class CuOptUnavailableError(RuntimeError):
    """GPU cuOpt was requested (the default) but did not produce the solution."""


def _gpu_snapshot() -> dict[str, Any]:
    """Live ``nvidia-smi`` reading (name, VRAM used MiB, utilisation %)."""
    import subprocess

    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip().splitlines()[0]
        name, mem, util = [x.strip() for x in out.split(",")]
        return {"name": name, "vram_used_mib": int(mem), "util_pct": int(util)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _cuopt_version() -> str | None:
    try:
        import cuopt

        return str(getattr(cuopt, "__version__", None))
    except Exception:
        return None
DEFAULT_SOLVER_BACKEND = "nvidia_cuopt_gpu" if CUOPT_AVAILABLE else "cpu_fallback"


def active_intervention_footprint() -> list[dict[str, float]]:
    """Depth deltas (m) for the desk's active berm, plus dry anchors."""
    anchors: list[dict[str, float]] = []
    for lon in (-74.20, -73.90, -73.70):
        for lat in (40.52, 40.72, 40.90):
            anchors.append({"lon": lon, "lat": lat, "delta_h_m": 0.0})
    return anchors + [dict(p) for p in _ACTIVE_INTERVENTION_CORE]


def edge_travel_minutes(t_dry_min: float, depth_m: float, h_max_m: float) -> tuple[float, bool]:
    """Flood impedance law.

    Blocked when ``h >= h_max``. Between 0.05 m and ``h_max``, travel time is
    ``t_dry * (1 + 4.5 * (h / h_max)^2)``. Shallower water keeps the dry time.
    """
    h = max(0.0, float(depth_m))
    h_max = max(float(h_max_m), 1e-6)
    if h >= h_max:
        return BLOCKED_WEIGHT, True
    if h >= WET_ONSET_M:
        return float(t_dry_min) * (1.0 + PENALTY_COEFF * (h / h_max) ** 2), False
    return float(t_dry_min), False


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    radius = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2.0) ** 2
    return 2.0 * radius * math.asin(min(1.0, math.sqrt(a)))


def _cache_path(root: Path) -> Path:
    return root / GRAPH_CACHE_REL


def build_emergency_road_graph(root: Path | None = None, *, write_cache: bool = True) -> dict[str, Any]:
    """Connected directed NYC emergency arterial graph, cached as JSON."""
    root = root or REPO_ROOT
    nodes: list[dict[str, Any]] = []
    index_of: dict[str, int] = {}
    for i, (nid, name, lon, lat, kind, borough) in enumerate(_NODES):
        index_of[nid] = i
        nodes.append(
            {
                "id": nid,
                "name": name,
                "lon": round(lon, 6),
                "lat": round(lat, 6),
                "kind": kind,
                "borough": borough,
                "index": i,
            }
        )

    edges: list[dict[str, Any]] = []
    for u, v, name, road_class in _SEGMENTS:
        if u not in index_of or v not in index_of:
            raise KeyError(f"unknown segment endpoint {u!r} or {v!r}")
        nu, nv = nodes[index_of[u]], nodes[index_of[v]]
        length_m = _haversine_m(nu["lon"], nu["lat"], nv["lon"], nv["lat"])
        speed = _SPEED_KMH[road_class]
        t_dry = max(0.05, (length_m / 1000.0) / speed * 60.0)
        mid = [round((nu["lon"] + nv["lon"]) / 2.0, 6), round((nu["lat"] + nv["lat"]) / 2.0, 6)]
        for src, dst in ((u, v), (v, u)):
            edges.append(
                {
                    "id": f"{src}->{dst}",
                    "name": name,
                    "u": src,
                    "v": dst,
                    "u_index": index_of[src],
                    "v_index": index_of[dst],
                    "length_m": round(length_m, 1),
                    "t_dry_min": round(t_dry, 4),
                    "road_class": road_class,
                    "midpoint": mid,
                }
            )

    graph: dict[str, Any] = {
        "version": GRAPH_VERSION,
        "crs": "EPSG:4326",
        "nodes": nodes,
        "edges": edges,
        "depots": [n for n in nodes if n["id"] in DEPOT_IDS],
        "hospitals": [n for n in nodes if n["id"] in HOSPITAL_IDS],
        "orders": {
            vehicle: [n for n in nodes if n["id"] in ids]
            for vehicle, ids in ORDERS_BY_VEHICLE.items()
        },
        "vehicle_h_max_m": dict(VEHICLE_H_MAX),
    }
    _assert_connected(graph)
    if write_cache:
        path = _cache_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(graph, indent=2), encoding="utf-8")
        tmp.replace(path)
        graph["cache_path"] = str(path)
    return graph


def _assert_connected(graph: dict[str, Any]) -> None:
    g = nx.DiGraph()
    for n in graph["nodes"]:
        g.add_node(n["index"])
    for e in graph["edges"]:
        g.add_edge(e["u_index"], e["v_index"])
    if not nx.is_strongly_connected(g):
        weak = [sorted(c) for c in nx.weakly_connected_components(g)]
        raise RuntimeError(
            f"NYC emergency graph is not strongly connected ({len(weak)} weak components)"
        )


def load_emergency_road_graph(root: Path | None = None, *, refresh: bool = False) -> dict[str, Any]:
    """Return the cached road graph, building it on first use."""
    root = (root or REPO_ROOT).resolve()
    key = str(root)
    if not refresh and key in _GRAPH_MEM and _GRAPH_MEM[key].get("version") == GRAPH_VERSION:
        return _GRAPH_MEM[key]
    path = _cache_path(root)
    if not refresh and path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("version") == GRAPH_VERSION and cached.get("nodes") and cached.get("edges"):
                _assert_connected(cached)
                cached["cache_path"] = str(path)
                _GRAPH_MEM[key] = cached
                return cached
        except Exception:
            pass
    graph = build_emergency_road_graph(root, write_cache=True)
    _GRAPH_MEM[key] = graph
    return graph


def _hour_depth(cell: dict[str, Any], hour: int, step: int | None = None) -> float:
    series = cell.get("h_hourly") or cell.get("depth_hourly") or []
    if not isinstance(series, (list, tuple)) or not series:
        try:
            return float(cell.get("depth_m") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    if step is not None:  # explicit 10-minute frame index (Historical 0..144, Live 0..n-1)
        idx = min(max(int(step), 0), len(series) - 1)
    elif len(series) == 145:  # legacy hour → 10-min frame (was silently indexing frame ``hour`` = T+hour×10 min)
        idx = min(max(int(hour), 0) * 6, 144)
    else:
        idx = min(max(int(hour), 0), len(series) - 1)
    try:
        value = float(series[idx])
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(value) or math.isinf(value):
        return 0.0
    return value


def _idw(lon: np.ndarray, lat: np.ndarray, samples_lon, samples_lat, samples_val, *, k: int = 6, floor_m: float = 30.0) -> np.ndarray:
    """Inverse-distance weights from sample points onto (lon, lat) query rows."""
    if len(samples_lon) == 0:
        return np.zeros(len(lon), dtype=np.float64)
    dlat = (lat[:, None] - samples_lat[None, :]) * 111_000.0
    dlon = (lon[:, None] - samples_lon[None, :]) * 111_000.0 * math.cos(math.radians(40.7))
    dist = np.hypot(dlat, dlon)
    kk = min(k, dist.shape[1])
    idx = np.argpartition(dist, kk - 1, axis=1)[:, :kk]
    d = np.take_along_axis(dist, idx, axis=1)
    v = np.take_along_axis(samples_val[None, :], idx, axis=1)
    w = 1.0 / np.maximum(d, floor_m) ** 2
    return (w * v).sum(axis=1) / w.sum(axis=1)


def sample_edge_depths(
    graph: dict[str, Any],
    flood_cells: list[dict[str, Any]],
    *,
    hour: int,
    intervention_diff: list[dict[str, Any]] | None = None,
    step: int | None = None,
) -> np.ndarray:
    """Interpolated water depth (m) at each directed edge midpoint."""
    edges = graph["edges"]
    mid = np.array([e["midpoint"] for e in edges], dtype=np.float64)
    if mid.size == 0:
        return np.zeros(0, dtype=np.float64)
    lons, lats, vals = [], [], []
    for cell in flood_cells or []:
        try:
            lons.append(float(cell["lon"]))
            lats.append(float(cell["lat"]))
        except (KeyError, TypeError, ValueError):
            continue
        vals.append(_hour_depth(cell, hour, step))
    depth = _idw(
        mid[:, 0],
        mid[:, 1],
        np.asarray(lons, dtype=np.float64),
        np.asarray(lats, dtype=np.float64),
        np.asarray(vals, dtype=np.float64),
    )
    if intervention_diff:
        dlons, dlats, dvals = [], [], []
        for pt in intervention_diff:
            try:
                dlons.append(float(pt["lon"]))
                dlats.append(float(pt["lat"]))
                dvals.append(float(pt.get("delta_h_m", 0.0)))
            except (KeyError, TypeError, ValueError):
                continue
        if dlons:
            delta = _idw(
                mid[:, 0],
                mid[:, 1],
                np.asarray(dlons, dtype=np.float64),
                np.asarray(dlats, dtype=np.float64),
                np.asarray(dvals, dtype=np.float64),
                floor_m=40.0,
            )
            depth = depth + delta
    return np.clip(depth, 0.0, None)


def annotate_edge_weights(
    graph: dict[str, Any],
    flood_cells: list[dict[str, Any]],
    *,
    hour: int,
    vehicle_type: str,
    intervention_diff: list[dict[str, Any]] | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """Copy of ``graph['edges']`` with ``depth_m``, ``weight_min``, and ``blocked``."""
    if vehicle_type not in VEHICLE_H_MAX:
        raise ValueError(
            f"vehicle_type must be one of {sorted(VEHICLE_H_MAX)}; got {vehicle_type!r}"
        )
    h_max = VEHICLE_H_MAX[vehicle_type]
    depths = sample_edge_depths(graph, flood_cells, hour=hour, intervention_diff=intervention_diff, step=step)
    annotated: list[dict[str, Any]] = []
    for edge, depth in zip(graph["edges"], depths):
        weight, blocked = edge_travel_minutes(float(edge["t_dry_min"]), float(depth), h_max)
        row = dict(edge)
        row["depth_m"] = round(float(depth), 4)
        row["weight_min"] = round(float(weight), 4) if not blocked else BLOCKED_WEIGHT
        row["blocked"] = bool(blocked)
        annotated.append(row)
    return annotated


def _csr_from_edges(n_nodes: int, edges: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray, csr_matrix]:
    buckets: list[list[tuple[int, float]]] = [[] for _ in range(n_nodes)]
    for e in edges:
        buckets[int(e["u_index"])].append((int(e["v_index"]), float(e["weight_min"])))
    offsets = [0]
    indices: list[int] = []
    weights: list[float] = []
    for nbrs in buckets:
        for dst, w in sorted(nbrs, key=lambda item: item[0]):
            indices.append(dst)
            weights.append(w)
        offsets.append(len(indices))
    off = np.asarray(offsets, dtype=np.int32)
    idx = np.asarray(indices, dtype=np.int32)
    wts = np.asarray(weights, dtype=np.float64)
    mat = csr_matrix((wts, idx, off), shape=(n_nodes, n_nodes))
    return off, idx, wts, mat


def _pairwise_costs(mat: csr_matrix, targets: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    dist, pred = dijkstra(mat, directed=True, indices=targets, return_predecessors=True, unweighted=False)
    cost = np.asarray(dist[:, targets], dtype=np.float64)
    cost[~np.isfinite(cost)] = BLOCKED_WEIGHT
    np.fill_diagonal(cost, 0.0)
    return cost, np.asarray(pred)


def _path_from_pred(pred_row: np.ndarray, source: int, target: int) -> list[int] | None:
    if source == target:
        return [source]
    path = [target]
    seen = {target}
    cur = target
    while cur != source:
        nxt = int(pred_row[cur])
        if nxt < 0 or nxt in seen:
            return None
        seen.add(nxt)
        path.append(nxt)
        cur = nxt
    path.reverse()
    return path


def _nx_graph(n_nodes: int, edges: list[dict[str, Any]]) -> nx.DiGraph:
    g = nx.DiGraph()
    g.add_nodes_from(range(n_nodes))
    for e in edges:
        g.add_edge(
            int(e["u_index"]),
            int(e["v_index"]),
            weight=float(e["weight_min"]),
            name=e["name"],
            edge_id=e["id"],
        )
    return g


def explain_unreachable(
    edges: list[dict[str, Any]],
    n_nodes: int,
    depot_indices: list[int],
    target_index: int,
) -> dict[str, Any]:
    """Why a node is cut off: the flooded segments on its best *dry* depot path + its graph access degree.

    The dry path is what the vehicle would normally drive; every blocked edge on it is a reason it can't now.
    ``single_access`` flags leaf nodes of the arterial graph (one road in/out), where one flooded edge isolates
    the node even if real side streets might still reach it.
    """
    g = nx.DiGraph()
    g.add_nodes_from(range(n_nodes))
    for e in edges:
        g.add_edge(int(e["u_index"]), int(e["v_index"]), weight=float(e["t_dry_min"]), edge=e)
    neighbours = set(g.predecessors(target_index)) | set(g.successors(target_index))
    best: list[int] | None = None
    best_len = math.inf
    for d in depot_indices:
        try:
            length, path = nx.single_source_dijkstra(g, d, target_index, weight="weight")
        except nx.NetworkXNoPath:
            continue
        if length < best_len:
            best, best_len = path, length
    blocking: list[dict[str, Any]] = []
    if best:
        for u, v in zip(best[:-1], best[1:]):
            e = g.edges[u, v]["edge"]
            if e.get("blocked"):
                blocking.append({"name": e["name"], "edge_id": e["id"], "depth_m": round(float(e["depth_m"]), 3)})
    blocking.sort(key=lambda r: -r["depth_m"])
    access = {}
    for u, v, data in list(g.in_edges(target_index, data=True)) + list(g.out_edges(target_index, data=True)):
        e = data["edge"]
        cur = access.get(e["name"])
        if cur is None or float(e["depth_m"]) > cur["depth_m"]:
            access[e["name"]] = {"name": e["name"], "depth_m": round(float(e["depth_m"]), 3), "blocked": bool(e.get("blocked"))}
    return {
        "blocking_segments": blocking,
        "access_edges": sorted(access.values(), key=lambda r: -r["depth_m"]),
        "access_degree": len(neighbours),
        "single_access": len(neighbours) <= 1,
        "dry_path_min": round(best_len, 1) if best else None,
    }


def _nx_path(g: nx.DiGraph, source: int, target: int) -> list[int]:
    if source == target:
        return [source]
    try:
        return list(nx.shortest_path(g, source, target, weight="weight"))
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return [source, target]


def _held_karp(depot: int, orders: list[int], cost: np.ndarray) -> tuple[list[int], float]:
    """Exact open-return TSP. ``orders`` are location indices; depot is too."""
    n = len(orders)
    if n == 0:
        return [], 0.0
    if n == 1:
        o = orders[0]
        return [o], float(cost[depot, o] + cost[o, depot])
    size = 1 << n
    inf = 1.0e12
    dp = np.full((size, n), inf)
    parent = np.full((size, n), -1, dtype=np.int16)
    for j in range(n):
        dp[1 << j, j] = cost[depot, orders[j]]
    for mask in range(size):
        for j in range(n):
            base = dp[mask, j]
            if base >= inf:
                continue
            for k in range(n):
                if mask & (1 << k):
                    continue
                nxt = mask | (1 << k)
                val = base + cost[orders[j], orders[k]]
                if val < dp[nxt, k]:
                    dp[nxt, k] = val
                    parent[nxt, k] = j
    full = size - 1
    returns = dp[full] + np.array([cost[orders[j], depot] for j in range(n)])
    best_j = int(np.argmin(returns))
    eta = float(returns[best_j])
    seq_rev: list[int] = []
    mask = full
    j = best_j
    while j >= 0:
        seq_rev.append(orders[j])
        prev = int(parent[mask, j])
        mask ^= 1 << j
        j = prev
    seq_rev.reverse()
    return seq_rev, eta


def _assign_orders(round_trip: np.ndarray) -> list[list[int]]:
    """MILP: each order to exactly one vehicle. ``round_trip`` is (n_vehicles, n_orders)."""
    n_v, n_o = round_trip.shape
    buckets: list[list[int]] = [[] for _ in range(n_v)]
    if n_o == 0:
        return buckets
    c = np.asarray(round_trip, dtype=np.float64).reshape(-1)
    a = np.zeros((n_o, n_v * n_o), dtype=np.float64)
    for o in range(n_o):
        for v in range(n_v):
            a[o, v * n_o + o] = 1.0
    try:
        res = milp(
            c,
            integrality=np.ones(c.size, dtype=np.int8),
            bounds=Bounds(0, 1),
            constraints=LinearConstraint(a, np.ones(n_o), np.ones(n_o)),
            options={"time_limit": 5.0},
        )
    except Exception:
        res = None
    if res is not None and res.success and res.x is not None:
        x = np.asarray(res.x).reshape(n_v, n_o)
        for o in range(n_o):
            v = int(np.argmax(x[:, o]))
            buckets[v].append(o)
        return buckets
    # Greedy repair if the MILP driver is unavailable.
    for o in range(n_o):
        v = int(np.argmin(round_trip[:, o]))
        buckets[v].append(o)
    return buckets


def _sequences_from_assignment(
    depot_locs: list[int],
    order_locs: list[int],
    cost: np.ndarray,
) -> list[dict[str, Any]]:
    n_v, n_o = len(depot_locs), len(order_locs)
    round_trip = np.zeros((n_v, n_o), dtype=np.float64)
    for v, dloc in enumerate(depot_locs):
        for o, oloc in enumerate(order_locs):
            leg = float(cost[dloc, oloc])
            if leg >= REACHABLE_WEIGHT:
                round_trip[v, o] = 1.0e5
            else:
                round_trip[v, o] = leg + float(cost[oloc, dloc])
    assignment = _assign_orders(round_trip)
    routes: list[dict[str, Any]] = []
    for v, orders in enumerate(assignment):
        if not orders:
            continue
        dloc = depot_locs[v]
        olocs = [order_locs[o] for o in orders]
        seq, eta = _held_karp(dloc, olocs, cost)
        routes.append(
            {
                "vehicle_index": v,
                "location_indices": [dloc, *seq, dloc],
                "eta_min": float(eta),
            }
        )
    return routes


def _frame_records(df: Any) -> list[dict[str, Any]]:
    """Host records from a pandas/cuDF frame or series. cuDF series repr can fail."""
    if df is None:
        return []
    if hasattr(df, "to_arrow"):
        try:
            table = df.to_arrow()
            if hasattr(table, "to_pylist"):
                rows = table.to_pylist()
                if not rows:
                    return []
                if isinstance(rows[0], dict):
                    return list(rows)
                return [{"value": v} for v in rows]
            if hasattr(table, "to_pydict"):
                data = table.to_pydict()
                keys = list(data)
                if not keys:
                    return []
                n = len(data[keys[0]])
                return [{k: data[k][i] for k in keys} for i in range(n)]
        except Exception:
            pass
    if hasattr(df, "to_pandas"):
        try:
            df = df.to_pandas()
        except Exception:
            return []
    if hasattr(df, "columns"):
        try:
            return list(df.to_dict(orient="records"))
        except Exception:
            return []
    if hasattr(df, "tolist"):
        try:
            return [{"value": v} for v in df.tolist()]
        except Exception:
            return []
    return []


def _as_dense(cost_df: Any, n: int) -> np.ndarray:
    if hasattr(cost_df, "to_pandas"):
        cost_df = cost_df.to_pandas()
    if hasattr(cost_df, "to_numpy"):
        arr = np.asarray(cost_df.to_numpy(), dtype=np.float64)
    else:
        arr = np.asarray(cost_df, dtype=np.float64)
    if arr.shape != (n, n):
        arr = arr.reshape(n, n)
    arr = arr.copy()
    arr[~np.isfinite(arr)] = BLOCKED_WEIGHT
    np.fill_diagonal(arr, 0.0)
    arr[arr < 0] = 0.0
    return arr


def _cuopt_dispatch(
    offsets: np.ndarray,
    indices: np.ndarray,
    weights: np.ndarray,
    target_graph_nodes: np.ndarray,
    n_depots: int,
    telemetry: dict[str, Any] | None = None,
) -> tuple[np.ndarray, list[dict[str, Any]], list[int], list[list[int]] | None]:
    """GPU cost matrix + VRP. Returns (cost, route_seqs, infeasible_order_indexes, waypoint_node_chains)."""
    from cuopt import distance_engine, routing

    waypoint_cls = getattr(distance_engine, "WaypointMatrix", None)
    if waypoint_cls is None:
        waypoint_cls = routing.WaypointMatrix
    matrix = waypoint_cls(
        np.ascontiguousarray(offsets, dtype=np.int32),
        np.ascontiguousarray(indices, dtype=np.int32),
        np.ascontiguousarray(weights, dtype=np.float32),
    )
    targets = np.ascontiguousarray(target_graph_nodes, dtype=np.int32)
    t_mx = time.perf_counter()
    cost = _as_dense(matrix.compute_cost_matrix(targets), len(targets))
    if telemetry is not None:
        telemetry["cost_matrix_ms"] = round((time.perf_counter() - t_mx) * 1000.0, 2)

    n_orders = len(targets) - n_depots
    if n_orders <= 0:
        return cost, [], [], None

    dm = routing.DataModel(len(targets), n_depots, n_orders)
    cost32 = np.ascontiguousarray(cost, dtype=np.float32)
    if hasattr(dm, "add_cost_matrix"):
        dm.add_cost_matrix(cost32)
    else:
        dm.set_matrix(cost32)
    starts = np.arange(n_depots, dtype=np.int32)
    if hasattr(dm, "set_vehicle_locations"):
        dm.set_vehicle_locations(starts, starts.copy())
    order_locs = np.arange(n_depots, len(targets), dtype=np.int32)
    if hasattr(dm, "set_order_locations"):
        dm.set_order_locations(order_locs)

    settings = routing.SolverSettings()
    settings.set_time_limit(2.0)
    t_vrp = time.perf_counter()
    solution = routing.Solve(dm, settings)
    status = int(solution.get_status())
    if telemetry is not None:
        telemetry["vrp_solve_ms"] = round((time.perf_counter() - t_vrp) * 1000.0, 2)
        telemetry["solver_status_code"] = status
        telemetry["solver_status"] = {0: "SUCCESS", 1: "FAIL", 2: "TIMEOUT", 3: "EMPTY"}.get(status, str(status))
        telemetry["time_limit_s"] = 2.0
    # 0 SUCCESS, 2 TIMEOUT (a route may still be present). 1 FAIL, 3 EMPTY.
    if status not in (0, 2):
        message = ""
        if hasattr(solution, "get_message"):
            message = str(solution.get_message())
        raise RuntimeError(f"cuopt status {status}: {message}")

    records = _frame_records(solution.get_route())
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in records:
        truck = int(row.get("truck_id", row.get("vehicle_id", 0)))
        grouped.setdefault(truck, []).append(row)

    routes: list[dict[str, Any]] = []
    served: set[int] = set()
    for truck, rows in grouped.items():
        locs: list[int] = []
        for row in rows:
            loc = row.get("location", row.get("route"))
            if loc is None:
                continue
            locs.append(int(loc))
        if len(locs) < 2:
            continue
        eta = float(rows[-1].get("arrival_stamp") or 0.0) - float(rows[0].get("arrival_stamp") or 0.0)
        if not math.isfinite(eta) or eta <= 0:
            eta = float(sum(cost[locs[i], locs[i + 1]] for i in range(len(locs) - 1)))
        for loc in locs:
            if loc >= n_depots:
                served.add(loc - n_depots)
        routes.append({"vehicle_index": int(truck), "location_indices": locs, "eta_min": eta})

    infeasible: list[int] = []
    if hasattr(solution, "get_infeasible_orders"):
        for row in _frame_records(solution.get_infeasible_orders()):
            raw = row.get("infeasible_orders", row.get("order", row.get("value", row.get(0))))
            if raw is None and row:
                raw = next(iter(row.values()))
            try:
                idx = int(raw)
            except (TypeError, ValueError):
                continue
            if idx >= n_depots:
                idx -= n_depots
            if 0 <= idx < n_orders:
                infeasible.append(idx)
    for o in range(n_orders):
        if o not in served and o not in infeasible:
            infeasible.append(o)

    chains = _waypoint_chains(matrix, targets, solution)
    return cost, routes, infeasible, chains


def _waypoint_chains(matrix: Any, targets: np.ndarray, solution: Any) -> list[list[int]] | None:
    """Street-node chains from ``compute_waypoint_sequence``, split per vehicle."""
    try:
        route_df = solution.get_route()
        seq_df = matrix.compute_waypoint_sequence(targets, route_df)
    except Exception:
        return None
    rows = _frame_records(seq_df)
    if not rows:
        return None
    chains: list[list[int]] = []
    current: list[int] = []
    for row in rows:
        kind = str(row.get("waypoint_type", ""))
        if kind.strip() == "-":
            if current:
                chains.append(current)
                current = []
            continue
        node = row.get("waypoint_sequence", row.get("waypoint"))
        try:
            node_i = int(node)
        except (TypeError, ValueError):
            continue
        if not current or current[-1] != node_i:
            current.append(node_i)
    if current:
        chains.append(current)
    return chains or None


def _coords_from_nodes(nodes: list[dict[str, Any]], path: list[int]) -> list[list[float]]:
    coords: list[list[float]] = []
    for idx in path:
        if idx < 0 or idx >= len(nodes):
            continue
        node = nodes[idx]
        point = [round(float(node["lon"]), 6), round(float(node["lat"]), 6)]
        if not coords or coords[-1] != point:
            coords.append(point)
    return coords


def _street_names(g: nx.DiGraph, path: list[int]) -> list[str]:
    names: list[str] = []
    for a, b in zip(path, path[1:]):
        if g.has_edge(a, b):
            name = str(g[a][b].get("name") or "")
            if name and (not names or names[-1] != name):
                names.append(name)
    return names


def _materialize_routes(
    graph: dict[str, Any],
    nx_g: nx.DiGraph,
    sequences: list[dict[str, Any]],
    target_ids: list[str],
    *,
    vehicle_type: str,
    waypoint_chains: list[list[int]] | None,
) -> list[dict[str, Any]]:
    nodes = graph["nodes"]
    by_index = {int(n["index"]): n for n in nodes}
    id_to_index = {n["id"]: int(n["index"]) for n in nodes}
    routes: list[dict[str, Any]] = []
    for seq in sequences:
        loc_idx = [int(i) for i in seq["location_indices"]]
        graph_nodes = [id_to_index[target_ids[i]] for i in loc_idx if 0 <= i < len(target_ids)]
        if len(graph_nodes) < 2:
            continue
        leg_names: list[str] = []
        for a, b in zip(graph_nodes, graph_nodes[1:]):
            for name in _street_names(nx_g, _nx_path(nx_g, a, b)):
                if not leg_names or leg_names[-1] != name:
                    leg_names.append(name)
        chain = _take_waypoint_chain(waypoint_chains, graph_nodes)
        if chain:
            path = chain
        else:
            path = []
            for a, b in zip(graph_nodes, graph_nodes[1:]):
                leg = _nx_path(nx_g, a, b)
                if path:
                    leg = leg[1:]
                path.extend(leg)

        coords = _coords_from_nodes(nodes, path)
        stops = []
        leg_minutes: list[float] = []
        for a, b in zip(graph_nodes, graph_nodes[1:]):
            try:
                leg_minutes.append(float(nx.path_weight(nx_g, _nx_path(nx_g, a, b), weight="weight")))
            except Exception:
                leg_minutes.append(0.0)
        running = 0.0
        for s_i, gnode in enumerate(graph_nodes):
            if s_i > 0:
                running += leg_minutes[s_i - 1]
            node = by_index[gnode]
            stops.append(
                {
                    "id": node["id"],
                    "name": node["name"],
                    "kind": node["kind"],
                    "lon": node["lon"],
                    "lat": node["lat"],
                    "eta_min": round(running, 2),
                }
            )
        depot = by_index[graph_nodes[0]]
        order_ids = [s["id"] for s in stops[1:-1]]
        eta = float(seq.get("eta_min") or running)
        if eta >= REACHABLE_WEIGHT:
            eta = running
        routes.append(
            {
                "vehicle_id": f"{vehicle_type}-{depot['id']}",
                "vehicle_index": int(seq["vehicle_index"]),
                "depot_id": depot["id"],
                "depot_name": depot["name"],
                "order_ids": order_ids,
                "stops": stops,
                "coordinates": coords,
                "eta_min": round(float(eta), 2),
                "street_legs": leg_names,
            }
        )
    return routes


def _take_waypoint_chain(
    chains: list[list[int]] | None,
    stops: list[int],
) -> list[int] | None:
    """Pick the cuOpt waypoint chain that visits ``stops`` in order."""
    if not chains or len(stops) < 2:
        return None
    for chain in chains:
        if not chain or chain[0] != stops[0] or chain[-1] != stops[-1]:
            continue
        pos = 0
        ok = True
        for stop in stops:
            found = False
            while pos < len(chain):
                if chain[pos] == stop:
                    found = True
                    pos += 1
                    break
                pos += 1
            if not found:
                ok = False
                break
        if ok:
            chains.remove(chain)
            return chain
    return None


def _blocked_report(edges: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Undirected blocked corridors, blocked-segment count, and >0.30 m segment count."""
    blocked: dict[tuple[Any, ...], dict[str, Any]] = {}
    deep: set[tuple[Any, ...]] = set()
    for e in edges:
        key = (min(e["u"], e["v"]), max(e["u"], e["v"]), e["name"])
        if float(e["depth_m"]) >= DEEP_FLOOD_M:
            deep.add(key)
        if not e["blocked"]:
            continue
        prev = blocked.get(key)
        if prev is None or float(e["depth_m"]) > float(prev["depth_m"]):
            blocked[key] = {
                "edge_id": e["id"],
                "name": e["name"],
                "depth_m": round(float(e["depth_m"]), 3),
                "u": e["u"],
                "v": e["v"],
                "midpoint": e["midpoint"],
            }
    corridors = sorted(blocked.values(), key=lambda row: -float(row["depth_m"]))
    return corridors, len(corridors), len(deep)


def _corridor_between(nx_g: nx.DiGraph, src: int, dst: int) -> tuple[float, list[str]]:
    path = _nx_path(nx_g, src, dst)
    try:
        minutes = float(nx.path_weight(nx_g, path, weight="weight"))
    except Exception:
        minutes = BLOCKED_WEIGHT
    if minutes >= REACHABLE_WEIGHT:
        minutes = BLOCKED_WEIGHT
    return minutes, _street_names(nx_g, path)


def _impact_summary(
    detour_min: float,
    n_deep: int,
    hospitals_pct: float,
    reroute_names: list[str],
) -> str:
    sign = "+" if detour_min >= 0 else ""
    if reroute_names:
        via = "/".join(reroute_names[:3]) + " reroute"
    elif abs(detour_min) < 0.05 and n_deep == 0:
        via = "dry arterials"
    else:
        via = "alternate arterial reroute"
    segment = "segment" if n_deep == 1 else "segments"
    return (
        f"{sign}{detour_min:.1f} min flood detour · "
        f"{n_deep} arterial {segment} flooded > {DEEP_FLOOD_M:.2f}m · "
        f"{hospitals_pct:.0f}% hospitals reachable via {via}"
    )


def _solve_one(
    graph: dict[str, Any],
    flood_cells: list[dict[str, Any]],
    *,
    hour: int,
    vehicle_type: str,
    intervention_diff: list[dict[str, Any]] | None,
    backend: str,
    step: int | None = None,
    allow_cpu_fallback: bool = False,
) -> dict[str, Any]:
    edges = annotate_edge_weights(
        graph,
        flood_cells,
        hour=hour,
        vehicle_type=vehicle_type,
        intervention_diff=intervention_diff,
        step=step,
    )
    nodes = graph["nodes"]
    id_to_node = {n["id"]: n for n in nodes}
    order_ids = list(ORDERS_BY_VEHICLE[vehicle_type])
    # Cost-matrix targets: depots, then this vehicle's orders. Hospitals are
    # included after orders only for reachability, and are not cuOpt orders.
    dispatch_ids = list(DEPOT_IDS) + order_ids
    extra_hospitals = [h for h in HOSPITAL_IDS if h not in dispatch_ids]
    all_ids = dispatch_ids + extra_hospitals
    target_nodes = np.asarray([id_to_node[i]["index"] for i in all_ids], dtype=np.int32)
    n_nodes = len(nodes)
    offsets, indices, weights, mat = _csr_from_edges(n_nodes, edges)
    cost, _pred = _pairwise_costs(mat, target_nodes)
    nx_g = _nx_graph(n_nodes, edges)

    n_depots = len(DEPOT_IDS)
    n_orders = len(order_ids)
    depot_locs = list(range(n_depots))
    order_locs = list(range(n_depots, n_depots + n_orders))

    feasible_orders: list[int] = []
    infeasible: list[dict[str, Any]] = []
    for o, oid in enumerate(order_ids):
        reachable = any(float(cost[d, order_locs[o]]) < REACHABLE_WEIGHT for d in depot_locs)
        if reachable:
            feasible_orders.append(o)
        else:
            node = id_to_node[oid]
            why = explain_unreachable(
                edges, len(nodes), [id_to_node[d]["index"] for d in DEPOT_IDS], int(node["index"])
            )
            infeasible.append(
                {
                    "id": oid,
                    "name": node["name"],
                    "kind": node["kind"],
                    "reason": f"every depot path is flood-blocked at h >= {VEHICLE_H_MAX[vehicle_type]:.2f} m",
                    **why,
                }
            )

    use_gpu = backend == "nvidia_cuopt_gpu"
    gpu_error = None
    sequences: list[dict[str, Any]] = []
    waypoint_chains = None
    matrix_source = "scipy.sparse.csgraph.dijkstra"
    solved_backend = "cpu_fallback"
    telemetry: dict[str, Any] = {"requested_backend": backend}
    if not feasible_orders:
        # Nothing to solve: report the requested backend honestly rather than mislabelling it a CPU fallback.
        solved_backend = backend
        telemetry["skipped"] = "no feasible orders (every depot path is flood-blocked)"

    if feasible_orders:
        if use_gpu:
            try:
                gpu_before = _gpu_snapshot()
                t_gpu = time.perf_counter()
                feas_ids = [DEPOT_IDS[i] for i in range(n_depots)] + [order_ids[o] for o in feasible_orders]
                feas_nodes = np.asarray([id_to_node[i]["index"] for i in feas_ids], dtype=np.int32)
                gpu_cost, gpu_routes, gpu_infeas, waypoint_chains = _cuopt_dispatch(
                    offsets, indices, weights.astype(np.float32), feas_nodes, n_depots, telemetry
                )
                telemetry["gpu_total_ms"] = round((time.perf_counter() - t_gpu) * 1000.0, 2)
                telemetry["gpu_before"] = gpu_before
                telemetry["gpu_after"] = _gpu_snapshot()
                telemetry["cuopt_version"] = _cuopt_version()
                # Map GPU location indices (depots + feasible orders) back to global order indexes.
                for idx in gpu_infeas:
                    if 0 <= idx < len(feasible_orders):
                        oid = order_ids[feasible_orders[idx]]
                        if not any(row["id"] == oid for row in infeasible):
                            node = id_to_node[oid]
                            infeasible.append(
                                {
                                    "id": oid,
                                    "name": node["name"],
                                    "kind": node["kind"],
                                    "reason": "cuopt marked the order infeasible",
                                }
                            )
                clean = []
                for route in gpu_routes:
                    locs = route["location_indices"]
                    if any(
                        float(gpu_cost[locs[i], locs[i + 1]]) >= REACHABLE_WEIGHT
                        for i in range(len(locs) - 1)
                    ):
                        raise RuntimeError("cuopt route traversed a flood-blocked corridor")
                    clean.append(route)
                if not clean:
                    raise RuntimeError("cuopt returned no vehicle routes")
                # Solver location indexes address ``feas_ids``; the rest of the
                # desk indexes the full depot + order + hospital target list.
                remap = [all_ids.index(fid) for fid in feas_ids]
                for route in clean:
                    route["location_indices"] = [remap[i] for i in route["location_indices"]]
                sequences = clean
                matrix_source = "cuopt.distance_engine.WaypointMatrix"
                solved_backend = "nvidia_cuopt_gpu"
            except Exception as exc:
                gpu_error = f"{type(exc).__name__}: {exc}"
                sequences = []
                waypoint_chains = None
                solved_backend = "cpu_fallback"
                if not allow_cpu_fallback:
                    raise CuOptUnavailableError(
                        f"GPU cuOpt solve failed and CPU fallback is disabled: {gpu_error}"
                    ) from exc

        if solved_backend != "nvidia_cuopt_gpu":
            feas_order_locs = [order_locs[o] for o in feasible_orders]
            sequences = _sequences_from_assignment(depot_locs, feas_order_locs, cost)
            waypoint_chains = None
            matrix_source = "scipy.sparse.csgraph.dijkstra"
            solved_backend = "cpu_fallback"

    routes = _materialize_routes(
        graph,
        nx_g,
        sequences,
        all_ids,
        vehicle_type=vehicle_type,
        waypoint_chains=waypoint_chains if solved_backend == "nvidia_cuopt_gpu" else None,
    )
    # Drop routes that somehow still sit on a blocked leg.
    routes = [r for r in routes if float(r["eta_min"]) < REACHABLE_WEIGHT]
    served_ids = {oid for r in routes for oid in r["order_ids"]}
    for oid in order_ids:
        if oid not in served_ids and not any(row["id"] == oid for row in infeasible):
            node = id_to_node[oid]
            infeasible.append(
                {
                    "id": oid,
                    "name": node["name"],
                    "kind": node["kind"],
                    "reason": "unassigned after dispatch",
                }
            )

    corridors, n_blocked, n_deep = _blocked_report(edges)
    hospital_hit = 0
    for hid in HOSPITAL_IDS:
        hloc = all_ids.index(hid)
        if any(float(cost[d, hloc]) < REACHABLE_WEIGHT for d in depot_locs):
            hospital_hit += 1
    hospitals_pct = 100.0 * hospital_hit / max(1, len(HOSPITAL_IDS))

    return {
        "solved_backend": solved_backend,
        "solver_telemetry": telemetry,
        "gpu_error": gpu_error,
        "matrix_source": matrix_source,
        "routes": routes,
        "infeasible_orders": infeasible,
        "blocked_corridors": corridors,
        "blocked_segments_count": n_blocked,
        "segments_flooded_over_0_30m": n_deep,
        "hospitals_reachable_pct": round(hospitals_pct, 1),
        "total_eta_min": round(sum(float(r["eta_min"]) for r in routes), 2),
        "served_order_ids": sorted(served_ids),
        "edges": edges,
        "nx_graph": nx_g,
        "id_to_node": id_to_node,
        "cost": cost,
        "all_ids": all_ids,
    }


def _order_access(
    solved: dict[str, Any],
    order_id: str,
) -> tuple[str | None, float, list[str]]:
    """Assigned depot id, minutes depot→order, and street names for one order."""
    id_to_node = solved["id_to_node"]
    nx_g = solved["nx_graph"]
    depot_id = None
    for route in solved["routes"]:
        if order_id in route["order_ids"]:
            depot_id = route["depot_id"]
            break
    if depot_id is None:
        # Fall back to the nearest reachable depot.
        all_ids = solved["all_ids"]
        if order_id not in all_ids:
            return None, BLOCKED_WEIGHT, []
        oloc = all_ids.index(order_id)
        best = None
        for d, did in enumerate(DEPOT_IDS):
            minutes = float(solved["cost"][d, oloc])
            if best is None or minutes < best[0]:
                best = (minutes, did)
        if best is None or best[0] >= REACHABLE_WEIGHT:
            return None, BLOCKED_WEIGHT, []
        depot_id = best[1]
    src = int(id_to_node[depot_id]["index"])
    dst = int(id_to_node[order_id]["index"])
    minutes, names = _corridor_between(nx_g, src, dst)
    return depot_id, minutes, names


def solve_flood_aware_dispatch(
    *,
    hour: int,
    flood_cells: list[dict[str, Any]],
    vehicle_type: str = "ambulance",
    intervention_diff: list[dict[str, Any]] | None = None,
    root: Path | None = None,
    solver_backend: str | None = None,
    step: int | None = None,
    allow_cpu_fallback: bool = False,
) -> dict[str, Any]:
    """Dispatch flood-safe routes for one storm hour and compare them to T+0h.

    Parameters
    ----------
    hour:
        Storm hour in ``0..24``. Edge depth is ``h(e, t)`` interpolated from
        ``flood_cells[*].h_hourly``.
    flood_cells:
        SFINCS (or StormScope) cells with ``lon``, ``lat``, and ``h_hourly``.
    vehicle_type:
        ``ambulance`` (0.25 m), ``swift_water_truck`` (0.65 m), or
        ``dep_pump_truck`` (0.45 m).
    intervention_diff:
        Optional points ``{lon, lat, delta_h_m}`` added to the depth field
        before the impedance law. Pass ``None`` when the desk intervention
        is off.
    solver_backend:
        ``nvidia_cuopt_gpu`` (default when cuOpt imports) or ``cpu_fallback``.
    """
    if vehicle_type not in VEHICLE_H_MAX:
        raise ValueError(
            f"vehicle_type must be one of {sorted(VEHICLE_H_MAX)}; got {vehicle_type!r}"
        )
    hour_i = int(hour)
    if hour_i < 0 or hour_i > 24:
        raise ValueError(f"hour must be in 0..24; got {hour_i}")
    if step is not None and (int(step) < 0 or int(step) > 144):
        raise ValueError(f"step must be a 10-minute frame index in 0..144; got {step}")

    backend = solver_backend or DEFAULT_SOLVER_BACKEND
    if backend not in {"nvidia_cuopt_gpu", "cpu_fallback"}:
        raise ValueError(f"unknown solver_backend {backend!r}")
    if backend == "nvidia_cuopt_gpu" and not CUOPT_AVAILABLE:
        if not allow_cpu_fallback:
            raise CuOptUnavailableError(f"cuOpt is not importable: {CUOPT_IMPORT_ERROR}")
        backend = "cpu_fallback"

    graph = load_emergency_road_graph(root)
    wet = _solve_one(
        graph,
        flood_cells,
        hour=hour_i,
        vehicle_type=vehicle_type,
        intervention_diff=intervention_diff,
        backend=backend,
        step=step,
        allow_cpu_fallback=allow_cpu_fallback,
    )
    # Keep the T+0h comparison on the same solver that produced the storm routes.
    dry = _solve_one(
        graph,
        flood_cells,
        hour=0,
        vehicle_type=vehicle_type,
        intervention_diff=intervention_diff,
        backend=wet["solved_backend"],
        step=0 if step is not None else None,
    )

    comparable_ids = [oid for oid in wet["served_order_ids"] if oid in set(dry["served_order_ids"])]
    # Fair detour: dry travel for the same delivered orders, re-optimized at T+0h.
    if comparable_ids and set(comparable_ids) != set(dry["served_order_ids"]):
        # Sum depot→order→depot dry minutes on the wet assignment. This stays
        # in minutes and ignores orders the flood made unreachable.
        dry_same = 0.0
        for route in wet["routes"]:
            for oid in route["order_ids"]:
                if oid not in comparable_ids:
                    continue
                _depot, _mins, _names = _order_access(dry, oid)
                # Use the dry route's own ETA share when the dry solver served it.
                dry_same += _mins * 2.0
        # Prefer the full dry fleet ETA when the order sets match; otherwise
        # the out-and-back sum above is only a ceiling. Recompute properly:
        dry_same = _eta_for_orders(dry, comparable_ids)
    else:
        dry_same = float(dry["total_eta_min"])

    detour = round(float(wet["total_eta_min"]) - dry_same, 2)
    rerouted: list[dict[str, Any]] = []
    new_names: list[str] = []
    for oid in wet["served_order_ids"]:
        node = wet["id_to_node"][oid]
        w_depot, w_min, w_names = _order_access(wet, oid)
        d_depot, d_min, d_names = _order_access(dry, oid)
        changed = w_names != d_names or (math.isfinite(d_min) and w_min > d_min + 0.5) or w_depot != d_depot
        if not changed:
            continue
        for name in w_names:
            if name not in d_names and name not in new_names:
                new_names.append(name)
        rerouted.append(
            {
                "id": oid,
                "name": node["name"],
                "kind": node["kind"],
                "depot_id": w_depot,
                "dry_depot_id": d_depot,
                "flood_eta_min": None if w_min >= REACHABLE_WEIGHT else round(w_min, 2),
                "dry_eta_min": None if d_min >= REACHABLE_WEIGHT else round(d_min, 2),
                "flood_corridor": w_names,
                "dry_corridor": d_names,
            }
        )

    corridor_tokens = ("Bridge", "Tunnel", "BQE", "FDR", "Expy", "Pkwy", "Verrazzano", "RFK")
    blocked_names = {str(c["name"]) for c in wet["blocked_corridors"]}
    # Name the streets the flood route added, not the segments it had to abandon.
    open_names = [n for n in new_names if n not in blocked_names]
    preferred = [n for n in open_names if any(tok in n for tok in corridor_tokens)]
    summary_names = preferred or open_names or new_names

    public_routes = []
    for route in wet["routes"]:
        public = {k: v for k, v in route.items() if k != "vehicle_index"}
        public_routes.append(public)

    summary = _impact_summary(
        detour,
        int(wet["segments_flooded_over_0_30m"]),
        float(wet["hospitals_reachable_pct"]),
        summary_names[:3],
    )
    return {
        "solver_backend": wet["solved_backend"],
        "solver_telemetry": wet["solver_telemetry"],
        "matrix_source": wet["matrix_source"],
        "gpu_error": wet["gpu_error"],
        "cuopt_available": CUOPT_AVAILABLE,
        "hour": hour_i,
        "step": None if step is None else int(step),
        "lead_minutes": None if step is None else int(step) * 10,
        "vehicle_type": vehicle_type,
        "h_max_m": VEHICLE_H_MAX[vehicle_type],
        "intervention_applied": bool(intervention_diff),
        "routes": public_routes,
        "total_eta_min": wet["total_eta_min"],
        "dry_baseline_eta_min": dry["total_eta_min"],
        "dry_comparable_eta_min": round(dry_same, 2),
        "detour_delay_min": detour,
        "blocked_segments_count": wet["blocked_segments_count"],
        "segments_flooded_over_0_30m": wet["segments_flooded_over_0_30m"],
        "blocked_corridors": wet["blocked_corridors"],
        "rerouted_orders": rerouted,
        "infeasible_orders": wet["infeasible_orders"],
        "hospitals_reachable_pct": wet["hospitals_reachable_pct"],
        "impact_summary": summary,
        "graph_cache": GRAPH_CACHE_REL,
        "n_nodes": len(graph["nodes"]),
        "n_edges": len(graph["edges"]),
    }


def _eta_for_orders(solved: dict[str, Any], order_ids: list[str]) -> float:
    """Re-sequence ``order_ids`` on the already-built dry cost matrix."""
    if not order_ids:
        return 0.0
    all_ids = solved["all_ids"]
    cost = solved["cost"]
    present = [oid for oid in order_ids if oid in all_ids]
    if not present:
        return 0.0
    depot_locs = list(range(len(DEPOT_IDS)))
    order_locs = [all_ids.index(oid) for oid in present]
    seqs = _sequences_from_assignment(depot_locs, order_locs, cost)
    return round(sum(float(s["eta_min"]) for s in seqs if float(s["eta_min"]) < REACHABLE_WEIGHT), 2)
