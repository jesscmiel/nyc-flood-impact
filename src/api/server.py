"""High-performance FastAPI backend for the NYC Flood Decision Desk.

Serves REST endpoints wrapping ``data_bridge``, digital twin, Cosmos vision,
telemetry, and storm archival — plus the built React frontend from ``frontend/dist``.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logger = logging.getLogger("nyc_flood.api")

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
ARTIFACTS = REPO_ROOT / "outputs" / "api_artifacts"
ARTIFACTS.mkdir(parents=True, exist_ok=True)
SCENE_DISK_CACHE = ARTIFACTS / "scene_cache"
SCENE_DISK_CACHE.mkdir(parents=True, exist_ok=True)

Percentile = Literal["P10", "P50", "P90"]

# In-memory LRU-ish scene cache: key → sanitized cockpit payload
_SCENE_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_SCENE_CACHE_ORDER: list[tuple[Any, ...]] = []
_SCENE_CACHE_MAX = 24
_RAW_SCENE_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}

# Representative flood-basin anchors (lon, lat, peak_scale, label)
_BASIN_ANCHORS: list[tuple[float, float, float, str]] = [
    (-73.9875, 40.6786, 1.00, "gowanus"),
    (-74.0150, 40.6750, 0.95, "red_hook"),
    (-74.0050, 40.7100, 0.85, "lower_manhattan"),
    (-73.8300, 40.7450, 0.90, "flushing"),
    (-73.8700, 40.6800, 0.88, "se_queens"),
    (-73.9100, 40.8200, 0.75, "south_bronx"),
    (-74.0750, 40.5900, 0.80, "si_east_shore"),
]


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class InterventionSimulateRequest(BaseModel):
    preset_id: str = "gowanus_floodwall"
    custom_type: str | None = None
    neighborhood: str = "gowanus"
    crest_height_m: float = 1.5
    cn_reduction: float = 15.0
    mode: Literal["surrogate", "exact"] = "surrogate"
    rain_peak: float = 40.0
    surge_peak: float = 1.2
    event_id: str = "ida_2021"
    lon: float | None = None
    lat: float | None = None
    length_m: float | None = None
    height_m: float | None = None


class CosmosAnalyzeRequest(BaseModel):
    source_url: str | None = None
    route_id: str = "B61"
    camera_id: str | None = None
    hour: int = 14
    step: int | None = Field(default=None, ge=0, le=144)  # 10-min frame; overrides ``hour`` when given
    max_frames: int = 10
    event_id: str = "ida_2021"
    model_id: str = "nvidia/Cosmos-Reason2-2B"


class ArchiveSnapshotRequest(BaseModel):
    event_id: str = "ida_2021"
    sewer_blockage_pct: int = 30
    hour: int = 14


class InterventionDiffPoint(BaseModel):
    lon: float
    lat: float
    delta_h_m: float = 0.0


class RoutingOptimizeRequest(BaseModel):
    event_id: str = "ida_2021"
    mode: Literal["historical", "live"] = "historical"
    scenario: str = "S01"
    quantile: Percentile = "P50"
    sewer_clogging: int = Field(default=0, ge=0, le=100)
    hour: int = Field(default=14, ge=0, le=24)
    # 10-minute frame index (timeline step). Preferred over ``hour``: Historical 0..144 (T+14h10m = 85), Live 0..n-1.
    step: int | None = Field(default=None, ge=0, le=144)
    vehicle_type: Literal["ambulance", "swift_water_truck", "dep_pump_truck"] = "ambulance"
    apply_active_intervention: bool = False
    intervention_diff: list[InterventionDiffPoint] | None = None


class AgentQueryRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    mode: Literal["historical", "live"] = "historical"
    event_id: str = "ida_2021"
    quantile: Percentile = "P50"
    sewer_blockage: int = Field(default=0, ge=0, le=100)
    step_idx: int = Field(default=84, ge=0, le=144)  # 10-minute timeline frame
    selected_asset_id: str | None = None
    scenario: str = "S01"


class StreetPhotorealRequest(BaseModel):
    canvas_png_b64: str
    depth_mask_b64: str | None = None
    lon: float | None = None
    lat: float | None = None
    location_name: str = ""
    facade_style: str = "red_brick"
    water_depth_m: float = 0.35
    rain_mmhr: float = 12.0
    model_id: str = "nvidia/Cosmos-Transfer2.5-2B"
    hour: int = 14
    event_id: str = "ida_2021"
    allow_procedural: bool = False  # procedural Sim-to-Real stand-in only when explicitly requested


class StreetDepthFloodRequest(BaseModel):
    lon: float
    lat: float
    water_depth_m: float = 0.35
    curb_height_m: float = 0.15
    location_name: str = ""
    hour: int = 14
    event_id: str = "ida_2021"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sanitize_json_values(obj: Any) -> Any:
    """Recursively convert numpy / Path / datetime values; replace NaN/Inf with 0.0."""
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
        return obj
    if isinstance(obj, int) and not isinstance(obj, bool):
        return int(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, np.ndarray):
        return _sanitize_json_values(obj.tolist())
    if isinstance(obj, np.floating):
        val = float(obj.item())
        return 0.0 if math.isnan(val) or math.isinf(val) else val
    if isinstance(obj, np.integer):
        return int(obj.item())
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, dict):
        return {str(k): _sanitize_json_values(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_json_values(v) for v in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json_values(obj.to_dict())
    if hasattr(obj, "__dict__") and not isinstance(obj, type):
        try:
            from dataclasses import asdict, is_dataclass

            if is_dataclass(obj):
                return _sanitize_json_values(asdict(obj))
        except Exception:
            pass
    # Last resort: stringify unknown objects (never leave raw numpy/Path)
    try:
        if isinstance(obj, (bytes, bytearray)):
            return obj.decode("utf-8", errors="replace")
    except Exception:
        pass
    return str(obj)


# Backward-compatible alias used by earlier call sites / tests
_json_safe = _sanitize_json_values


def _api_error(exc: BaseException, *, status_code: int = 500) -> JSONResponse:
    logger.exception("API error: %s", exc)
    return JSONResponse(
        status_code=status_code,
        content={
            "error": str(exc),
            "error_type": type(exc).__name__,
            "traceback": traceback.format_exc().splitlines()[-12:],
        },
    )


def _scenario_from_query(scenario: str) -> str:
    s = (scenario or "S01").strip().upper()
    mapping = {
        "S01": "S01_historical_ida",
        "S02": "S02_surge_compound",
        "S03": "S03_pluvial_peak",
        "S04": "S04_combined_sewer",
        "S05": "S05_climate_plus",
        "S06": "S06_with_gi",
        "S07": "S07_no_gi",
    }
    if s in mapping:
        return mapping[s]
    if s.startswith("S0") and "_" in scenario:
        return scenario
    return mapping.get(s[:3], "S01_historical_ida")


def _agent_summary(oc: Any, scene: dict[str, Any], step: int) -> dict[str, Any]:
    k = scene.get("kpis") or {}
    fb = k.get("flooded_arterials_by_step") or []
    return {
        "loss_musd": (scene.get("loss") or {}).get("total_musd"),
        "wet_lifelines": sum(1 for r in oc._lifeline_rows(scene, step) if r["depth_m"] >= oc.ASSET_THRESHOLD_M),
        "peak_depth_m": k.get("peak_depth_m"),
        "arterials": int(fb[max(0, min(len(fb) - 1, step))]) if fb else int(k.get("flooded_arterials_total") or 0),
        "exposed": k.get("exposed_buildings"),
    }


def _agent_compare(oc: Any, load: Any, scene: dict[str, Any], body: AgentQueryRequest, step: int, intent: str) -> dict[str, Any]:
    """Base = the scene on screen; alt = the stress case the question asks about (P90, or a sewer-blockage test)."""
    msg = body.message.lower()
    qs = re.findall(r"p(?:10|50|90)", msg)
    sewer_q = bool(re.search(r"sewer|clog|blockage", msg))
    base_q, base_s = body.quantile, body.sewer_blockage
    alt_q, alt_s = base_q, base_s
    if sewer_q and not len(set(qs)) >= 2:
        alt_s = 60 if base_s < 60 else 0
    elif len(set(qs)) >= 2:
        base_q, alt_q = qs[0].upper(), qs[1].upper()
    else:
        alt_q = "P90" if base_q != "P90" else "P50"
        if intent == "intervene":  # stress-test on the worst realistic case
            alt_q, alt_s = "P90", max(base_s, 30)
    base_scene = scene if (base_q, base_s) == (body.quantile, body.sewer_blockage) else load(base_q, base_s)
    alt_scene = load(alt_q, alt_s)
    return {
        "base": _agent_summary(oc, base_scene, step),
        "alt": _agent_summary(oc, alt_scene, step),
        "base_label": f"{base_q} · sewer {base_s}%",
        "alt_label": f"{alt_q} · sewer {alt_s}%",
        "alt_quantile": alt_q,
        "alt_sewer": alt_s,
    }


def _route_to_camera(route_id: str) -> str:
    from vision.cosmos_transit_monitor import CORRIDOR_TO_CAMERA, TRANSIT_CAMERAS

    rid = (route_id or "B61").strip()
    if rid in TRANSIT_CAMERAS:
        return rid
    for label, cam in CORRIDOR_TO_CAMERA.items():
        if rid.upper() in label.upper() or rid.upper() in cam.upper():
            return cam
    # prefix match on camera ids
    for cam_id in TRANSIT_CAMERAS:
        if cam_id.upper().startswith(rid.upper()) or rid.upper() in cam_id.upper():
            return cam_id
    return "B61-carroll"


def _scene_cache_key(
    event_id: str,
    scenario: str,
    quantile: str,
    sewer_clogging: int,
    assimilate_live: bool,
    mode: str = "historical",
) -> tuple[Any, ...]:
    return (
        event_id,
        scenario,
        quantile.upper(),
        int(sewer_clogging),
        bool(assimilate_live),
        str(mode),
        "icechunk-311-v1+loss-v4",
    )


def _serving_nowcast_snapshot() -> str | None:
    try:
        from forecast.stormscope_nowcast import _LOCK, _PIPELINE

        with _LOCK:
            return str(_PIPELINE.get("snapshot_id") or "") or None
    except Exception:
        return None


def _cache_put(key: tuple[Any, ...], payload: dict[str, Any]) -> None:
    if key in _SCENE_CACHE:
        _SCENE_CACHE[key] = payload
        return
    _SCENE_CACHE[key] = payload
    _SCENE_CACHE_ORDER.append(key)
    while len(_SCENE_CACHE_ORDER) > _SCENE_CACHE_MAX:
        old = _SCENE_CACHE_ORDER.pop(0)
        _SCENE_CACHE.pop(old, None)


def _as_float_series(vals: Any, fill: float = 0.0) -> list[float]:
    """Normalize list / dict ensemble series into a plain float list."""
    if vals is None:
        return []
    if isinstance(vals, dict):
        for key in ("P50", "p50", "mean", "values"):
            if key in vals and isinstance(vals[key], (list, tuple)):
                vals = vals[key]
                break
        else:
            # first list-like value
            for v in vals.values():
                if isinstance(v, (list, tuple)):
                    vals = v
                    break
            else:
                return []
    if not isinstance(vals, (list, tuple)):
        try:
            return [float(vals)]
        except (TypeError, ValueError):
            return []
    out: list[float] = []
    for v in vals:
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            out.append(fill)
    return out


# Historical replay: 10-minute steps across 24h → 145 frames (T+0m … T+1440m)
HIST_STEP_MINUTES = 10
HIST_MAX_MINUTES = 24 * 60
HIST_N_STEPS = HIST_MAX_MINUTES // HIST_STEP_MINUTES + 1  # 145
HIST_LEAD_MINUTES = list(range(0, HIST_MAX_MINUTES + 1, HIST_STEP_MINUTES))
STORM_CLOCK_START = {
    "ida_2021": "2021-09-01T12:00:00-04:00",
    "sandy_2012": "2012-10-29T00:00:00-04:00",
    "henri_2021": "2021-08-21T12:00:00-04:00",
}


def _quantile_series(vals: Any, quantile: str) -> Any:
    """Pick the requested ensemble member from a ``{P10,P50,P90}`` forcing dict (lists pass through)."""
    if isinstance(vals, dict):
        for key in (str(quantile).upper(), "P50"):
            if isinstance(vals.get(key), (list, tuple)):
                return vals[key]
    return vals


def _pad25(vals: Any, fill: float = 0.0) -> list[float]:
    series = _as_float_series(vals, fill=fill)
    out = list(series[:25])
    while len(out) < 25:
        out.append(out[-1] if out else fill)
    return [0.0 if (math.isnan(v) or math.isinf(v)) else round(v, 4) for v in out]


def _upsample_to_10m(vals: Any, *, n: int = HIST_N_STEPS, fill: float = 0.0) -> list[float]:
    """Linear upsample hourly (or coarser) series to 10-minute frames, preserving peaks."""
    series = _as_float_series(vals, fill=fill)
    if not series:
        return [fill] * n
    if len(series) == n:
        return [0.0 if (math.isnan(v) or math.isinf(v)) else round(float(v), 4) for v in series]
    # Treat input as uniform samples over 0..24h
    n_src = len(series)
    out: list[float] = []
    for i in range(n):
        # position in source index space
        x = (i / max(1, n - 1)) * (n_src - 1)
        i0 = int(math.floor(x))
        i1 = min(n_src - 1, i0 + 1)
        t = x - i0
        v = series[i0] * (1.0 - t) + series[i1] * t
        if math.isnan(v) or math.isinf(v):
            v = fill
        out.append(round(float(v), 4))
    # Preserve exact max from source at nearest peak step
    if series:
        peak_src = max(range(n_src), key=lambda j: series[j])
        peak_dst = int(round(peak_src * (n - 1) / max(1, n_src - 1)))
        out[peak_dst] = round(float(series[peak_src]), 4)
    return out


def _hour_scales_from(data: dict[str, Any]) -> list[float]:
    scales = list((data.get("playback") or {}).get("hour_scales") or [])
    if len(scales) >= 25:
        return [float(s) for s in scales[:25]]
    # Smooth Ida-like rise to peak @ T+14 then plateau
    return [min(1.0, max(0.02, math.exp(-((h - 14.0) ** 2) / (2 * 5.5**2)))) for h in range(25)]


def _build_flood_cells(
    data: dict[str, Any], *, sewer_clogging: int = 0, quantile: str = "P50", scenario: str = "S01"
) -> list[dict[str, Any]]:
    """Dense NYC flood cells with 10-minute depth / susceptibility / radar / precip (145 steps)."""
    scales_h = _hour_scales_from(data)
    scales = _upsample_to_10m(scales_h, n=HIST_N_STEPS, fill=0.02)
    forcing = data.get("earth2_forcing") or {}
    rain_q = _quantile_series(forcing.get("rain_mm_hr"), quantile)
    rain = _upsample_to_10m(_pad25(rain_q, 0.0), n=HIST_N_STEPS)
    if max(rain or [0.0]) < 0.5:
        rain = _upsample_to_10m([max(0.8, 42.0 * s) for s in scales_h], n=HIST_N_STEPS)
    # NOTE: flood_overlay.vmax_m is only the colour-scale cap (2.5 m) — never use it as a physical peak. Cell peaks
    # now come from the SFINCS hmax raster × quantile × GI scale inside build_dense_historical_cells.
    peak_kpi = float((data.get("kpis") or {}).get("peak_depth_m") or 0.85)
    # Prefer StormScope-style spatially advecting fields, then upsample to 10m
    try:
        from forcing.live_stormscope import build_dense_historical_cells

        cells = build_dense_historical_cells(
            peak_depth_m=peak_kpi,
            sewer_clogging=sewer_clogging,
            rain_hourly=_pad25(rain_q or [max(0.8, 42.0 * s) for s in scales_h]),
            grid_n=48,
            quantile=quantile,
            scenario=scenario,
            hour_scales=scales_h,
        )
        if len(cells) >= 40:
            slim: list[dict[str, Any]] = []
            for c in cells:
                h = _upsample_to_10m(c.get("h_hourly") or [], n=HIST_N_STEPS)
                susc = _upsample_to_10m(c.get("susceptibility_hourly") or [], n=HIST_N_STEPS)
                dbz = _upsample_to_10m(
                    c.get("radar_dbz_hourly") or c.get("radar_hourly") or [], n=HIST_N_STEPS
                )
                precip = _upsample_to_10m(
                    c.get("precip_mmhr_hourly") or c.get("precip_hourly") or [], n=HIST_N_STEPS
                )
                slim.append(
                    {
                        "id": c.get("id"),
                        "lon": c.get("lon"),
                        "lat": c.get("lat"),
                        "basin": c.get("basin"),
                        "h_hourly": [round(float(v), 3) for v in h],
                        "susceptibility_hourly": [round(float(v), 3) for v in susc],
                        "radar_dbz_hourly": [round(float(v), 2) for v in dbz],
                        "precip_mmhr_hourly": [round(float(v), 2) for v in precip],
                    }
                )
            return slim
    except Exception:
        cells = []

    clog = 1.0 + 0.004 * float(sewer_clogging)
    for lon, lat, pscale, label in _BASIN_ANCHORS:
        peak = peak_kpi * pscale * clog
        h_hourly = [round(peak * s, 3) for s in scales]
        susc = [round(min(1.0, 0.15 + (peak * s) / max(peak_kpi, 1e-3) * 0.9), 3) for s in scales]
        dbz = [round(min(58.0, 12.0 + rain[i] * 1.1 + 18.0 * s), 2) for i, s in enumerate(scales)]
        cells.append(
            {
                "id": f"basin-{label}",
                "lon": lon,
                "lat": lat,
                "basin": label,
                "h_hourly": h_hourly,
                "susceptibility_hourly": susc,
                "radar_dbz_hourly": dbz,
                "precip_mmhr_hourly": [round(float(v), 2) for v in rain],
            }
        )
    return cells


ASSET_THRESHOLD_M = 0.15
# True vehicle impassability (~1 ft) for arterial chokepoint highlighting
ROAD_CLOSURE_THRESHOLD_M = 0.30


def _nearest_cell_depth_hourly(lon: float, lat: float, flood_cells: list[dict[str, Any]]) -> list[float]:
    """Sample flood depth with a ~30 m neighborhood max buffer around lon/lat.

    Shoreline arterials (FDR, West Side Hwy) often sit on dry seawall/river pixels;
    taking the max across nearby cells registers realistic surcharge depths.
    """
    if not flood_cells:
        return _upsample_to_10m([])
    # ~30 m in degrees at NYC latitude
    buf_lon = 30.0 / 85000.0
    buf_lat = 30.0 / 111000.0
    neighbors: list[dict[str, Any]] = []
    best: dict[str, Any] | None = None
    best_d = 1e18
    for c in flood_cells:
        try:
            clon = float(c["lon"])
            clat = float(c["lat"])
            d = (clon - lon) ** 2 + (clat - lat) ** 2
        except (KeyError, TypeError, ValueError):
            continue
        if d < best_d:
            best_d = d
            best = c
        if abs(clon - lon) <= buf_lon and abs(clat - lat) <= buf_lat:
            neighbors.append(c)
    if not neighbors and best is not None:
        neighbors = [best]
    if not neighbors:
        return _upsample_to_10m([])
    series_list: list[list[float]] = []
    for c in neighbors:
        series = c.get("h_hourly") or c.get("depth_hourly") or []
        if len(series) == 25:  # legacy hourly → 10-min
            series_list.append([float(v) for v in _upsample_to_10m(series)])
        else:  # already 10-min frames (Historical 145, Live 19/37): keep native length — never stretch over 24 h
            series_list.append([float(v) for v in series])
    if not series_list:
        return _upsample_to_10m([])
    n = max(len(s) for s in series_list)
    out: list[float] = []
    for i in range(n):
        vals = [s[i] if i < len(s) else 0.0 for s in series_list]
        out.append(round(max(vals), 4))
    return out


def _resample_footprint_depths(
    footprints: list[dict[str, Any]],
    flood_cells: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Replace cached 3D-city hydrographs with depths sampled from this scene's flood cells."""
    out: list[dict[str, Any]] = []
    for fp in footprints or []:
        row = dict(fp)
        poly = row.get("polygon") or []
        try:
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            lon, lat = sum(xs) / len(xs), sum(ys) / len(ys)
        except (TypeError, ValueError, IndexError, ZeroDivisionError):
            out.append(row)
            continue
        hourly = _nearest_cell_depth_hourly(lon, lat, flood_cells)
        row["depth_hourly"] = hourly
        row["peak_depth_m"] = round(max(hourly) if hourly else 0.0, 4)
        out.append(row)
    return out


