"""Parametric depth–damage loss for the cockpit scene (buildings · lifelines & transit · arterial roads).

Replaces the old desk heuristic (``$85k × (depth − 0.05 m)`` per building, uncapped, plus a flat
``$0.35M`` per compromised facility / ``$0.12M`` per subway entrance).

Method (HAZUS-style: replacement value × monotone depth–damage ratio, evaluated at each asset's
forecast PEAK depth, which already includes the sewer-clogging gain):

* **Buildings** — USACE EGM 01-03 generic depth–damage functions (one storey, no basement):
  structure and contents (contents expressed as % of structure value), with depth measured relative
  to the first floor (grade depth − ``FIRST_FLOOR_HEIGHT_M``). Exposed value = footprint area × the
  floors in contact with water (ground floor; +1 per 3.2 m of depth) × NYC construction cost.
* **Critical lifelines & transit** — hospitals, substations, subway entrances: per-facility exposed
  replacement value × an equipment-submergence curve (electrical / mechanical gear at or below grade).
* **Arterial roadways** — HAZUS major-road replacement cost per km × a resurfacing / washout curve,
  applied to the flooded centreline length.

Every curve is monotone non-decreasing in depth, so loss can only grow with depth / sewer blockage.
All parameters are module constants and are returned in ``basis`` so the UI can show them.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

FT_PER_M = 3.28084
M2_TO_FT2 = 10.7639

# USACE EGM 01-03, 1-storey no basement: depth above first floor (ft) → % of structure value
EGM_STRUCTURE_FT: tuple[tuple[float, float], ...] = (
    (-2.0, 0.0), (-1.0, 2.5), (0.0, 13.4), (1.0, 23.3), (2.0, 32.1), (3.0, 40.1),
    (4.0, 47.1), (5.0, 53.2), (6.0, 58.6), (7.0, 63.2), (8.0, 67.2),
)
# Contents, same reference, as % of STRUCTURE value
EGM_CONTENTS_FT: tuple[tuple[float, float], ...] = (
    (-2.0, 0.0), (-1.0, 2.4), (0.0, 8.1), (1.0, 13.3), (2.0, 17.9), (3.0, 22.0),
    (4.0, 25.7), (5.0, 28.8), (6.0, 31.5), (7.0, 33.8), (8.0, 35.7),
)
# Equipment submergence (switchgear, pumps, elevators/escalators, signals): grade depth (m) → ratio
LIFELINE_CURVE_M: tuple[tuple[float, float], ...] = (
    (0.0, 0.0), (0.15, 0.05), (0.5, 0.20), (1.0, 0.40), (2.0, 0.60), (3.0, 0.70),
)
# Road resurfacing / shoulder washout: depth on the carriageway (m) → ratio of replacement cost
ROAD_CURVE_M: tuple[tuple[float, float], ...] = (
    (0.0, 0.0), (0.15, 0.01), (0.5, 0.05), (1.0, 0.10), (2.0, 0.15), (3.0, 0.20),
)

FIRST_FLOOR_HEIGHT_M = 0.30  # typical NYC first-floor elevation above grade (stoop / slab)
STOREY_HEIGHT_M = 3.2
BUILDING_COST_USD_PER_FT2 = 220.0  # RSMeans-style national ~$170/ft² × NYC location factor ~1.3
LIFELINE_EXPOSED_VALUE_USD = {
    "hospital": 40_000_000.0,  # ground floor + basement MEP / imaging (not the whole campus)
    "substation": 25_000_000.0,  # HAZUS medium-voltage substation replacement
    "subway": 3_000_000.0,  # per entrance/station: pumps, escalators, signals, electrical
}
ROAD_COST_USD_PER_KM = 10_000_000.0  # HAZUS major road (4 lanes)
ROAD_CLOSURE_DEPTH_M = 0.15
DAMAGE_THRESHOLD_M = 0.05

SECTORS = {
    "buildings": "Buildings",
    "lifelines_transit": "Critical Lifelines & Transit",
    "arterial_roads": "Arterial Roadways",
}


def _interp(curve: Iterable[tuple[float, float]], x: float) -> float:
    pts = list(curve)
    if not math.isfinite(x) or x <= pts[0][0]:
        return float(pts[0][1])
    if x >= pts[-1][0]:
        return float(pts[-1][1])
    for (x0, y0), (x1, y1) in zip(pts[:-1], pts[1:]):
        if x0 <= x <= x1:
            return float(y0 + (y1 - y0) * (x - x0) / (x1 - x0)) if x1 > x0 else float(y1)
    return float(pts[-1][1])


def building_damage_ratio(depth_grade_m: float) -> float:
    """Structure + contents damage as a fraction of structure value (can exceed 1 only above 8 ft)."""
    if depth_grade_m <= DAMAGE_THRESHOLD_M:
        return 0.0
    ft = (depth_grade_m - FIRST_FLOOR_HEIGHT_M) * FT_PER_M
    return (_interp(EGM_STRUCTURE_FT, ft) + _interp(EGM_CONTENTS_FT, ft)) / 100.0


def lifeline_damage_ratio(depth_m: float) -> float:
    return 0.0 if depth_m <= DAMAGE_THRESHOLD_M else _interp(LIFELINE_CURVE_M, depth_m)


def road_damage_ratio(depth_m: float) -> float:
    return 0.0 if depth_m < ROAD_CLOSURE_DEPTH_M else _interp(ROAD_CURVE_M, depth_m)


def _polygon_area_m2(poly: Any) -> float:
    try:
        pts = [(float(p[0]), float(p[1])) for p in poly]
    except Exception:
        return 0.0
    if len(pts) < 3:
        return 0.0
    lat0 = math.radians(sum(p[1] for p in pts) / len(pts))
    kx, ky = 111_320.0 * math.cos(lat0), 110_540.0
    xy = [(p[0] * kx, p[1] * ky) for p in pts]
    a = 0.0
    for (x0, y0), (x1, y1) in zip(xy, xy[1:] + xy[:1]):
        a += x0 * y1 - x1 * y0
    return abs(a) / 2.0


def _path_length_km(path: Any) -> float:
    try:
        pts = [(float(p[0]), float(p[1])) for p in path]
    except Exception:
        return 0.0
    tot = 0.0
    for (lo0, la0), (lo1, la1) in zip(pts[:-1], pts[1:]):
        kx = 111.320 * math.cos(math.radians((la0 + la1) / 2.0))
        tot += math.hypot((lo1 - lo0) * kx, (la1 - la0) * 110.540)
    return tot


def _peak_depth(a: dict[str, Any], bias_m: float) -> float:
    series = a.get("depth_hourly") or []
    try:
        peak = max(float(v) for v in series) if series else float(a.get("peak_depth_m") or 0.0)
    except (TypeError, ValueError):
        peak = float(a.get("peak_depth_m") or 0.0)
    return max(0.0, peak - bias_m)


def asset_sector(a: dict[str, Any]) -> str | None:
    t = str(a.get("type") or "").lower()
    if t == "building":
        return "buildings"
    if t in LIFELINE_EXPOSED_VALUE_USD:
        return "lifelines_transit"
    if t == "road":
        return "arterial_roads"
    return None  # sensors / 311 pins carry no exposure


def asset_loss(a: dict[str, Any], *, bias_m: float = 0.0) -> dict[str, Any] | None:
    """Replacement value, damage ratio and damage (USD) at the asset's forecast peak depth."""
    sector = asset_sector(a)
    if sector is None:
        return None
    t = str(a.get("type") or "").lower()
    depth = _peak_depth(a, bias_m)
    if sector == "buildings":
        area_m2 = _polygon_area_m2(a.get("polygon"))
        if area_m2 <= 0:
            area_m2 = 150.0  # median NYC rowhouse footprint when the polygon is missing
        floors_total = max(1, round(float(a.get("height_m") or STOREY_HEIGHT_M) / STOREY_HEIGHT_M))
        floors_wet = min(floors_total, 1 + int(max(0.0, depth - FIRST_FLOOR_HEIGHT_M) // STOREY_HEIGHT_M))
        value = area_m2 * M2_TO_FT2 * floors_wet * BUILDING_COST_USD_PER_FT2
        ratio = building_damage_ratio(depth)
    elif sector == "lifelines_transit":
        value = LIFELINE_EXPOSED_VALUE_USD[t]
        ratio = lifeline_damage_ratio(depth)
    else:
        value = _path_length_km(a.get("path")) * ROAD_COST_USD_PER_KM
        ratio = road_damage_ratio(depth)
    return {
        "sector": sector,
        "peak_depth_m": round(depth, 3),
        "replacement_usd": round(value, 0),
        "damage_ratio": round(ratio, 4),
        "damage_usd": round(value * ratio, 0),
    }


def scene_loss(assets: list[dict[str, Any]], *, depth_bias_m: float | None = None) -> dict[str, Any]:
    """Sector breakdown at forecast peak, raw and (if a validation bias is known) bias-adjusted."""

    def _sum(bias: float) -> dict[str, Any]:
        sectors = {k: {"label": v, "musd": 0.0, "n_assets": 0, "n_damaged": 0} for k, v in SECTORS.items()}
        for a in assets:
            r = asset_loss(a, bias_m=bias)
            if r is None:
                continue
            s = sectors[r["sector"]]
            s["n_assets"] += 1
            if r["damage_usd"] > 0:
                s["n_damaged"] += 1
                s["musd"] += r["damage_usd"] / 1e6
        for s in sectors.values():
            s["musd"] = round(s["musd"], 2)
        return {"total_musd": round(sum(s["musd"] for s in sectors.values()), 2), "sectors": sectors}

    raw = _sum(0.0)
    out: dict[str, Any] = {
        "method": "HAZUS-style depth–damage (USACE EGM 01-03 buildings; equipment & road curves)",
        "evaluated_at": "forecast peak depth per asset (includes sewer-clogging gain)",
        **raw,
        "basis": [
            f"Buildings: EGM 01-03 1-storey/no-basement structure+contents, first floor {FIRST_FLOOR_HEIGHT_M} m above grade, "
            f"${BUILDING_COST_USD_PER_FT2:.0f}/ft² × footprint × wetted floors",
            "Lifelines: exposed value hospital $40M · substation $25M (HAZUS medium-voltage) · subway entrance $3M; "
            "equipment curve 5% @0.15 m → 40% @1 m → 70% @3 m",
            f"Roads: ${ROAD_COST_USD_PER_KM / 1e6:.0f}M/km (HAZUS major road) × 1% @0.15 m → 10% @1 m → 20% @3 m",
            f"Scope: only the {raw['sectors']['buildings']['n_assets']} buildings, "
            f"{raw['sectors']['lifelines_transit']['n_assets']} lifelines and {raw['sectors']['arterial_roads']['n_assets']} "
            "arterials in this scene — not every NYC building; read it as a lower bound, not a citywide total",
        ],
    }
    if depth_bias_m is not None and math.isfinite(depth_bias_m) and depth_bias_m > 0:
        adj = _sum(float(depth_bias_m))
        out["bias_adjusted"] = {"depth_bias_m": round(float(depth_bias_m), 3), **adj}
    return out


def attach_asset_losses(assets: list[dict[str, Any]], *, depth_bias_m: float | None = None) -> None:
    """Annotate each exposed asset in place (Asset Inspector reads these)."""
    bias = float(depth_bias_m) if depth_bias_m is not None and math.isfinite(depth_bias_m) and depth_bias_m > 0 else None
    for a in assets:
        r = asset_loss(a)
        if r is None:
            continue
        a["damage_usd"] = r["damage_usd"]
        a["replacement_usd"] = r["replacement_usd"]
        a["damage_ratio"] = r["damage_ratio"]
        a["loss_sector"] = r["sector"]
        if bias is not None:
            ra = asset_loss(a, bias_m=bias)
            a["damage_usd_bias_adjusted"] = ra["damage_usd"] if ra else 0.0