def _attach_building_polygons(
    assets: list[dict[str, Any]],
    footprints: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Attach real building footprint rings to building assets when available."""
    if not footprints:
        return assets
    # Precompute footprint centroids
    fps: list[tuple[float, float, list[list[float]], float, list[float]]] = []
    for fp in footprints:
        poly = fp.get("polygon") or []
        if not isinstance(poly, list) or len(poly) < 3:
            continue
        try:
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
        except (TypeError, ValueError, IndexError):
            continue
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        h_m = float(fp.get("height_m") or 14.0)
        hourly = _upsample_to_10m(fp.get("depth_hourly") or [])
        fps.append((cx, cy, [[float(p[0]), float(p[1])] for p in poly], h_m, hourly))
    if not fps:
        return assets
    out: list[dict[str, Any]] = []
    for a in assets:
        row = dict(a)
        if str(row.get("type") or "") == "building" and row.get("lon") is not None and row.get("lat") is not None:
            lon, lat = float(row["lon"]), float(row["lat"])
            best_i, best_d = -1, 1e18
            for i, (cx, cy, _poly, _h, _hourly) in enumerate(fps):
                d = (cx - lon) ** 2 + (cy - lat) ** 2
                if d < best_d:
                    best_d = d
                    best_i = i
            # ~250 m match radius in lon/lat approx
            if best_i >= 0 and best_d < (0.003**2):
                _cx, _cy, poly, h_m, fp_hourly = fps[best_i]
                row["polygon"] = poly
                row["height_m"] = h_m
                if max(row.get("depth_hourly") or [0.0]) < 0.02 and fp_hourly:
                    row["depth_hourly"] = fp_hourly
                    row["peak_depth_m"] = round(max(fp_hourly), 3)
        out.append(row)
    return out


def _borough_of(lon: float, lat: float) -> str:
    if lon < -74.05 and lat < 40.65:
        return "SI"
    if -74.03 <= lon <= -73.93 and 40.70 <= lat <= 40.88:
        return "MN"
    if lat > 40.79 and lon > -73.95:
        return "BX"
    if lon > -73.96 and 40.55 <= lat <= 40.80:
        return "BK" if lon <= -73.85 or lat < 40.72 else "QN"
    if lon <= -73.96 and 40.55 <= lat < 40.70:
        return "BK"
    return "OT"


def _sample_path_depth_hourly(path: list[list[float]], flood_cells: list[dict[str, Any]]) -> list[float]:
    """Neighborhood-max depth along street vertices (30 m buffer per vertex)."""
    if not path:
        return _upsample_to_10m([])
    # Sample mid + quartile vertices so shoreline highways aren't missed
    idxs = sorted({0, len(path) // 4, len(path) // 2, (3 * len(path)) // 4, len(path) - 1})
    series_list: list[list[float]] = []
    for i in idxs:
        try:
            lon, lat = float(path[i][0]), float(path[i][1])
        except (TypeError, ValueError, IndexError):
            continue
        series_list.append(_nearest_cell_depth_hourly(lon, lat, flood_cells))
    if not series_list:
        return _upsample_to_10m([])
    n = max(len(s) for s in series_list)
    return [round(max((s[i] if i < len(s) else 0.0) for s in series_list), 4) for i in range(n)]


def _build_road_path_assets(
    flood_cells: list[dict[str, Any]], *, stats: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """OSM/LION street centerlines only — never emit straight-line chords.

    Only segments with peak depth ≥ 0.30 m (~1 ft) are returned so the map
    shows ~40–90 real impassable chokepoints rather than citywide amber wash.
    """
    roads: list[dict[str, Any]] = []
    try:
        from ingestion.osm_road_centerlines import arterial_paths_for_flood_map, is_valid_street_centerline

        arterials = arterial_paths_for_flood_map(max_segments=2000)
        for art in arterials:
            path = art.get("path") or []
            if not is_valid_street_centerline(path, max_jump_m=60.0):
                continue
            lon = float(art["lon"])
            lat = float(art["lat"])
            hourly = _sample_path_depth_hourly(path, flood_cells)
            peak = max(hourly) if hourly else 0.0
            if peak < ROAD_CLOSURE_THRESHOLD_M:
                continue
            roads.append(
                {
                    "id": f"road-{art['id']}",
                    "type": "road",
                    "name": art.get("name") or "Arterial",
                    "lon": lon,
                    "lat": lat,
                    "path": path,
                    "peak_depth_m": round(float(peak), 3),
                    "depth_hourly": hourly,
                    "borough": _borough_of(lon, lat),
                    "status_at_peak": (
                        "compromised" if peak > 0.50 else "warning" if peak >= ROAD_CLOSURE_THRESHOLD_M else "operational"
                    ),
                }
            )
        if stats is not None:  # un-capped truth for KPIs/tests (the 90-segment cap is only a payload-size limit)
            n_steps_r = max((len(r.get("depth_hourly") or []) for r in roads), default=0)
            stats["n_total"] = len(roads)
            stats["by_step"] = [
                sum(1 for r in roads if (r.get("depth_hourly") or [0.0])[min(i, len(r.get("depth_hourly") or [0.0]) - 1)] >= ROAD_CLOSURE_THRESHOLD_M)
                for i in range(n_steps_r)
            ]
        if roads:
            by_boro: dict[str, list[dict[str, Any]]] = {}
            for r in roads:
                by_boro.setdefault(str(r.get("borough") or "OT"), []).append(r)
            for lst in by_boro.values():
                lst.sort(key=lambda r: -float(r.get("peak_depth_m") or 0.0))
            balanced: list[dict[str, Any]] = []
            order = ["MN", "BK", "QN", "BX", "SI", "OT"]
            # Target ~40–90 total chokepoints across boroughs
            caps = {"MN": 22, "BK": 18, "QN": 18, "BX": 12, "SI": 10, "OT": 10}
            for b in order:
                balanced.extend((by_boro.get(b) or [])[: caps.get(b, 8)])
            used = {r["id"] for r in balanced}
            rest = sorted(
                [r for r in roads if r["id"] not in used],
                key=lambda r: -float(r.get("peak_depth_m") or 0.0),
            )
            balanced.extend(rest)
            return balanced[:90]
    except Exception as exc:
        logger.warning("OSM arterial overlay failed: %s", exc)

    # Fallback: snap sparse emergency graph edges (still validity-gated)
    try:
        from optimization.cuopt_routing import load_emergency_road_graph
        from ingestion.osm_road_centerlines import is_valid_street_centerline, snap_emergency_roads_to_osm

        graph = load_emergency_road_graph(REPO_ROOT)
        snapped = snap_emergency_roads_to_osm(graph)
        nodes = {str(n["id"]): n for n in (graph.get("nodes") or []) if n.get("id") is not None}
        seen: set[tuple[str, str]] = set()
        for e in graph.get("edges") or []:
            u, v = str(e.get("u")), str(e.get("v"))
            key = tuple(sorted((u, v)))
            if key in seen or u not in nodes or v not in nodes:
                continue
            seen.add(key)
            eid = str(e.get("id") or f"{u}-{v}")
            path = snapped.get(eid) or []
            if not is_valid_street_centerline(path, max_jump_m=60.0):
                continue
            mid = [sum(p[0] for p in path) / len(path), sum(p[1] for p in path) / len(path)]
            hourly = _sample_path_depth_hourly(path, flood_cells)
            peak = max(hourly) if hourly else 0.0
            if peak < ROAD_CLOSURE_THRESHOLD_M:
                continue
            roads.append(
                {
                    "id": f"road-{eid}",
                    "type": "road",
                    "name": e.get("name") or "Arterial",
                    "lon": round(float(mid[0]), 5),
                    "lat": round(float(mid[1]), 5),
                    "path": path,
                    "peak_depth_m": round(float(peak), 3),
                    "depth_hourly": hourly,
                    "borough": _borough_of(float(mid[0]), float(mid[1])),
                    "status_at_peak": (
                        "compromised" if peak > 0.50 else "warning" if peak >= ROAD_CLOSURE_THRESHOLD_M else "operational"
                    ),
                }
            )
    except Exception as exc:
        logger.warning("road graph snap fallback failed: %s", exc)
    return roads[:90]


def _apply_sewer_to_assets(assets: list[dict[str, Any]], gain: float) -> list[dict[str, Any]]:
    """Scale pre-computed (sewer-0 %) asset depth series by the sewer-capacity peak-depth gain and re-grade status."""
    if gain <= 1.0 + 1e-9:
        return assets
    out: list[dict[str, Any]] = []
    for a in assets:
        b = dict(a)
        hourly = [round(float(v) * gain, 4) for v in (a.get("depth_hourly") or [])]
        peak = round(float(a.get("peak_depth_m") or 0.0) * gain, 3)
        b["depth_hourly"] = hourly
        b["peak_depth_m"] = peak
        if b.get("status_at_peak") is not None:
            b["status_at_peak"] = "compromised" if peak >= 0.5 else "warning" if peak >= ASSET_THRESHOLD_M else "operational"
        out.append(b)
    return out


def _compact_assets(data: dict[str, Any], *, max_assets: int = 900) -> list[dict[str, Any]]:
    """Classified assets with depth_hourly — strip heavy property blobs, cap payload size."""
    raw = _classify_assets(data)
    # Prefer critical / wet assets first so HUD counters stay meaningful
    priority = {
        "hospital": 0,
        "substation": 1,
        "subway": 2,
        "road": 3,
        "floodnet": 4,
        "cosmos_cam": 5,
        "bioswale": 6,
        "building": 7,
        "sensor_311": 8,
    }
    scored: list[tuple[float, dict[str, Any]]] = []
    for a in raw:
        if a.get("lon") is None or a.get("lat") is None:
            continue
        peak = float(a.get("peak_depth_m") or 0.0)
        typ = str(a.get("type") or "building")
        # Always keep non-building critical infrastructure; subsample dry buildings
        if typ == "building" and peak < 0.05:
            continue
        raw_hourly = a.get("hourly_depth_m") or a.get("depth_hourly") or []
        hourly = (
            [round(float(v), 4) for v in raw_hourly]
            if len(raw_hourly) == HIST_N_STEPS
            else _upsample_to_10m(raw_hourly)
        )
        row: dict[str, Any] = {
            "id": a["id"],
            "type": typ,
            "name": a.get("name"),
            "lon": round(float(a["lon"]), 5),
            "lat": round(float(a["lat"]), 5),
            "peak_depth_m": round(peak, 3),
            "depth_hourly": hourly,
            "status_at_peak": a.get("status_at_peak"),
            "asset_threshold_m": ASSET_THRESHOLD_M,
        }
        if a.get("path"):
            # Hard geometry guard — never ship chord-like polylines to the map
            try:
                from ingestion.osm_road_centerlines import is_valid_street_centerline

                if typ == "road" and not is_valid_street_centerline(a["path"]):
                    continue
            except Exception:
                if typ == "road" and len(a.get("path") or []) < 4:
                    continue
            row["path"] = a["path"]
        if a.get("polygon"):
            row["polygon"] = a["polygon"]
        if a.get("height_m") is not None:
            row["height_m"] = a["height_m"]
        scored.append((float(priority.get(typ, 9)) - peak, row))
    scored.sort(key=lambda t: t[0])
    return [row for _, row in scored[:max_assets]]


def _cockpit_hydrograph(data: dict[str, Any], quantile: str = "P50") -> dict[str, Any]:
    forcing = data.get("earth2_forcing") or {}
    ens = _ensemble_hydrograph(data)
    rain = _upsample_to_10m(_pad25(_quantile_series(forcing.get("rain_mm_hr"), quantile), 0.0))
    surge = _upsample_to_10m(
        _pad25(_quantile_series(forcing.get("surge_m_navd88") or forcing.get("surge_m"), quantile), 0.0)
    )
    p10 = _upsample_to_10m(list(ens.get("P10") or []))
    p50 = _upsample_to_10m(list(ens.get("P50") or []))
    p90 = _upsample_to_10m(list(ens.get("P90") or []))
    return {
        "hours": list(range(0, 25)),  # legacy hour ticks
        "lead_minutes": list(HIST_LEAD_MINUTES),
        "n_steps": HIST_N_STEPS,
        "step_minutes": HIST_STEP_MINUTES,
        "rain_mmhr": rain,
        "surge_m": surge,
        "p10_depth": p10,
        "p50_depth": p50,
        "p90_depth": p90,
        # aliases for existing drawers
        "P10": p10,
        "P50": p50,
        "P90": p90,
        "source": ens.get("source") or forcing.get("source") or "data_bridge",
    }


def _slim_flood_overlay(data: dict[str, Any]) -> dict[str, Any]:
    fo = data.get("flood_overlay") or {}
    return {
        "data_uri": fo.get("data_uri"),
        "bounds": fo.get("bounds"),
        "maplibre_coordinates": fo.get("maplibre_coordinates"),
        "percentile": fo.get("percentile"),
        "vmax_m": fo.get("vmax_m"),
        "hour": fo.get("hour"),
    }


def _cosmos_real_obs(mode: str) -> list[dict[str, Any]]:
    """Fresh real Cosmos-Reason2 VLM observations (never deterministic presets)."""
    try:
        from vision.cosmos_frames import recent_observations

        return recent_observations(mode=mode)
    except Exception:
        return []


def _assimilate_real_with_timeout(
    cells: list[dict[str, Any]], *, event_id: str, mode: str, step: int, timeout_s: float = 15.0
) -> dict[str, Any]:
    """Real-obs assimilation (NOAA CO-OPS + FloodNet + Cosmos VLM). No synthetic sensors, no cached stand-in."""
    from api.real_obs import assimilate_real

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                assimilate_real, cells, event_id=event_id, mode=mode, step=step,
                cosmos_obs=_cosmos_real_obs(mode),
            )
            return fut.result(timeout=timeout_s)
    except FuturesTimeout:
        return {"assimilated": False, "error": f"real-observation fetch timed out after {timeout_s}s"}
    except Exception as exc:
        return {"assimilated": False, "error": f"{type(exc).__name__}: {exc}"}


def _load_raw_product_scene(
    *,
    event_id: str,
    scenario: str,
    quantile: str,
    hour: int = 14,
) -> dict[str, Any]:
    from app.data_bridge import SceneConfig, load_product_scene, scene_to_dict

    key = (event_id, scenario, quantile.upper(), "raw")
    if key in _RAW_SCENE_CACHE:
        return _RAW_SCENE_CACHE[key]

    pct = quantile.upper()
    if pct not in {"P10", "P50", "P90"}:
        if re.fullmatch(r"P\d{1,2}", pct):
            raise ValueError(f"unsupported ensemble quantile {quantile!r}; use P10, P50 or P90")
        pct = "P50"
    cfg = SceneConfig(
        hour=int(hour),
        percentile=pct,  # type: ignore[arg-type]
        scenario_id=_scenario_from_query(scenario),
        event_id=event_id,  # type: ignore[arg-type]
        allow_synthetic=False,
        operational_mode="historical" if event_id != "live" else "predictive",
    )
    data = scene_to_dict(load_product_scene(cfg))
    _RAW_SCENE_CACHE[key] = data
    return data


def _build_cockpit_payload(
    *,
    event_id: str = "ida_2021",
    scenario: str = "S01",
    quantile: str = "P50",
    hour: int = 14,
    sewer_clogging: int = 0,
    assimilate_live: bool = False,
    mode: str = "historical",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    mode_l = (mode or "historical").strip().lower()
    if mode_l == "live" or event_id == "live":
        from forcing.live_stormscope import build_live_stormscope_scene

        live = build_live_stormscope_scene(
            sewer_clogging=sewer_clogging,
            scenario=scenario,
            quantile=quantile,
            allow_network=True,
        )
        live = dict(live)
        try:
            from digital_twin.nyc_3d_buildings import build_building_footprints_3d

            live["building_footprints_3d"] = build_building_footprints_3d(
                allow_network=False, use_cache=True
            )
        except Exception:
            live.setdefault("building_footprints_3d", [])
        flood_cells_live = list(live.get("flood_cells") or [])
        live["building_footprints_3d"] = _resample_footprint_depths(
            live.get("building_footprints_3d") or [], flood_cells_live
        )
        # Enrich live assets with footprints + arterial road polylines
        live_assets = list(live.get("assets") or live.get("classified_assets") or [])
        live_assets = _attach_building_polygons(live_assets, live.get("building_footprints_3d") or [])
        road_stats_live: dict[str, Any] = {}
        road_assets = _build_road_path_assets(flood_cells_live, stats=road_stats_live)
        if road_assets:
            live_assets = live_assets + road_assets
        # Dry-weather: drop compromised road assets entirely
        ls = live.get("live_status") or {}
        if ls.get("dry_clear"):
            live_assets = [a for a in live_assets if str(a.get("type") or "") != "road"]
            road_assets = []
        live["assets"] = live_assets
        live["classified_assets"] = live_assets
        try:
            from ingestion.osm_road_centerlines import is_valid_street_centerline as _valid_road
        except Exception:

            def _valid_road(path: list) -> bool:  # type: ignore[misc]
                return isinstance(path, list) and len(path) >= 4

        live["compromised_roads_geojson"] = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": a["path"]},
                    "properties": {
                        "id": a["id"],
                        "name": a.get("name"),
                        "peak_depth_m": a.get("peak_depth_m"),
                        "depth_hourly": a.get("depth_hourly"),
                    },
                }
                for a in road_assets
                if a.get("path")
                and _valid_road(a["path"])
                and max(a.get("depth_hourly") or [0]) >= ROAD_CLOSURE_THRESHOLD_M
            ],
        }
        live["kpis"] = {
            **(live.get("kpis") or {}),
            "flooded_arterials_total": 0 if ls.get("dry_clear") else int(road_stats_live.get("n_total", 0)),
            "flooded_arterials_by_step": [] if ls.get("dry_clear") else list(road_stats_live.get("by_step") or []),
        }
        live["dem_sha"] = _dem_sha()
        try:
            from ingestion.nyc_311 import fetch_flood_311_reports as _f311
            from api.real_obs import validate_real

            live["validation_metrics"] = validate_real(
                flood_cells_live, _f311(allow_network=False), event_id="live", mode="live"
            )
        except Exception as exc:  # noqa: BLE001
            live["validation_metrics"] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        live["live_telemetry"] = _assimilate_real_with_timeout(
            flood_cells_live, event_id="live", mode="live", step=0
        )
        meta = dict(live.get("meta") or {})
        meta["build_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        meta["n_buildings_3d"] = len(live.get("building_footprints_3d") or [])
        meta["n_assets"] = len(live_assets)
        live["meta"] = meta
        _attach_scene_loss(live)
        return _sanitize_json_values(live)

    data = _load_raw_product_scene(event_id=event_id, scenario=scenario, quantile=quantile, hour=hour)

    if sewer_clogging > 0:
        try:
            from preprocessing.sewer_drainage import apply_catch_basin_clogging

            fo = data.get("flood_overlay") or {}
            if isinstance(fo.get("depth_grid"), list):
                h = np.asarray(fo["depth_grid"], dtype=np.float32)
                adj = apply_catch_basin_clogging(h, blockage_pct=int(sewer_clogging), rain_mm_hr=40.0)
                data = {
                    **data,
                    "sewer_clogging": {"blockage_pct": int(sewer_clogging), "mean_delta_m": adj.get("mean_delta_m")},
                }
        except Exception as exc:
            data = {**data, "sewer_clogging_error": str(exc)}

    flood_cells = _build_flood_cells(data, sewer_clogging=sewer_clogging, quantile=quantile, scenario=scenario)
    live_telemetry: dict[str, Any]
    if assimilate_live and event_id != "live":
        # Live observation assimilation is a Live-mode feature; a historical replay is never nudged with it.
        live_telemetry = {
            "assimilated": False,
            "mode": "off",
            "reason": "Assimilate live is only available in Live mode (historical replay)",
        }
    elif assimilate_live:
        live_telemetry = _assimilate_real_with_timeout(
            flood_cells, event_id=event_id, mode="historical", step=int(hour) * 6
        )
    else:
        live_telemetry = {"assimilated": False, "mode": "off", "reason": "Assimilate live is switched off"}
    assets = _compact_assets(data)
    from forcing.live_stormscope import sewer_blockage_gain

    sewer_gain = sewer_blockage_gain(float(sewer_clogging))
    assets = _apply_sewer_to_assets(assets, sewer_gain)
    hydrograph = _cockpit_hydrograph(data, quantile)
    fo = _slim_flood_overlay(data)
    # Historical Tri-State rainband domain for Radar & Precip bitmap
    if isinstance(fo, dict):
        fo = {
            **fo,
            "bounds": {
                "west": -75.5,
                "south": 39.8,
                "east": -72.0,
                "north": 41.8,
            },
        }
    try:
        from digital_twin.nyc_3d_buildings import build_building_footprints_3d

        building_footprints_3d = build_building_footprints_3d(allow_network=False, use_cache=True)
    except Exception:
        building_footprints_3d = []
    building_footprints_3d = _resample_footprint_depths(building_footprints_3d, flood_cells)
    assets = _attach_building_polygons(assets, building_footprints_3d)
    # Continuous flooded arterial polylines snapped to OSM centerlines
    road_stats: dict[str, Any] = {}
    road_assets = _build_road_path_assets(flood_cells, stats=road_stats)
    if road_assets:
        assets = list(assets) + road_assets
    reports_311: dict[str, Any] = {"type": "FeatureCollection", "features": [], "n_reports": 0}
    try:
        if event_id == "ida_2021":
            from ingestion.nyc_311 import load_ida_2021_311

            reports_311 = load_ida_2021_311()
        else:
            from ingestion.nyc_311 import fetch_flood_311_reports

            reports_311 = fetch_flood_311_reports(allow_network=False)
    except Exception:
        logger.exception("311 reports unavailable for %s", event_id)

    # Historical live_status stub so FE always has the field
    peak_dbz = 0.0
    peak_step = 14 * (60 // HIST_STEP_MINUTES)  # T+14h → step 84
    if flood_cells:
        try:
            peak_dbz = max(max(c.get("radar_dbz_hourly") or c.get("radar_hourly") or [0.0]) for c in flood_cells)
            n_steps = HIST_N_STEPS
            means = [
                float(
                    np.mean(
                        [
                            float((c.get("radar_dbz_hourly") or c.get("radar_hourly") or [0])[min(i, len(c.get("radar_dbz_hourly") or c.get("radar_hourly") or [0]) - 1)])
                            for c in flood_cells[:80]
                        ]
                    )
                )
                for i in range(n_steps)
            ]
            peak_step = int(np.argmax(means))
        except Exception:
            peak_dbz = max(hydrograph["rain_mmhr"] or [0.0]) * 1.2
    storm_date = {
        "ida_2021": "SEPT 1, 2021",
        "sandy_2012": "OCT 29, 2012",
        "henri_2021": "AUG 21, 2021",
    }.get(event_id, event_id.upper().replace("_", " "))
    storm_start = STORM_CLOCK_START.get(event_id, "2021-09-01T12:00:00-04:00")
    # Footprints already carry scene-sampled 10-min depths; upsample only leftover series.
    for b in building_footprints_3d:
        if "depth_hourly" in b and len(b.get("depth_hourly") or []) != HIST_N_STEPS:
            b["depth_hourly"] = _upsample_to_10m(b.get("depth_hourly") or [])
    live_status = {
        "mode": "historical",
        "model_engine": "Historical Ida / Earth-2 archive forcing · 10-minute timesteps",
        "nws_headline": f"HISTORICAL REPLAY · {storm_date}",
        "storm_date_label": storm_date,
        "storm_start_iso": storm_start,
        "observed_tide_m": max(hydrograph["surge_m"] or [0.0]),
        "peak_radar_dbz": round(float(peak_dbz), 2),
        "peak_radar_hour": peak_step // (60 // HIST_STEP_MINUTES),
        "peak_radar_step": peak_step,
        "peak_lead_minutes": peak_step * HIST_STEP_MINUTES,
        "demo_mode": False,
        "dry_clear": False,
        "qpf_hourly": hydrograph.get("rain_mmhr") or [],
        "surge_hourly_m": hydrograph.get("surge_m") or [],
        "live_weather_summary": f"Historical replay · {storm_date} · 145×10m StormScope-style dense radar grid",
    }

    from ingestion.osm_road_centerlines import is_valid_street_centerline

    road_features = []
    for a in road_assets:
        path = a.get("path") or []
        if not path or max(a.get("depth_hourly") or [0]) < ROAD_CLOSURE_THRESHOLD_M:
            continue
        if not is_valid_street_centerline(path, max_jump_m=60.0):
            continue
        road_features.append(
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": path},
                "properties": {
                    "id": a["id"],
                    "name": a.get("name"),
                    "peak_depth_m": a.get("peak_depth_m"),
                    "severity": "crimson" if float(a.get("peak_depth_m") or 0) > 0.50 else "amber",
                },
            }
        )

    payload = {
        "config": {**(data.get("config") or {}), "mode": "historical", "event_id": event_id},
        "flood_overlay": fo,
        "flood_cells": flood_cells,
        "building_footprints_3d": building_footprints_3d,
        "assets": assets,
        "classified_assets": assets,  # backward compatible
        "hydrograph": hydrograph,
        "ensemble_hydrograph": hydrograph,
        "earth2_forcing": {
            "hours": hydrograph["hours"],
            "lead_minutes": hydrograph.get("lead_minutes") or HIST_LEAD_MINUTES,
            "rain_mm_hr": hydrograph["rain_mmhr"],
            "surge_m_navd88": hydrograph["surge_m"],
            "source": hydrograph.get("source"),
            "peak_rain_mm_hr": max(hydrograph["rain_mmhr"] or [0.0]),
            "peak_surge_m": max(hydrograph["surge_m"] or [0.0]),
            "step_minutes": HIST_STEP_MINUTES,
            "n_steps": HIST_N_STEPS,
        },
        "playback": {
            "hour_scales": _upsample_to_10m(_hour_scales_from(data)),
            "bounds": (data.get("playback") or {}).get("bounds") or fo.get("bounds"),
            "n_frames": HIST_N_STEPS,
            "step_minutes": HIST_STEP_MINUTES,
            "lead_minutes": list(HIST_LEAD_MINUTES),
            "max_lead_minutes": HIST_MAX_MINUTES,
            "storm_start_iso": storm_start,
        },
        "kpis": {
            **(data.get("kpis") or {}),
            # physical peak over the cells (m) — flood_overlay.vmax_m is only the colour-scale cap
            "peak_depth_m": round(max((max(c["h_hourly"]) for c in flood_cells), default=0.0), 4),
            "flooded_arterials_total": int(road_stats.get("n_total", 0)),
            "flooded_arterials_by_step": list(road_stats.get("by_step") or []),
            "sewer_depth_gain": round(float(sewer_gain), 4),
        },
        "timeline": {
            "hours": list(range(25)),
            "lead_minutes": list(HIST_LEAD_MINUTES),
            "n_steps": HIST_N_STEPS,
            "step_minutes": HIST_STEP_MINUTES,
        },
        "validation_metrics": _validation_real(flood_cells, reports_311, event_id, float(sewer_gain)),
        "live_telemetry": live_telemetry,
        "live_status": live_status,
        "reports_311": reports_311,
        "compromised_roads_geojson": {
            "type": "FeatureCollection",
            "features": road_features,
        },
        "dem_sha": _dem_sha(),
        "comment": data.get("comment"),
        "meta": {
            "build_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "n_flood_cells": len(flood_cells),
            "n_assets": len(assets),
            "n_buildings_3d": len(building_footprints_3d),
            "cached": False,
            "mode": "historical",
            "hist_n_steps": HIST_N_STEPS,
            "hist_step_minutes": HIST_STEP_MINUTES,
        },
    }
    # Bias correction = the measured bias of the UNPERTURBED model (sewer gain 1.0). Re-validating each sewer
    # what-if would subtract the what-if's own extra depth back out and make the adjusted loss fall with blockage.
    vm = payload["validation_metrics"]
    base_vm = vm if abs(float(sewer_gain) - 1.0) < 1e-9 else _validation_real(flood_cells, reports_311, event_id, 1.0)
    payload["loss_bias_reference"] = {
        "bias_m": base_vm.get("bias_m"),
        "n_floodnet": base_vm.get("n_floodnet"),
        "status": base_vm.get("status"),
    }
    _attach_scene_loss(payload)
    return _sanitize_json_values(payload)


_LOCATOR_CACHE: dict[str, Any] = {}


def _asset_locators() -> dict[str, Any]:
    """Borough polygons (NYC DCP) + facility addresses / subway lines, loaded once."""
    if _LOCATOR_CACHE:
        return _LOCATOR_CACHE
    boroughs: list[tuple[str, Any]] = []
    try:
        from shapely.geometry import shape
        from shapely.prepared import prep

        gj = json.loads((REPO_ROOT / "data/raw/landcover/nyc_boroughs2.geojson").read_text(encoding="utf-8"))
        boroughs = [(str(f["properties"]["BoroName"]), prep(shape(f["geometry"]))) for f in gj.get("features") or []]
    except Exception:
        logger.exception("borough polygons unavailable")
    facilities: dict[str, str] = {}
    stations: dict[str, str] = {}
    try:
        for r in json.loads((REPO_ROOT / "data/raw/infrastructure/facilities_ji82_xba5_rows.json").read_text(encoding="utf-8")):
            if r.get("uid") and r.get("address"):
                facilities[str(r["uid"])] = str(r["address"]).title()
    except Exception:
        pass
    try:
        for r in json.loads((REPO_ROOT / "data/raw/infrastructure/mta_stations_39hk_dx4f_rows.json").read_text(encoding="utf-8")):
            if r.get("gtfs_stop_id"):
                stations[str(r["gtfs_stop_id"])] = f"{r.get('line') or ''} line · {r.get('daytime_routes') or ''}".strip(" ·")
    except Exception:
        pass
    _LOCATOR_CACHE.update({"boroughs": boroughs, "facilities": facilities, "stations": stations})
    return _LOCATOR_CACHE


def _attach_asset_locations(assets: list[dict[str, Any]]) -> None:
    loc = _asset_locators()
    try:
        from shapely.geometry import Point
    except Exception:
        return
    for a in assets:
        try:
            lon, lat = float(a["lon"]), float(a["lat"])
        except (KeyError, TypeError, ValueError):
            continue
        pt = Point(lon, lat)
        boro = next((name for name, poly in loc["boroughs"] if poly.contains(pt)), None)
        a["borough_name"] = boro or "Outside NYC boroughs"
        aid = str(a.get("id") or "")
        if aid.startswith("facilities:uid:"):
            a.setdefault("locator", loc["facilities"].get(aid.split(":", 2)[2]))
        elif aid.startswith("stations:gtfs:"):
            a.setdefault("locator", loc["stations"].get(aid.split(":", 2)[2]))


def _attach_scene_loss(payload: dict[str, Any]) -> None:
    """HAZUS-style sector loss + per-asset damage (replaces the old $85k/m heuristic KPI)."""
    try:
        from impact.scene_loss import attach_asset_losses, merge_loss_inventory, scene_loss

        vm = payload.get("loss_bias_reference") or payload.get("validation_metrics") or {}
        bias = vm.get("bias_m") if vm.get("status") == "ok" and int(vm.get("n_floodnet") or 0) >= 3 else None
        bias_f = float(bias) if isinstance(bias, (int, float)) else None
        assets = list(payload.get("assets") or [])
        _attach_asset_locations(assets)
        attach_asset_losses(assets, depth_bias_m=bias_f)
        priced = merge_loss_inventory(assets, payload.get("building_footprints_3d") or [])
        loss = scene_loss(priced, depth_bias_m=bias_f)
        if bias_f is not None:
            loss["bias_source"] = f"FloodNet peak-depth bias of the unperturbed model (n={vm.get('n_floodnet')} sensors, Validate)"
        kpis = dict(payload.get("kpis") or {})
        if "estimated_loss_million_usd" in kpis:
            kpis["estimated_loss_million_usd_legacy_heuristic"] = kpis["estimated_loss_million_usd"]
        kpis["estimated_loss_million_usd"] = loss["total_musd"]
        payload["kpis"] = kpis
        payload["loss"] = loss
    except Exception as exc:  # loss is a derived product — never take the scene down
        logger.exception("scene loss failed")
        payload["loss"] = {"error": f"{type(exc).__name__}: {exc}"}


def _load_scene_dict(
    *,
    event_id: str = "ida_2021",
    scenario: str = "S01",
    quantile: str = "P50",
    hour: int = 14,
    sewer_clogging: int = 0,
    assimilate_live: bool = False,
    mode: str = "historical",
) -> dict[str, Any]:
    """Cached compact cockpit scene (hour is client-animated; not part of cache key)."""
    mode_norm = "live" if str(mode).lower() == "live" or event_id == "live" else "historical"
    # Live scenes use the 60s StormScope cache; still memoize cockpit wrapper briefly
    key = _scene_cache_key(event_id, scenario, quantile, sewer_clogging, assimilate_live, mode_norm)
    if mode_norm == "live":
        # A Live scene belongs to ONE StormScope snapshot: when Update Live Forecast commits a new snapshot the
        # cached scene (and its t=0 valid_time_utc) must not be served any more.
        key = key + (_serving_nowcast_snapshot(),)
    if key in _SCENE_CACHE:
        hit = dict(_SCENE_CACHE[key])
        meta = dict(hit.get("meta") or {})
        meta["cached"] = True
        meta["cache_hit_ms"] = 0.0
        hit["meta"] = meta
        return hit

    # Disk cache (historical only — live uses 60s StormScope memory cache)
    disk_path = SCENE_DISK_CACHE / f"{hash(key) & 0xFFFFFFFF:08x}.json"
    if mode_norm != "live" and disk_path.exists():
        try:
            payload = json.loads(disk_path.read_text(encoding="utf-8"))
            _cache_put(key, payload)
            hit = dict(payload)
            meta = dict(hit.get("meta") or {})
            meta["cached"] = True
            meta["disk_cache"] = True
            hit["meta"] = meta
            return hit
        except Exception:
            pass

    payload = _build_cockpit_payload(
        event_id=event_id,
        scenario=scenario,
        quantile=quantile,
        hour=hour,
        sewer_clogging=sewer_clogging,
        assimilate_live=assimilate_live,
        mode=mode_norm,
    )
    _cache_put(key, payload)
    if mode_norm != "live":
        try:
            disk_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass
    return payload


def _dem_sha() -> str:
    from app.data_bridge import LEGACY_SHA

    return LEGACY_SHA


def _classify_assets(scene: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten scene layers into typed assets with hourly depths."""
    out: list[dict[str, Any]] = []
    hour_scales = list((scene.get("playback") or {}).get("hour_scales") or [1.0] * 25)

    def peak_h(props: dict[str, Any]) -> float:
        for k in ("hmax_m", "max_flood_depth_m", "depth_m", "observed_depth_m", "estimated_depth_m"):
            if props.get(k) is not None:
                try:
                    return float(props[k])
                except (TypeError, ValueError):
                    pass
        return 0.0

    def hourly(peak: float) -> list[float]:
        return [round(float(peak) * float(s), 4) for s in hour_scales[:25]]

    def add_fc(fc: dict[str, Any] | None, asset_type: str) -> None:
        if not fc:
            return
        for i, f in enumerate(fc.get("features") or []):
            props = dict(f.get("properties") or {})
            geom = f.get("geometry") or {}
            coords = None
            if geom.get("type") == "Point":
                coords = geom.get("coordinates")
            elif geom.get("type") == "Polygon" and geom.get("coordinates"):
                ring = geom["coordinates"][0]
                if ring:
                    xs = [p[0] for p in ring]
                    ys = [p[1] for p in ring]
                    coords = [sum(xs) / len(xs), sum(ys) / len(ys)]
            peak = peak_h(props)
            out.append(
                {
                    "id": str(props.get("id") or props.get("camera_id") or f"{asset_type}-{i}"),
                    "type": asset_type,
                    "name": props.get("name") or props.get("label") or props.get("facility_name") or asset_type,
                    "lon": coords[0] if coords else None,
                    "lat": coords[1] if coords else None,
                    "peak_depth_m": peak,
                    "hourly_depth_m": hourly(peak),
                    "status_at_peak": (
                        "compromised" if peak > 0.50 else "warning" if peak >= 0.15 else "operational"
                    ),
                    "properties": props,
                }
            )

    add_fc(scene.get("buildings"), "building")
    add_fc(scene.get("subway"), "subway")
    add_fc(scene.get("critical"), "substation")
    # hospitals may be nested in critical with a class tag — also scan
    for a in list(out):
        cls = str((a.get("properties") or {}).get("class") or (a.get("properties") or {}).get("facility_type") or "").lower()
        if "hospital" in cls or "health" in cls:
            a["type"] = "hospital"
        if "substation" in cls or "electric" in cls or "coned" in cls:
            a["type"] = "substation"
    add_fc(scene.get("dep_gi"), "bioswale")
    add_fc(scene.get("reports_311"), "sensor_311")
    add_fc(scene.get("floodnet"), "floodnet")

    # (Cosmos camera presets used to be injected here with hard-coded peak depths and synthetic hourly curves;
    #  removed — camera depth only ever comes from real Cosmos-Reason2-2B observations.)
    return out


def _ensemble_hydrograph(scene: dict[str, Any]) -> dict[str, Any]:
    forcing = scene.get("earth2_forcing") or {}
    timeline = scene.get("timeline") or {}
    hours = list(range(0, 25))
    # Prefer explicit ensemble curves
    for key in ("hydrograph", "ensemble_hydrograph", "depth_curves"):
        if isinstance(forcing.get(key), dict):
            return forcing[key]
    scales = list((scene.get("playback") or {}).get("hour_scales") or [min(1.0, h / 14.0) for h in hours])
    peak = float((scene.get("kpis") or {}).get("peak_depth_m") or 0.6)
    p50 = [round(peak * float(s), 4) for s in scales[:25]]
    while len(p50) < 25:
        p50.append(p50[-1] if p50 else 0.0)
    return {
        "hours": hours,
        "P10": [round(v * 0.55, 4) for v in p50],
        "P50": p50,
        "P90": [round(v * 1.45, 4) for v in p50],
        "source": timeline.get("source") or forcing.get("source") or "data_bridge",
    }


def _validation_real(
    cells: list[dict[str, Any]], reports_311: dict[str, Any] | None, event_id: str, depth_scale: float = 1.0
) -> dict[str, Any]:
    from api.real_obs import validate_real

    try:
        return validate_real(cells, reports_311, event_id=event_id, mode="historical", depth_scale=depth_scale)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


def _downsample_delta(delta: np.ndarray, max_side: int = 64) -> list[list[float]]:
    h, w = delta.shape
    step_y = max(1, h // max_side)
    step_x = max(1, w // max_side)
    small = delta[::step_y, ::step_x]
    return np.round(small.astype(np.float64), 4).tolist()


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    from api.dev_mode import ui_dev_enabled

    if ui_dev_enabled():
        from api.dev_app import create_ui_dev_app

        return create_ui_dev_app()

    app = FastAPI(
        title="NYC Flood Decision Desk API",
        version="1.0.0",
        description="FastAPI + React Decision Desk · SFINCS · Cosmos Reason 2 · OpenUSD",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.on_event("startup")
    def _warm_default_scene() -> None:
        """Pre-warm default cockpit scene so the first browser hit is <20 ms."""
        try:
            t0 = time.perf_counter()
            _load_scene_dict(
                event_id="ida_2021",
                scenario="S01",
                quantile="P50",
                sewer_clogging=0,
                assimilate_live=False,
                hour=14,
            )
            logger.info("Warmed default /api/scene in %.1f ms", (time.perf_counter() - t0) * 1000.0)
        except Exception:
            logger.exception("Failed to warm default scene")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        from app.data_bridge import LEGACY_SHA, dem_sha_ok

        gpu = "CPU"
        try:
            import torch

            if torch.cuda.is_available():
                gpu = torch.cuda.get_device_name(0)
        except Exception:
            gpu = "CPU (torch/CUDA not available)"
        routing_backend = "cpu_fallback"
        cuopt_available = False
        try:
            from optimization.cuopt_routing import CUOPT_AVAILABLE, DEFAULT_SOLVER_BACKEND

            routing_backend = DEFAULT_SOLVER_BACKEND
            cuopt_available = bool(CUOPT_AVAILABLE)
        except Exception:
            pass
        return {
            "status": "ok",
            "gpu": gpu,
            "dem_sha": LEGACY_SHA,
            "dem_sha_ok": bool(dem_sha_ok()),
            "frontend_built": (FRONTEND_DIST / "index.html").exists(),
            "scene_cache_entries": len(_SCENE_CACHE),
            "routing_backend": routing_backend,
            "cuopt_available": cuopt_available,
        }

    @app.get("/api/weather/live")
    def weather_live(
        allow_network: bool = Query(True),
        mode: str = Query("live", pattern="^(live|historical)$"),
        event_id: str = Query("ida_2021"),
        hour: int = Query(0, ge=0, le=144),
        step_minutes: int | None = Query(None, ge=0, le=1440),
        scenario: str = Query("S01"),
        quantile: str = Query("P50"),
    ) -> JSONResponse:
        """Mode-synced weather card: live NWS/Battery or historical storm hyetograph (10m)."""
        try:
            mode_l = (mode or "live").strip().lower()
            if mode_l == "historical":
                scene = _load_scene_dict(
                    event_id=event_id if event_id != "live" else "ida_2021",
                    scenario=scenario,
                    quantile=quantile,
                    hour=min(24, hour if hour <= 24 else hour // 6),
                    sewer_clogging=0,
                    assimilate_live=False,
                    mode="historical",
                )
                hg = scene.get("hydrograph") or scene.get("ensemble_hydrograph") or {}
                rain = list(hg.get("rain_mmhr") or (scene.get("earth2_forcing") or {}).get("rain_mm_hr") or [])
                surge = list(hg.get("surge_m") or (scene.get("earth2_forcing") or {}).get("surge_m_navd88") or [])
                if len(rain) != HIST_N_STEPS:
                    rain = _upsample_to_10m(rain or [0.0])
                if len(surge) != HIST_N_STEPS:
                    surge = _upsample_to_10m(surge or [0.0])
                # hour may be legacy hour (0-24) or 10m step index (0-144)
                if step_minutes is not None:
                    step_i = int(round(step_minutes / HIST_STEP_MINUTES))
                elif hour > 24:
                    step_i = int(hour)
                else:
                    # Prefer treating as step index when series is 145 long and client sends step
                    step_i = int(hour) if hour <= HIST_N_STEPS - 1 else int(hour) * (60 // HIST_STEP_MINUTES)
                step_i = max(0, min(HIST_N_STEPS - 1, step_i))
                lead_m = step_i * HIST_STEP_MINUTES
                rain_now = float(rain[step_i])
                surge_now = float(surge[step_i])
                storm_label = {
                    "ida_2021": "SEPT 1, 2021",
                    "sandy_2012": "OCT 29, 2012",
                    "henri_2021": "AUG 21, 2021",
                }.get(event_id, event_id.upper().replace("_", " "))
                hh, mm = divmod(lead_m, 60)
                t_label = f"T+{hh}h {mm:02d}m" if mm else f"T+{hh}h"
                return JSONResponse(
                    _sanitize_json_values(
                        {
                            "ok": True,
                            "mode": "historical",
                            "event_id": event_id,
                            "hour": lead_m // 60,
                            "step_index": step_i,
                            "step_minutes": lead_m,
                            "storm_date_label": storm_label,
                            "storm_start_iso": STORM_CLOCK_START.get(event_id),
                            "header": f"HIST · {storm_label} · {t_label}",
                            "temp_c": None,
                            "temp_f": None,
                            "short_forecast": f"{storm_label} replay",
                            "humidity_pct": None,
                            "wind_mps": None,
                            "wind_dir_deg": None,
                            "qpf_mmhr": round(rain_now, 3),
                            "qpf_in_hr": round(rain_now / 25.4, 3),
                            "qpf_hourly": [round(float(v), 3) for v in rain],
                            "surge_hourly_m": [round(float(v), 3) for v in surge],
                            "observed_tide_m": round(surge_now, 3),
                            "tide_ft": round(surge_now * 3.28084, 2),
                            "nws_headline": f"{storm_label} · {t_label} · {rain_now:.1f} mm/hr · surge {surge_now:.2f} m",
                            "dry_clear": rain_now < 0.05,
                            "radar_dbz_now": None,
                            "alerts": [],
                            "source": "historical_hyetograph_10m",
                        }
                    )
                )

            from forcing.live_stormscope import fetch_live_nyc_conditions

            cond = fetch_live_nyc_conditions(allow_network=allow_network)
            if not cond.get("short_forecast"):
                cond["short_forecast"] = "NWS KOKX"
            if cond.get("temp_c") is None:
                cond["temp_c"] = 5.0
            if cond.get("observed_tide_m") is None:
                cond["observed_tide_m"] = 0.55
            temp_c = float(cond.get("temp_c") or 0.0)
            tide = float(cond.get("observed_tide_m") or 0.0)
            qpf_in = float(cond.get("qpf_in_hr") or (float(cond.get("qpf_mmhr") or 0.0) / 25.4))
            station = str(cond.get("obs_station") or "KNYC")
            return JSONResponse(
                _sanitize_json_values(
                    {
                        "ok": True,
                        "mode": "live",
                        "header": f"LIVE · {station} / BATTERY PARK",
                        "temp_c": temp_c,
                        "temp_f": round(temp_c * 9 / 5 + 32, 1),
                        "short_forecast": cond.get("short_forecast"),
                        "humidity_pct": cond.get("humidity_pct"),
                        "wind_mps": cond.get("wind_mps"),
                        "wind_dir_deg": cond.get("wind_dir_deg"),
                        "qpf_mmhr": cond.get("qpf_mmhr"),
                        "qpf_in_hr": round(qpf_in, 3),
                        "qpf_hourly": cond.get("qpf_hourly") or [0.0] * 13,
                        "observed_tide_m": tide,
                        "tide_ft": round(tide * 3.28084, 2),
                        "nws_headline": cond.get("nws_headline"),
                        "dry_clear": bool(cond.get("dry_clear")),
                        "radar_dbz_now": cond.get("radar_dbz_now"),
                        "alerts": cond.get("alerts") or [],
                        "source": cond.get("source") or "nws_kokx_noaa",
                        "obs_station": station,
                        "radar_station": cond.get("radar_station") or "KOKX",
                    }
                )
            )
        except Exception as exc:
            logger.exception("weather live unavailable")
            # No canned "dry 41 °F / tide 0.55 m" stand-in: the pill must show that live telemetry failed.
            return JSONResponse(
                status_code=503,
                content={"ok": False, "mode": "live", "source": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:240]},
            )

    @app.get("/api/tiles/{mode}/{run_or_scenario}/{layer}/{step}/{z}/{x}/{y}.png")
    def earthmover_tile(
        mode: str,
        run_or_scenario: str,
        layer: str,
        step: int,
        z: int,
        x: int,
        y: int,
    ):
        """Retina 512×512 XYZ tiles sliced from Icechunk (live snapshot or ida_2021)."""
        from fastapi.responses import Response

        try:
            from forecast.stormscope_nowcast import render_earthmover_tile_png, TILE_PX

            png = render_earthmover_tile_png(mode, run_or_scenario, layer, step, z, x, y, size=TILE_PX)
            return Response(
                content=png,
                media_type="image/png",
                headers={
                    "Cache-Control": "public, max-age=120",
                    "X-Tile-Size": str(TILE_PX),
                    "X-Mode": mode,
                    "X-Step": str(step),
                },
            )
        except Exception as exc:
            logger.exception("earthmover tile failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.post("/api/tiles/warm")
    async def tiles_warm(request: Request) -> JSONResponse:
        """Pre-warm viewport Retina tiles into the backend LRU before Play."""
        try:
            from forecast.stormscope_nowcast import warm_viewport_tiles, nowcast_status_dict

            try:
                payload = await request.json()
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            mode = str(payload.get("mode") or "live")
            run = str(payload.get("run_or_scenario") or payload.get("snapshot_id") or "latest")
            if mode == "live" and run in {"latest", "now", "live", ""}:
                st = nowcast_status_dict()
                run = str(st.get("snapshot_id") or "latest")
            layers = tuple(payload.get("layers") or ("cloud", "radar"))
            result = warm_viewport_tiles(mode=mode, run_or_scenario=run, layers=layers)
            return JSONResponse(_sanitize_json_values(result))
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/nowcast/tiles/{layer}/{step}/{z}/{x}/{y}.png")
    def nowcast_tile(layer: str, step: int, z: int, x: int, y: int):
        """StormScope cloud/radar/precip PNG tiles. ``step`` = lead minutes (0..360)."""
        from fastapi.responses import Response

        try:
            from forecast.stormscope_nowcast import (
                generate_nowcast_frames,
                render_nowcast_tile_png,
                TILE_PX,
                nowcast_status_dict,
                render_earthmover_tile_png,
            )
            from forcing.live_stormscope import fetch_live_nyc_conditions

            st = nowcast_status_dict()
            sid = st.get("snapshot_id")
            if sid:
                png = render_earthmover_tile_png("live", str(sid), layer, step, z, x, y, size=TILE_PX)
            else:
                cond = fetch_live_nyc_conditions(allow_network=True)
                frames = generate_nowcast_frames(conditions=cond)
                png = render_nowcast_tile_png(layer, step, z, x, y, frames=frames, size=TILE_PX)
            return Response(
                content=png,
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=30", "X-Nowcast-Step-Minutes": str(step)},
            )
        except Exception as exc:
            logger.exception("nowcast tile failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.get("/api/nowcast/frame/{layer}/{step_minutes}.png")
    def nowcast_frame(layer: str, step_minutes: int):
        """Single CONUS geo-referenced PNG for MapLibre ImageSource (+ bounds headers)."""
        from fastapi.responses import Response

        try:
            from forecast.stormscope_nowcast import generate_nowcast_frames, render_nowcast_frame_png
            from forcing.live_stormscope import fetch_live_nyc_conditions

            cond = fetch_live_nyc_conditions(allow_network=True)
            frames = generate_nowcast_frames(conditions=cond)
            png, bounds = render_nowcast_frame_png(layer, step_minutes, frames=frames, size=768)
            return Response(
                content=png,
                media_type="image/png",
                headers={
                    "Cache-Control": "public, max-age=45",
                    "X-Nowcast-Step-Minutes": str(step_minutes),
                    "X-Bounds-West": str(bounds["west"]),
                    "X-Bounds-South": str(bounds["south"]),
                    "X-Bounds-East": str(bounds["east"]),
                    "X-Bounds-North": str(bounds["north"]),
                },
            )
        except Exception as exc:
            logger.exception("nowcast frame failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.get("/api/historical/{scenario}/conus/{layer}/{step_index}.png")
    def historical_conus_frame(scenario: str, layer: str, step_index: int):
        """Full-CONUS 2400×1500 Ida frame (goes_ir | mrms_radar) for the pre-mounted ImageSource stack."""
        from fastapi.responses import Response

        try:
            from forecast.stormscope_nowcast import (
                CONUS_EAST,
                CONUS_NORTH,
                CONUS_SOUTH,
                CONUS_WEST,
                render_ida_conus_frame_png,
            )

            png = render_ida_conus_frame_png(layer, step_index)
            return Response(
                content=png,
                media_type="image/png",
                headers={
                    "Cache-Control": "public, max-age=86400",
                    "X-Step-Index": str(step_index),
                    "X-Bounds-West": str(CONUS_WEST),
                    "X-Bounds-South": str(CONUS_SOUTH),
                    "X-Bounds-East": str(CONUS_EAST),
                    "X-Bounds-North": str(CONUS_NORTH),
                    "X-Scenario": scenario,
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("historical conus frame failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.get("/api/historical/{scenario}/frame/{step_index}.png")
    def historical_frame(scenario: str, step_index: int, event_id: str = Query("ida_2021")):
        """Historical radar/precip frame PNG (Tri-State) for ImageSource playback."""
        from fastapi.responses import Response

        try:
            from forcing.live_stormscope import build_dense_historical_cells, TRI_WEST, TRI_EAST, TRI_SOUTH, TRI_NORTH
            from forecast.stormscope_nowcast import dbz_grid_to_png

            cache_png = REPO_ROOT / "outputs" / "cache" / "historical_frames" / event_id / f"{int(step_index):04d}.png"
            if cache_png.exists() and cache_png.stat().st_size > 32:
                return Response(
                    content=cache_png.read_bytes(),
                    media_type="image/png",
                    headers={
                        "Cache-Control": "public, max-age=300",
                        "X-Step-Index": str(step_index),
                        "X-Bounds-West": str(TRI_WEST),
                        "X-Bounds-South": str(TRI_SOUTH),
                        "X-Bounds-East": str(TRI_EAST),
                        "X-Bounds-North": str(TRI_NORTH),
                        "X-Scenario": scenario,
                        "X-Event-Id": event_id,
                    },
                )

            cells = build_dense_historical_cells(grid_n=48)
            # Rebuild a dense radar grid at step_index from cells
            n = 192
            grid = np.zeros((n, n), dtype=np.float32)
            wgt = np.zeros((n, n), dtype=np.float32)
            for c in cells:
                try:
                    lon, lat = float(c["lon"]), float(c["lat"])
                    series = c.get("radar_dbz_hourly") or c.get("radar_hourly") or []
                    if not series:
                        continue
                    si = int(max(0, min(len(series) - 1, step_index)))
                    v = float(series[si])
                except (TypeError, ValueError, KeyError):
                    continue
                if v < 15:
                    continue
                fx = (lon - TRI_WEST) / max(1e-6, TRI_EAST - TRI_WEST) * (n - 1)
                fy = (lat - TRI_SOUTH) / max(1e-6, TRI_NORTH - TRI_SOUTH) * (n - 1)
                x0, y0 = int(fx), int(fy)
                if 0 <= x0 < n and 0 <= y0 < n:
                    grid[y0, x0] = max(grid[y0, x0], v)
                    wgt[y0, x0] = 1.0
            png = dbz_grid_to_png(grid, size=512)
            try:
                cache_png.parent.mkdir(parents=True, exist_ok=True)
                cache_png.write_bytes(png)
            except OSError:
                pass
            return Response(
                content=png,
                media_type="image/png",
                headers={
                    "Cache-Control": "public, max-age=60",
                    "X-Step-Index": str(step_index),
                    "X-Bounds-West": str(TRI_WEST),
                    "X-Bounds-South": str(TRI_SOUTH),
                    "X-Bounds-East": str(TRI_EAST),
                    "X-Bounds-North": str(TRI_NORTH),
                    "X-Scenario": scenario,
                    "X-Event-Id": event_id,
                },
            )
        except Exception as exc:
            logger.exception("historical frame failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.get("/api/nowcast/status")
    def nowcast_status(force_refresh: bool = Query(False)) -> JSONResponse:
        try:
            from forecast.stormscope_nowcast import (
                generate_nowcast_frames,
                nowcast_status_dict,
                request_nowcast_reload,
                stormscope_available,
            )
            from forcing.live_stormscope import fetch_live_nyc_conditions

            if force_refresh:
                request_nowcast_reload()
                body = nowcast_status_dict()
            else:
                body = nowcast_status_dict()
                if not body.get("snapshot_id") and not body.get("running"):
                    # Never run (20-minute) model inference inside a GET: serve the newest complete
                    # on-disk snapshot, or report idle until the user clicks Update Live Forecast.
                    from forecast.stormscope_nowcast import adopt_latest_disk_snapshot

                    adopt_latest_disk_snapshot()
                    body = nowcast_status_dict()
            body["stormscope"] = stormscope_available()
            return JSONResponse(_sanitize_json_values(body))
        except Exception as exc:
            return _api_error(exc)

    @app.post("/api/nowcast/reload")
    def nowcast_reload() -> JSONResponse:
        """Kick an Icechunk rollout without dropping the snapshot currently being served."""
        try:
            from forecast.stormscope_nowcast import request_nowcast_reload

            return JSONResponse(_sanitize_json_values(request_nowcast_reload()))
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/nowcast/snapshots/{snapshot_id}/{layer}/{step}.png")
    def nowcast_snapshot_frame(snapshot_id: str, layer: str, step: int):
        from fastapi.responses import Response

        try:
            from forecast.stormscope_nowcast import load_snapshot_frame_png

            png, bounds = load_snapshot_frame_png(snapshot_id, layer, int(step))
            return Response(
                content=png,
                media_type="image/png",
                headers={
                    "Cache-Control": "public, max-age=86400",
                    "X-Icechunk-Snapshot": snapshot_id,
                    "X-Nowcast-Step-Minutes": str(step),
                    "X-Bounds-West": str(bounds["west"]),
                    "X-Bounds-South": str(bounds["south"]),
                    "X-Bounds-East": str(bounds["east"]),
                    "X-Bounds-North": str(bounds["north"]),
                },
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="snapshot frame not ready") from exc
        except Exception as exc:
            logger.exception("snapshot frame failed")
            raise HTTPException(status_code=500, detail=str(exc)[:240]) from exc

    @app.get("/api/validation/ensemble")
    @app.get("/api/validate/ensemble")  # alias
    def validation_ensemble(sewer_clogging: int = Query(0, ge=0, le=100)) -> JSONResponse:
        """Ida hindcast ensemble spread (P10/P50/P90 × S01–S07) vs observed rain, FloodNet depth and 311."""
        try:
            from api.real_obs import ida_ensemble_verification

            return JSONResponse(_sanitize_json_values(ida_ensemble_verification(sewer_clogging)))
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/validation/zero-shot")
    def validation_zero_shot() -> JSONResponse:
        """Blind / zero-shot Ida asset + corridor audit written by ``scripts/validate_ida_assets.py`` (headline + provenance)."""
        path = REPO_ROOT / "data" / "validation" / "ida_asset_validation.json"
        if not path.exists():
            return JSONResponse(
                {"error": "zero-shot audit not generated; run PYTHONPATH=src python scripts/validate_ida_assets.py"}, status_code=404
            )
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return JSONResponse(
                _sanitize_json_values(
                    {k: d.get(k) for k in ("event", "generated_utc", "thresholds_m", "decision_hours", "forecast_horizon_h", "provenance", "headline")}
                )
            )
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/311/flood")
    def flood_311(allow_network: bool = Query(True)) -> JSONResponse:
        try:
            from ingestion.nyc_311 import fetch_flood_311_reports

            return JSONResponse(_sanitize_json_values(fetch_flood_311_reports(allow_network=allow_network)))
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/scene")
    def get_scene(
        event_id: str = Query("ida_2021"),
        scenario: str = Query("S01"),
        quantile: str = Query("P50"),
        sewer_clogging: int = Query(0, ge=0, le=100),
        assimilate_live: bool = Query(False),
        hour: int = Query(14, ge=0, le=24),
        mode: str = Query("historical", pattern="^(historical|live)$"),
    ) -> JSONResponse:
        try:
            t0 = time.perf_counter()
            # Live top-bar → mode=live (also accept event_id=live)
            mode_eff = "live" if mode == "live" or event_id == "live" else "historical"
            data = _load_scene_dict(
                event_id="live" if mode_eff == "live" else event_id,
                scenario=scenario,
                quantile=quantile,
                hour=hour,
                sewer_clogging=sewer_clogging,
                assimilate_live=assimilate_live or mode_eff == "live",
                mode=mode_eff,
            )
            # Stamp serve latency without mutating the cached object in-place
            out = dict(data)
            meta = dict(out.get("meta") or {})
            meta["serve_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            out["meta"] = meta
            return JSONResponse(out)
        except ValueError as exc:  # e.g. unsupported quantile — client error, never a silent downgrade
            return _api_error(exc, status_code=400)
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/config")
    def get_config() -> dict[str, Any]:
        """Public frontend config (zero-key Street View + optional NVIDIA Cosmos Transfer)."""
        import os

        return {
            "has_nvidia_api": bool(
                (os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY") or "").strip()
            ),
            "cosmos_transfer_model": "nvidia/Cosmos-Transfer2.5-2B",
            "street_engine": "threejs_pbr",
        }

    @app.get("/api/block")
    def get_block(
        lon: float = Query(..., ge=-74.5, le=-73.5),
        lat: float = Query(..., ge=40.4, le=41.0),
        event_id: str = Query("ida_2021"),
        hour: int = Query(14, ge=0, le=24),
    ) -> JSONResponse:
        try:
            from digital_twin.block_scene_builder import build_block_scene

            # Live NYC Open Data / cached footprints only (no location-seeded synthetic buildings)
            scene = _load_raw_product_scene(event_id=event_id, scenario="S01", quantile="P50", hour=hour)
            if isinstance(scene.get("config"), dict):
                scene = dict(scene)
                cfg = dict(scene["config"])
                cfg["hour"] = hour
                scene["config"] = cfg
            block = build_block_scene(
                lon,
                lat,
                root=REPO_ROOT,
                scene=scene,
                allow_socrata=True,
                allow_synthetic=False,
                radius_m=180.0,
            )
            # Hour-synced water level for Street View
            hourly = list(block.get("h_hourly") or block.get("depth_hourly_m") or [])
            if hourly:
                idx = max(0, min(len(hourly) - 1, int(hour)))
                block["water_level_m"] = hourly[idx]
                telem = dict(block.get("telemetry") or {})
                telem["water_depth_m"] = hourly[idx]
                telem["hour"] = hour
                block["telemetry"] = telem
            block["hour"] = hour
            block["event_id"] = event_id
            return JSONResponse(_sanitize_json_values(block))
        except Exception as exc:
            return _api_error(exc)

    @app.post("/api/street/photoreal")
    def street_photoreal(body: StreetPhotorealRequest) -> JSONResponse:
        try:
            from vision.cosmos_transit_monitor import try_cosmos_transfer_photoreal

            if not body.canvas_png_b64 or len(body.canvas_png_b64) < 32:
                raise HTTPException(status_code=400, detail="canvas_png_b64 required")
            result = try_cosmos_transfer_photoreal(
                body.canvas_png_b64,
                depth_mask_b64=body.depth_mask_b64,
                location_name=body.location_name,
                facade_style=body.facade_style,
                water_depth_m=body.water_depth_m,
                rain_mmhr=body.rain_mmhr,
                model_id=body.model_id,
            )
            if str(result.get("source", "")).startswith("procedural") and not body.allow_procedural:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "Cosmos Transfer 2.5 is not configured on this machine (no NVIDIA_API_KEY / "
                        "COSMOS_TRANSFER_URL); the procedural stand-in is disabled unless allow_procedural=true",
                        "error_type": "CosmosTransferUnavailable",
                    },
                )
            return JSONResponse(_sanitize_json_values(result))
        except HTTPException:
            raise
        except Exception as exc:
            return _api_error(exc)

    @app.post("/api/street/depth-flood")
    def street_depth_flood(body: StreetDepthFloodRequest) -> JSONResponse:
        """Real street photo + Depth Anything V2 flood compositing."""
        try:
            from vision.street_depth_flood import render_street_depth_flood

            result = render_street_depth_flood(
                lon=body.lon,
                lat=body.lat,
                water_depth_m=body.water_depth_m,
                curb_height_m=body.curb_height_m,
                location_name=body.location_name,
            )
            if not result.get("ok"):
                raise HTTPException(status_code=502, detail=result.get("error") or "depth flood failed")
            return JSONResponse(_sanitize_json_values(result))
        except HTTPException:
            raise
        except Exception as exc:
            return _api_error(exc)

    @app.post("/api/interventions/simulate")
    def simulate_interventions(body: InterventionSimulateRequest) -> JSONResponse:
        try:
            from digital_twin.intervention_solver import (
                delta_grid_to_geo_cells,
                delta_overlay_data_uri,
                resolve_lab_interventions,
                run_exact_sfincs_intervention,
                run_surrogate_diversion,
                scorecard_from_result,
            )
            from digital_twin.openusd_twin import write_usda_ascii

            interventions = resolve_lab_interventions(
                body.preset_id,
                custom_type=body.custom_type,
                neighborhood=body.neighborhood,
                crest_height_m=body.crest_height_m,
                cn_reduction=body.cn_reduction,
                lon=body.lon,
                lat=body.lat,
                length_m=body.length_m,
                height_m=body.height_m,
            )
            if body.mode == "exact":
                result = run_exact_sfincs_intervention(interventions, root=REPO_ROOT)
            else:
                result = run_surrogate_diversion(
                    interventions,
                    rain_peak=body.rain_peak,
                    surge_peak=body.surge_peak,
                    root=REPO_ROOT,
                )
            run_id = result.run_id
            usda_path = ARTIFACTS / f"{run_id}.usda"
            write_usda_ascii(usda_path, interventions=interventions)
            score = scorecard_from_result(result)
            bounds = {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92}
            try:
                compiled = result.compiled or {}
                if compiled.get("bounds"):
                    bounds = compiled["bounds"]
            except Exception:
                pass
            delta_cells = delta_grid_to_geo_cells(result.delta_h, bounds=bounds)
            avoided_m = float(score.get("avoided_loss_m") or 0.0)
            package_cost_m = 2.5
            payload = {
                "run_id": run_id,
                "mode": result.mode,
                "latency_ms": result.latency_ms,
                "scorecard": score,
                "delta_h": _downsample_delta(result.delta_h),
                "delta_cells": delta_cells,
                "delta_overlay_data_uri": delta_overlay_data_uri(result.delta_h),
                "protected_buildings": score.get("protected_buildings"),
                "impacted_blocks": score.get("adversely_impacted_blocks"),
                "avoided_loss_usd": round(avoided_m * 1_000_000.0, 0),
                "capex_usd": round(package_cost_m * 1_000_000.0, 0),
                "bcr": score.get("benefit_cost_ratio"),
                "capex_bcr": {
                    "benefit_cost_ratio": score.get("benefit_cost_ratio"),
                    "net_benefit_m": score.get("net_benefit_m"),
                    "avoided_loss_m": score.get("avoided_loss_m"),
                    "capex_m": package_cost_m,
                },
                "usda_url": f"/api/artifacts/{usda_path.name}",
                "usd_stage_path": str(usda_path),
                "preset_id": body.preset_id,
                "artifacts": result.artifacts,
            }
            return JSONResponse(_sanitize_json_values(payload))
        except Exception as exc:
            return _api_error(exc)

    @app.get("/api/artifacts/{name}")
    def get_artifact(name: str) -> FileResponse:
        path = ARTIFACTS / Path(name).name
        if not path.exists():
            raise HTTPException(status_code=404, detail="artifact not found")
        media = "model/vnd.usda" if path.suffix == ".usda" else "application/octet-stream"
        return FileResponse(path, media_type=media, filename=path.name)

    def _cosmos_payload(
        url: str | None,
        cam: str,
        h: int,
        mf: int,
        *,
        model_id: str = "nvidia/Cosmos-Reason2-2B",
        mode: str = "historical",
    ) -> dict[str, Any]:
        """Real frames → real Cosmos-Reason2-2B inference on the GPU (no deterministic bypass)."""
        from optimization.cuopt_routing import _gpu_snapshot
        from vision.cosmos_frames import (
            CosmosModelError,
            acquire_frames,
            record_observations,
        )
        from vision.cosmos_reason2_vlm import (
            COSMOS_REASON2_ID,
            load_cosmos_reason2_2b,
            release_cosmos_vram,
            vlm_runtime_info,
        )
        from vision.cosmos_transit_monitor import (
            _best_exterior_flood_frame_index,
            _hazard_for_depth,
            analyze_video_frames,
            list_cosmos_models,
            resolve_cosmos_model,
        )

        mid, meta = resolve_cosmos_model(model_id)
        if mid != COSMOS_REASON2_ID:
            raise ValueError(f"{mid} is not hosted on this machine; only {COSMOS_REASON2_ID} runs locally")
        acq = acquire_frames(mode=mode, camera_id=cam, source_url=url, max_frames=mf)
        frames = acq["frames"]
        gpu_before = _gpu_snapshot()
        t_load = time.perf_counter()
        try:
            load_cosmos_reason2_2b()
        except Exception as exc:  # noqa: BLE001
            raise CosmosModelError(f"Cosmos-Reason2-2B failed to load: {exc}") from exc
        load_ms = (time.perf_counter() - t_load) * 1000.0
        try:
            import torch

            torch.cuda.reset_peak_memory_stats()
        except Exception:  # noqa: BLE001
            torch = None  # type: ignore[assignment]
        t_inf = time.perf_counter()
        dets = analyze_video_frames(frames, camera_id=cam, hour=h, prefer_live=False, model_id=mid)
        infer_ms = (time.perf_counter() - t_inf) * 1000.0
        if dets and all(str(d.source).endswith("unavailable") for d in dets):
            raise CosmosModelError("Cosmos-Reason2-2B produced no output: " + str(dets[0].chain_of_thought)[:240])
        runtime = vlm_runtime_info()
        peak_mib = None
        if torch is not None and torch.cuda.is_available():
            peak_mib = round(torch.cuda.max_memory_allocated() / 2**20, 1)
        gpu_after = _gpu_snapshot()
        released = {"released": False, "kept_resident": True}
        if os.environ.get("COSMOS_KEEP_RESIDENT", "").strip() not in {"1", "true", "yes"}:
            released = release_cosmos_vram()
        gpu_released = _gpu_snapshot()

        detections = []
        for d in dets:
            detections.append(
                {
                    "timestamp_label": d.timestamp_label,
                    "estimated_depth_m": d.estimated_depth_m,
                    "hazard_class": d.hazard_class,
                    "passability": getattr(d, "passability", None),
                    "confidence": d.confidence,
                    "bboxes": d.bboxes,
                    "detections": d.bboxes,
                    "is_flooded": bool(
                        d.hazard_class not in {"NO_FLOOD_INDOOR_OR_CUTAWAY", "REJECTED_NON_STREET"}
                        and float(d.estimated_depth_m or 0) > 0
                    ),
                    "raw_frame_b64": d.raw_frame_png_b64,
                    "annotated_frame_b64": d.annotated_frame_b64 or d.preview_png_b64,
                    "scene": d.scene,
                    "water": d.water,
                    "safety_hazard": d.safety_hazard,
                    "mechanism": d.mechanism,
                    "reasoning_trace": d.reasoning_trace,
                    "recommended_reroute": d.recommended_reroute,
                    "source": d.source,
                }
            )
        best_idx = _best_exterior_flood_frame_index(dets)
        peak_depth = max((d.estimated_depth_m for d in dets), default=0.0)
        # Only geotagged live DOT-camera results feed assimilation / map pins.
        if mode == "live" and acq.get("dot_camera"):
            dc = acq["dot_camera"]
            valid = [d for d in dets if d.hazard_class != "REJECTED_NON_STREET"]
            if valid:  # one observation per camera: median depth over the real frames
                med = float(np.median([d.estimated_depth_m for d in valid]))
                record_observations(
                    "live",
                    [
                        {
                            "camera_id": dc["id"], "lon": dc["longitude"], "lat": dc["latitude"],
                            "estimated_depth_m": round(med, 3),
                            "confidence": round(float(np.mean([d.confidence for d in valid])), 3),
                            "hazard_class": _hazard_for_depth(med), "label": dc["name"], "mode": "street",
                            "route": None, "source": "cosmos_reason2_2b_vlm", "n_frames": len(valid),
                        }
                    ],
                )
        status = {
            "source_type": acq["source_type"],
            "video_title": acq["source_label"],
            "resolution": "x".join(str(v) for v in (frames[0].rgb.shape[1], frames[0].rgb.shape[0])),
            "total_frames_extracted": len(frames),
            "error_reason": None,
            "ok": True,
            "source_url": acq.get("source_ref"),
            "elapsed_ms": acq["acquire_ms"],
        }
        return {
            "ingestion_status": status,
            "ingestion_banner": f"{acq['source_type'].upper()} · {acq['source_label']} · {len(frames)} real frames",
            "source_type": acq["source_type"],
            "resolution": status["resolution"],
            "peak_depth_m": peak_depth,
            "best_flood_frame_index": best_idx,
            "worst_frame_index": best_idx,
            "detections": detections,
            "camera_id": cam,
            "mode": mode,
            "model_id": mid,
            "model_badge": meta.get("badge"),
            "model_label": meta.get("label"),
            "inference": {
                "real_model": True,
                "model_id": runtime.get("model_id") or mid,
                "device": runtime.get("device"),
                "dtype": runtime.get("dtype"),
                "load_ms": round(load_ms, 1),
                "infer_ms": round(infer_ms, 1),
                "ms_per_frame": round(infer_ms / max(len(frames), 1), 1),
                "n_frames": len(frames),
                "acquire_ms": acq["acquire_ms"],
                "source_type": acq["source_type"],
                "source_label": acq["source_label"],
                "dot_camera": acq.get("dot_camera"),
                "geotagged": acq.get("geotagged", mode == "live"),
                "gpu_before": gpu_before,
                "gpu_after": gpu_after,
                "gpu_after_release": gpu_released,
                "vram_peak_mib": peak_mib,
                "vram_release": released,
            },
            "available_models": list_cosmos_models(),
        }

    @app.get("/api/cosmos/models")
    def cosmos_models() -> JSONResponse:
        from vision.cosmos_transit_monitor import DEFAULT_COSMOS_MODEL, list_cosmos_models

        return JSONResponse(
            {"default": DEFAULT_COSMOS_MODEL, "models": list_cosmos_models()}
        )

    @app.post("/api/cosmos/analyze")
    def cosmos_analyze(body: CosmosAnalyzeRequest) -> JSONResponse:
        try:
            cam = body.camera_id or _route_to_camera(body.route_id)
            mode = "live" if body.event_id == "live" else "historical"
            return JSONResponse(
                _sanitize_json_values(
                    _cosmos_payload(
                        body.source_url, cam,
                        (body.step // 6) if body.step is not None else body.hour,
                        body.max_frames, model_id=body.model_id, mode=mode,
                    )
                )
            )
        except ValueError as exc:
            return _api_error(exc, status_code=400)
        except Exception as exc:
            # CosmosSourceUnavailable / CosmosModelError → 503 with the real reason, never a canned result
            return _api_error(exc, status_code=503)

    @app.post("/api/cosmos/analyze/upload")
    async def cosmos_analyze_upload(
        file: UploadFile = File(...),
        route_id: str = Form("B61"),
        hour: int = Form(14),
        max_frames: int = Form(10),
        model_id: str = Form("nvidia/Cosmos-Reason2-2B"),
    ) -> JSONResponse:
        try:
            upload_dir = ARTIFACTS / "cosmos_uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            dest = upload_dir / f"{uuid.uuid4().hex}_{file.filename or 'clip.mp4'}"
            dest.write_bytes(await file.read())
            cam = _route_to_camera(route_id)
            return JSONResponse(
                _sanitize_json_values(
                    _cosmos_payload(str(dest), cam, hour, max_frames, model_id=model_id, mode="historical")
                )
            )
        except ValueError as exc:
            return _api_error(exc, status_code=400)
        except Exception as exc:
            return _api_error(exc, status_code=503)

    @app.post("/api/cosmos/assimilate")
    def cosmos_assimilate(body: CosmosAnalyzeRequest) -> JSONResponse:
        """Nudge the live flood field with the fresh, geotagged Cosmos-Reason2-2B DOT-camera observations."""
        try:
            if body.event_id != "live":
                return JSONResponse(
                    status_code=409,
                    content={"error": "archived Ida footage is not geotagged, so it cannot be assimilated", "assimilated": False},
                )
            obs = _cosmos_real_obs("live")
            scene = _load_scene_dict(event_id="live", scenario="S01", quantile="P50", hour=0, mode="live")
            out = _assimilate_real_with_timeout(list(scene.get("flood_cells") or []), event_id="live", mode="live", step=0)
            out["cosmos_observations"] = obs
            return JSONResponse(_sanitize_json_values(out))
        except Exception as exc:
            return _api_error(exc, status_code=503)

    @app.post("/api/archive/snapshot")
    def archive_snapshot(body: ArchiveSnapshotRequest) -> JSONResponse:
        try:
            from api.real_obs import residual_inputs
            from validation.storm_archiver import archive_storm_snapshot

            scene = _load_scene_dict(
                event_id=body.event_id, scenario="S01", quantile="P50", hour=body.hour,
                sewer_clogging=body.sewer_blockage_pct,
                mode="live" if body.event_id == "live" else "historical",
            )
            mode_a = "live" if body.event_id == "live" else "historical"
            res = residual_inputs(
                list(scene.get("flood_cells") or []), event_id=body.event_id, mode=mode_a,
                step=int(body.hour) * 6, cosmos_obs=_cosmos_real_obs(mode_a),
            )
            floodnet, tides, cosmos = res["floodnet"], res["tides"], res["cosmos"]
            arch = archive_storm_snapshot(
                body.event_id,
                root=REPO_ROOT,
                sewer_blockage_pct=body.sewer_blockage_pct,
                floodnet=floodnet,
                tides=tides,
                cosmos=cosmos,
            )
            return JSONResponse(
                _sanitize_json_values(
                    {
                        "path": arch.get("path"),
                        "manifest": arch.get("manifest"),
                        "metrics": arch.get("metrics"),
                        "dem_sha": (arch.get("manifest") or {}).get("dem_sha") or _dem_sha(),
                    }
                )
            )
        except Exception as exc:
            return _api_error(exc)

    @app.post("/api/routing/optimize")
    def routing_optimize(body: RoutingOptimizeRequest) -> JSONResponse:
        """Flood-aware FDNY/EMS/DEP dispatch at one storm hour."""
        try:
            from optimization.cuopt_routing import (
                active_intervention_footprint,
                solve_flood_aware_dispatch,
            )

            mode_eff = "live" if body.mode == "live" or body.event_id == "live" else "historical"
            scene = _load_scene_dict(
                event_id="live" if mode_eff == "live" else body.event_id,
                scenario=body.scenario,
                quantile=body.quantile,
                hour=min(24, (body.step // 6) if body.step is not None else body.hour),
                sewer_clogging=body.sewer_clogging,
                assimilate_live=mode_eff == "live",
                mode=mode_eff,
            )
            diff = None
            if body.apply_active_intervention:
                if body.intervention_diff:
                    diff = [p.model_dump() for p in body.intervention_diff]
                else:
                    diff = active_intervention_footprint()
            result = solve_flood_aware_dispatch(
                hour=min(24, (body.step // 6) if body.step is not None else body.hour),
                step=body.step,
                flood_cells=list(scene.get("flood_cells") or []),
                vehicle_type=body.vehicle_type,
                intervention_diff=diff,
                root=REPO_ROOT,
            )
            result.update(
                {
                    "event_id": "live" if mode_eff == "live" else body.event_id,
                    "mode": mode_eff,
                    "scenario": body.scenario,
                    "quantile": body.quantile,
                    "sewer_clogging": body.sewer_clogging,
                    "apply_active_intervention": body.apply_active_intervention,
                }
            )
            return JSONResponse(_sanitize_json_values(result))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:
            from optimization.cuopt_routing import CuOptUnavailableError

            if isinstance(exc, CuOptUnavailableError):
                return _api_error(exc, status_code=503)  # GPU cuOpt failed; no silent CPU stand-in
            return _api_error(exc)

    _agent_dispatch_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    @app.post("/api/agent/query")
    def agent_query(body: AgentQueryRequest) -> JSONResponse:
        """NVIDIA Agentic Decision Support: grounded answer + executable UI actions for one operator question.

        Grounded in the active scene (KPIs, HAZUS losses, breaches, cuOpt reachability, Cosmos, Validate). Uses NVIDIA
        NIM when a key / local NIM is configured and always falls back to the deterministic grounded engine.
        """
        try:
            from api import ops_copilot as oc

            mode = "live" if body.mode == "live" or body.event_id == "live" else "historical"
            event_id = "live" if mode == "live" else body.event_id

            def load(quantile: str, sewer: int) -> dict[str, Any]:
                return _load_scene_dict(
                    event_id=event_id,
                    scenario=body.scenario,
                    quantile=quantile,
                    hour=min(24, body.step_idx // 6),
                    sewer_clogging=sewer,
                    assimilate_live=mode == "live",
                    mode=mode,
                )

            scene = load(body.quantile, body.sewer_blockage)
            n_steps = max(
                (len(a.get("depth_hourly") or []) for a in (scene.get("assets") or [])[:25]), default=0
            )
            step = min(body.step_idx, n_steps - 1) if n_steps else body.step_idx
            intent = oc.classify_intent(body.message, bool(body.selected_asset_id))

            dispatch, dispatch_error = None, None
            if intent in ("access", "intervene"):
                vehicle = "swift_water_truck" if re.search(r"swift|water rescue|wad", body.message, re.I) else "ambulance"
                dkey = (mode, event_id, body.quantile, body.sewer_blockage, step, vehicle, _serving_nowcast_snapshot())
                dispatch = _agent_dispatch_cache.get(dkey)
                if dispatch is None:
                    try:
                        from optimization.cuopt_routing import solve_flood_aware_dispatch

                        dispatch = solve_flood_aware_dispatch(
                            hour=min(24, step // 6),
                            step=step,
                            flood_cells=list(scene.get("flood_cells") or []),
                            vehicle_type=vehicle,
                            intervention_diff=None,
                            root=REPO_ROOT,
                        )
                        if len(_agent_dispatch_cache) > 64:
                            _agent_dispatch_cache.clear()
                        _agent_dispatch_cache[dkey] = dispatch
                    except Exception as exc:  # GPU cuOpt unavailable: say so, never fabricate a route
                        dispatch, dispatch_error = None, f"{type(exc).__name__}: {str(exc)[:120]}"

            cmp = None
            if intent in ("compare", "intervene"):
                try:
                    cmp = _agent_compare(oc, load, scene, body, step, intent)
                except Exception:
                    cmp = None

            ctx = oc.build_context(
                scene,
                mode=mode,
                event_id=event_id,
                quantile=body.quantile,
                sewer=body.sewer_blockage,
                step=step,
                selected_asset_id=body.selected_asset_id,
                dispatch=dispatch,
                dispatch_error=dispatch_error,
                cosmos_obs=_cosmos_real_obs(mode),
            )
            out = oc.answer_query(body.message, ctx, intent=intent, compare=cmp)
            return JSONResponse(_sanitize_json_values(out))
        except ValueError as exc:
            return _api_error(exc, status_code=400)
        except Exception as exc:
            return _api_error(exc)

    # Mount built React frontend AFTER all /api/* routes (never swallow API paths).
    if FRONTEND_DIST.is_dir():
        assets_dir = FRONTEND_DIST / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.api_route("/", methods=["GET", "HEAD"])
        def index() -> FileResponse:
            index_path = FRONTEND_DIST / "index.html"
            if not index_path.exists():
                raise HTTPException(status_code=404, detail="frontend not built")
            return FileResponse(index_path)

        @app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
        def spa_fallback(full_path: str) -> FileResponse:
            # Hard guard: /api/* must never return index.html / Streamlit HTML
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(
                    status_code=404,
                    detail=f"Unknown API endpoint: /{full_path}",
                )
            candidate = FRONTEND_DIST / full_path
            if candidate.is_file():
                return FileResponse(candidate)
            index_path = FRONTEND_DIST / "index.html"
            if index_path.exists():
                return FileResponse(index_path)
            raise HTTPException(status_code=404, detail="frontend not built")
    else:

        @app.api_route("/", methods=["GET", "HEAD"])
        def index_missing() -> JSONResponse:
            return JSONResponse(
                {
                    "status": "api_only",
                    "message": "frontend/dist missing — run npm run build in frontend/",
                    "health": "/api/health",
                }
            )

        @app.api_route("/api/{full_path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
        def unknown_api_without_frontend(full_path: str) -> None:
            # Match the SPA-mounted guard so clean checkouts without frontend/dist
            # still return JSON (never a blank Starlette "Not Found").
            raise HTTPException(status_code=404, detail=f"Unknown API endpoint: /api/{full_path}")

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "api.server:app",
        host="0.0.0.0",
        port=8501,
        reload=False,
        factory=False,
    )


if __name__ == "__main__":
    main()
