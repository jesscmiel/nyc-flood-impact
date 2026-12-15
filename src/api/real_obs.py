"""Real-observation assimilation + validation for the Decision Desk.

No synthetic sensors, no hard-coded skill numbers: every figure is computed from
NOAA CO-OPS, FloodNet event series and NYC 311 reports against the model's own flood cells.
"""

from __future__ import annotations

import ast
import csv
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
IDA_T0 = datetime(2021, 9, 1, 12, 0, tzinfo=timezone.utc)
NYC_BOUNDS = {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92}
GRID = (48, 64)


def when_utc(event_id: str, mode: str, step: int) -> datetime:
    if mode == "live" or event_id == "live":
        return datetime.now(timezone.utc)
    return IDA_T0 + timedelta(minutes=10 * int(step))


def _depth_at(cell: dict[str, Any], step: int) -> float:
    h = cell.get("h_hourly") or []
    if not h:
        return 0.0
    return float(h[min(max(step, 0), len(h) - 1)])


def rasterize_prior(cells: list[dict[str, Any]], step: int, shape: tuple[int, int] = GRID) -> np.ndarray:
    """Model flood-depth field (m) on the assimilation grid: max over cells per bin."""
    H, W = shape
    b = NYC_BOUNDS
    out = np.zeros(shape, dtype=np.float32)
    for c in cells:
        try:
            lon, lat = float(c["lon"]), float(c["lat"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (b["west"] <= lon <= b["east"] and b["south"] <= lat <= b["north"]):
            continue
        col = int(round((lon - b["west"]) / (b["east"] - b["west"]) * (W - 1)))
        row = int(round((b["north"] - lat) / (b["north"] - b["south"]) * (H - 1)))
        out[row, col] = max(out[row, col], _depth_at(c, step))
    return out


def assimilate_real(
    cells: list[dict[str, Any]],
    *,
    event_id: str,
    mode: str,
    step: int,
    cosmos_obs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Cressman/EnKF-style nudging of the model prior with REAL observations only."""
    from telemetry.live_ingestion import (
        assimilate_live_observations,
        fetch_floodnet_real,
        fetch_noaa_tide,
        fetch_noaa_tide_at,
    )

    t0 = time.perf_counter()
    live = mode == "live" or event_id == "live"
    when = when_utc(event_id, mode, step)
    notes: list[str] = []
    tides = []
    for key in ("battery", "kings_point"):
        try:
            tides.append(
                fetch_noaa_tide(key, hour=when.hour, allow_synthetic=False)
                if live
                else fetch_noaa_tide_at(when, key)
            )
        except LookupError as exc:
            notes.append(str(exc))
    try:
        floodnet = fetch_floodnet_real(when, live=live)
    except Exception as exc:  # noqa: BLE001
        floodnet = []
        notes.append(f"FloodNet unavailable: {type(exc).__name__}: {exc}")
    cosmos = list(cosmos_obs or [])
    prior = rasterize_prior(cells, step)
    sources = {
        "noaa_coops": len(tides),
        "floodnet": len([f for f in floodnet if f.observed_depth_m >= 0.025]),
        "floodnet_reporting": len(floodnet),
        "cosmos_vlm": len(cosmos),
    }
    result = assimilate_live_observations(prior, floodnet=floodnet, tides=tides, cosmos=cosmos)
    out: dict[str, Any] = {
        "assimilated": result.n_obs > 0,
        "applied_to_cells": False,
        "when_utc": when.isoformat(),
        "n_obs": result.n_obs,
        "sources": sources,
        "tides": [t.to_dict() for t in tides],
        "floodnet": [f.to_dict() for f in floodnet],
        "prior_max_m": round(float(prior.max()), 3),
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "notes": notes,
    }
    if result.n_obs:
        out["assimilation"] = result.to_dict()
        out["rmse_badge"] = f"RMSE {result.rmse_prior:.3f} → {result.rmse_assimilated:.3f} m ({result.n_obs} real obs)"
    else:
        out["reason"] = "no real observations at this time" + (f" ({'; '.join(notes)})" if notes else "")
    return out


# ── validation ────────────────────────────────────────────────────────────────


def _ida_floodnet_peaks() -> list[dict[str, Any]]:
    path = REPO_ROOT / "data" / "raw" / "floodnet" / "floodnet_flooding_events.csv"
    meta = REPO_ROOT / "data" / "raw" / "floodnet" / "floodnet_sensor_metadata.csv"
    if not (path.exists() and meta.exists()):
        return []
    xy: dict[str, tuple[float, float]] = {}
    with meta.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                xy[r["Sensor ID"]] = (float(r["Longitude"]), float(r["Latitude"]))
            except (KeyError, ValueError):
                pass
    out = []
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                st = datetime.strptime(r["Flood Start Datetime (GMT)"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=timezone.utc)
                peak_in = float(r["Maximum Flood Depth (inches)"])
            except (KeyError, ValueError):
                continue
            if not (IDA_T0 - timedelta(hours=2) <= st <= IDA_T0 + timedelta(hours=26)):
                continue
            sid = r["Sensor ID"]
            if sid in xy:
                out.append({"sensor_id": sid, "lon": xy[sid][0], "lat": xy[sid][1], "obs_peak_m": peak_in * 0.0254})
    return out


def _ida_peak_raster() -> tuple[np.ndarray, np.ndarray, dict[str, float]]:
    """Real SFINCS Ida peak-depth raster (m) + finite-land mask + bounds (never the synthetic stand-in)."""
    from app.data_bridge import ROOT, SCENE_BOUNDS, SCENE_SHAPE, load_peak_depth_field

    pk, _cog, synthetic = load_peak_depth_field(ROOT, allow_synthetic=False, shape=SCENE_SHAPE)
    if synthetic:
        raise RuntimeError("SFINCS peak-depth raster unavailable (synthetic stand-in refused)")
    arr = np.asarray(pk, dtype=np.float64)
    return np.nan_to_num(arr, nan=0.0), np.isfinite(arr), dict(SCENE_BOUNDS)


def _sample_raster(arr: np.ndarray, b: dict[str, float], lon: np.ndarray, lat: np.ndarray, r: int = 1) -> np.ndarray:
    """Point sample with a (2r+1)² max filter to absorb sensor/raster misregistration."""
    rows, cols = arr.shape
    iy = np.clip(np.rint((b["north"] - lat) / (b["north"] - b["south"]) * (rows - 1)).astype(int), 0, rows - 1)
    ix = np.clip(np.rint((lon - b["west"]) / (b["east"] - b["west"]) * (cols - 1)).astype(int), 0, cols - 1)
    out = np.zeros(lon.shape, dtype=np.float64)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            out = np.maximum(out, arr[np.clip(iy + dy, 0, rows - 1), np.clip(ix + dx, 0, cols - 1)])
    return out


def _contingency(out: dict[str, Any], peak: np.ndarray, obs: np.ndarray) -> None:
    for thr in (0.05, 0.15, 0.50):
        pred = peak >= thr
        hit = int(np.sum(pred & obs))
        miss = int(np.sum(~pred & obs))
        fa = int(np.sum(pred & ~obs))
        tag = str(thr).replace(".", "_")
        out[f"csi_{tag}"] = round(hit / max(hit + miss + fa, 1), 4)
        out[f"pod_{tag}"] = round(hit / max(hit + miss, 1), 4)
        out[f"far_{tag}"] = round(fa / max(hit + fa, 1), 4)


def validate_real(
    cells: list[dict[str, Any]],
    reports_311: dict[str, Any] | None,
    *,
    event_id: str,
    mode: str,
    depth_scale: float = 1.0,
) -> dict[str, Any]:
    """Skill vs real FloodNet peaks and NYC 311 flood reports — computed, never canned.

    Historical Ida: the SFINCS peak-depth raster (× ``depth_scale``) is verified on a 500 m NYC grid.
    Live: the StormScope flood cells (coarse) are verified against 311 reports.
    """
    from scipy.spatial import cKDTree

    live = mode == "live" or event_id == "live"
    kx = math.cos(math.radians(40.7))
    km = lambda d: d * 111.0  # noqa: E731
    out: dict[str, Any] = {"status": "ok", "source": "computed: FloodNet events + NYC 311 vs model", "event_id": event_id}

    feats = (reports_311 or {}).get("features") or []
    rep = np.asarray(
        [f["geometry"]["coordinates"][:2] for f in feats if (f.get("geometry") or {}).get("coordinates")], dtype=np.float64
    ).reshape(-1, 2)
    out["n_311"] = int(len(rep))

    if not live:
        try:
            arr, land, b = _ida_peak_raster()
        except Exception as exc:  # noqa: BLE001
            return {"status": "no_model_field", "source": "computed", "error": f"{type(exc).__name__}: {exc}"}
        out["model_field"] = "SFINCS Ida peak-depth raster"
        pairs = []
        for p in _ida_floodnet_peaks():
            m = float(_sample_raster(arr, b, np.array([p["lon"]]), np.array([p["lat"]]))[0]) * depth_scale
            pairs.append((p["obs_peak_m"], m, p["sensor_id"]))
        out["n_floodnet"] = len(pairs)
        if pairs:
            o = np.asarray([x[0] for x in pairs])
            m = np.asarray([x[1] for x in pairs])
            out.update(rmse_m=round(float(np.sqrt(np.mean((o - m) ** 2))), 4), bias_m=round(float(np.mean(m - o)), 4),
                       mae_m=round(float(np.mean(np.abs(m - o))), 4))
            if len(o) >= 3 and np.std(o) > 0 and np.std(m) > 0:
                out["r2"] = round(float(np.corrcoef(o, m)[0, 1] ** 2), 4)
            out["floodnet_pairs"] = [{"sensor_id": s_, "obs_m": round(a_, 3), "model_m": round(b_, 3)} for a_, b_, s_ in pairs]
        else:
            out["floodnet_note"] = "no FloodNet peak observations for this event"
        if len(rep):
            lon_g, lat_g = np.meshgrid(np.arange(-74.26, -73.70, 0.005), np.arange(40.49, 40.92, 0.005))
            lon_f, lat_f = lon_g.ravel(), lat_g.ravel()
            rows, cols = arr.shape
            iy = np.clip(np.rint((b["north"] - lat_f) / (b["north"] - b["south"]) * (rows - 1)).astype(int), 0, rows - 1)
            ix = np.clip(np.rint((lon_f - b["west"]) / (b["east"] - b["west"]) * (cols - 1)).astype(int), 0, cols - 1)
            keep = land[iy, ix]
            lon_f, lat_f = lon_f[keep], lat_f[keep]
            peak = _sample_raster(arr, b, lon_f, lat_f, r=0) * depth_scale
            rtree = cKDTree(np.column_stack([rep[:, 0] * kx, rep[:, 1]]))
            dd, _ = rtree.query(np.column_stack([lon_f * kx, lat_f]))
            obs = km(dd) <= 0.6
            _contingency(out, peak, obs)
            out["n_cells"] = int(len(peak))
            out["verification_grid_km"] = 0.5
            out["obs_cell_fraction"] = round(float(obs.mean()), 4)
        else:
            out["reports_note"] = "no 311 flood reports for this event"
        if not pairs and not len(rep):
            out["status"] = "no_observations"
    else:
        pts = [(float(c["lon"]), float(c["lat"])) for c in cells if c.get("lon") is not None and c.get("lat") is not None]
        out["model_field"] = "StormScope-driven flood cells"
        out["n_floodnet"] = 0
        out["floodnet_note"] = "live FloodNet peaks are used for assimilation, not skill"
        if not pts or not len(rep):
            out["status"] = "no_observations"
            out["reports_note"] = "no live 311 flood reports" if not len(rep) else "no model cells"
        else:
            xy = np.asarray(pts)
            peak = np.asarray([max(c.get("h_hourly") or [0.0]) for c in cells if c.get("lon") is not None], dtype=np.float64)
            tree = cKDTree(np.column_stack([xy[:, 0] * kx, xy[:, 1]]))
            d2, _ = tree.query(np.column_stack([xy[:, 0] * kx, xy[:, 1]]), k=2)
            radius_km = max(1.0, 0.75 * float(np.median(km(d2[:, 1]))))
            rtree = cKDTree(np.column_stack([rep[:, 0] * kx, rep[:, 1]]))
            dcell, _ = rtree.query(np.column_stack([xy[:, 0] * kx, xy[:, 1]]))
            _contingency(out, peak, km(dcell) <= radius_km)
            out["n_cells"] = int(len(peak))
            out["verification_radius_km"] = round(radius_km, 2)
    out["brier_score"] = None
    out["brier_note"] = "not computed: no probabilistic ensemble verification wired"
    return out


def residual_inputs(
    cells: list[dict[str, Any]], *, event_id: str, mode: str, step: int, cosmos_obs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Real observations paired with the model's own depth at the nearest cell (for the archive)."""
    from scipy.spatial import cKDTree

    from telemetry.live_ingestion import fetch_floodnet_real, fetch_noaa_tide, fetch_noaa_tide_at

    live = mode == "live" or event_id == "live"
    when = when_utc(event_id, mode, step)
    kx = math.cos(math.radians(40.7))
    pts = [(c["lon"], c["lat"]) for c in cells if c.get("lon") is not None]
    tree = cKDTree(np.asarray([(x * kx, y) for x, y in pts])) if pts else None

    def model_at(lon: float, lat: float) -> float | None:
        if tree is None:
            return None
        d, i = tree.query([lon * kx, lat])
        return _depth_at(cells[i], step) if 111.0 * d <= 1.5 else None

    floodnet = []
    for f in fetch_floodnet_real(when, live=live):
        m = model_at(f.lon, f.lat)
        if m is not None:
            floodnet.append({**f.to_dict(), "forecast_m": m})
    cosmos = []
    for o in cosmos_obs or []:
        m = model_at(float(o["lon"]), float(o["lat"]))
        if m is not None:
            cosmos.append({**o, "forecast_m": m})
    tides = {}
    for key in ("battery", "kings_point"):
        try:
            tides[key] = (
                fetch_noaa_tide(key, hour=when.hour, allow_synthetic=False) if live else fetch_noaa_tide_at(when, key)
            ).to_dict()
        except LookupError:
            pass
    return {"floodnet": floodnet, "tides": tides, "cosmos": cosmos, "when_utc": when.isoformat()}


# ── Ida hindcast ensemble spread vs observed ground truth (Validate drawer) ─────

SCENARIO_IDS = ("S01", "S02", "S03", "S04", "S05", "S06", "S07")
QUANTILE_IDS = ("P10", "P50", "P90")
_ENSEMBLE_CACHE: dict[int, dict[str, Any]] = {}


def _hourly_scale(data: dict[str, Any]) -> np.ndarray:
    """SFINCS hourly depth time course, re-zeroed at T+0 — identical to ``build_dense_historical_cells``."""
    from api.server import _hour_scales_from

    hs = np.asarray(_hour_scales_from(data), dtype=np.float64)[:25]
    hs = np.clip((hs - hs[0]) / max(1.0 - hs[0], 1e-6), 0.0, None)
    return hs / max(float(hs.max()), 1e-6)


def _floodnet_hourly_obs(sensor_ids: list[str]) -> np.ndarray:
    """(25, n_sensors) real FloodNet depth (m) each hour; 0 when the sensor is not in a flood event."""
    from telemetry.live_ingestion import fetch_floodnet_real

    out = np.zeros((25, len(sensor_ids)), dtype=np.float64)
    for h in range(25):
        reads = {r.sensor_id: r.observed_depth_m for r in fetch_floodnet_real(IDA_T0 + timedelta(hours=h), live=False)}
        for j, sid in enumerate(sensor_ids):
            out[h, j] = float(reads.get(sid, 0.0))
    return out


def _reports_per_hour(reports: dict[str, Any]) -> list[int]:
    counts = [0] * 25
    for f in (reports or {}).get("features") or []:
        raw = str((f.get("properties") or {}).get("created_date") or "")
        try:
            has_tz = raw.endswith("Z") or (len(raw) > 19 and raw[19] in "+-")
            t = datetime.fromisoformat(raw.replace("Z", "+00:00") if has_tz else raw + "-04:00")
        except ValueError:
            continue
        h = int((t.astimezone(timezone.utc) - IDA_T0).total_seconds() // 3600)
        if 0 <= h < 25:
            counts[h] += 1
    return counts


def ida_ensemble_verification(sewer_clogging: int = 0) -> dict[str, Any]:
    """P10/P50/P90 × S01–S07 Ida hindcast envelope vs observed rain (MRMS), FloodNet depth and 311 reports.

    Members use exactly the scene physics: rain = Earth-2 quantile series; depth at each FloodNet sensor =
    SFINCS peak raster × quantile scale × GI (S06) × sewer gain × SFINCS hourly scale. Nothing is fitted to obs.
    """
    key = int(sewer_clogging)
    if key in _ENSEMBLE_CACHE:
        return _ENSEMBLE_CACHE[key]
    from api.server import _load_raw_product_scene, _quantile_series
    from app.data_bridge import GI_DEPTH_REDUCTION, PERCENTILE_SCALE
    from forcing.live_stormscope import sewer_blockage_gain
    from forecast.ida_radar import load_mrms_canvas_rates, mrms_nyc_box_mean
    from forecast.stormscope_nowcast import CONUS_EAST, CONUS_NORTH, CONUS_SOUTH, CONUS_WEST, GEN_PNG_HEIGHT, GEN_PNG_WIDTH
    from ingestion.nyc_311 import load_ida_2021_311

    data = _load_raw_product_scene(event_id="ida_2021", scenario="S01", quantile="P50", hour=14)
    forcing = data.get("earth2_forcing") or {}
    hs = _hourly_scale(data)
    gain = float(sewer_blockage_gain(float(sewer_clogging)))

    # observed: MRMS NYC-box hourly QPE (file k = accumulation ending T0 + k h)
    lons = np.linspace(CONUS_WEST, CONUS_EAST, GEN_PNG_WIDTH, dtype=np.float32)
    lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, GEN_PNG_HEIGHT, dtype=np.float32)
    mrms = np.asarray(mrms_nyc_box_mean(load_mrms_canvas_rates(lons, lats), lons, lats), dtype=np.float64)[:25]
    obs_rain_in = mrms / 25.4

    peaks = _ida_floodnet_peaks()
    arr, _land, b = _ida_peak_raster()
    sids = [p["sensor_id"] for p in peaks]
    raster_at = _sample_raster(arr, b, np.array([p["lon"] for p in peaks]), np.array([p["lat"] for p in peaks]))
    obs_depth = _floodnet_hourly_obs(sids)  # (25, n)
    reports = load_ida_2021_311(allow_network=False)
    rep_h = _reports_per_hour(reports)

    csi_cache: dict[float, dict[str, Any]] = {}
    members = []
    for sc in SCENARIO_IDS:
        gi = (1.0 - GI_DEPTH_REDUCTION) if sc == "S06" else 1.0
        for q in QUANTILE_IDS:
            rain = np.asarray((_quantile_series(forcing.get("rain_mm_hr"), q) or [0.0] * 25)[:25], dtype=np.float64)
            rain = np.pad(rain, (0, max(0, 25 - rain.size)))[:25] / 25.4
            scale = float(PERCENTILE_SCALE.get(q, 1.0)) * gi * gain
            mod_depth = raster_at[None, :] * scale * hs[:, None]  # (25, n)
            if round(scale, 6) not in csi_cache:
                v = validate_real([], reports, event_id="ida_2021", mode="historical", depth_scale=scale)
                csi_cache[round(scale, 6)] = {k: v.get(k) for k in ("csi_0_05", "csi_0_15", "csi_0_5", "pod_0_15", "far_0_15")}
            err_r = rain - obs_rain_in
            pk_mod, pk_obs = mod_depth.max(0), np.asarray([p["obs_peak_m"] for p in peaks])
            members.append(
                {
                    "scenario": sc,
                    "quantile": q,
                    "depth_scale": round(scale, 4),
                    "rain_in_hr": [round(float(x), 4) for x in rain],
                    "depth_max_sensor_m": [round(float(x), 4) for x in mod_depth.max(1)],
                    "metrics": {
                        "rain_rmse_in_hr": round(float(np.sqrt(np.mean(err_r**2))), 4),
                        "rain_bias_in_hr": round(float(np.mean(err_r)), 4),
                        "depth_rmse_m": round(float(np.sqrt(np.mean((mod_depth - obs_depth) ** 2))), 4),
                        "depth_bias_m": round(float(np.mean(mod_depth - obs_depth)), 4),
                        "peak_depth_rmse_m": round(float(np.sqrt(np.mean((pk_mod - pk_obs) ** 2))), 4),
                        "peak_depth_bias_m": round(float(np.mean(pk_mod - pk_obs)), 4),
                        **csi_cache[round(scale, 6)],
                    },
                }
            )

    def env(field: str) -> dict[str, list[float]]:
        a = np.asarray([m[field] for m in members])
        p50 = np.asarray([m[field] for m in members if m["quantile"] == "P50" and m["scenario"] == "S01"])[0]
        return {"lo": [round(float(x), 4) for x in a.min(0)], "p50": [round(float(x), 4) for x in p50],
                "hi": [round(float(x), 4) for x in a.max(0)]}

    out = {
        "event_id": "ida_2021",
        "t0_utc": IDA_T0.isoformat(),
        "hours": list(range(25)),
        "sewer_clogging": key,
        "observed": {
            "rain_in_hr": [round(float(x), 4) for x in obs_rain_in],
            "rain_source": "NOAA MRMS MultiSensor QPE 1H Pass1, NYC-box mean (archived GRIB2)",
            "floodnet_max_depth_m": [round(float(x), 4) for x in obs_depth.max(1)],
            "floodnet_sensors": [{**p, "obs_peak_m": round(p["obs_peak_m"], 3), "model_raster_m": round(float(r), 3)} for p, r in zip(peaks, raster_at)],
            "depth_source": "FloodNet NYC flood-event depth series (5 sensors flooding during Ida)",
            "reports_311_per_hour": rep_h,
            "reports_311_total": int(sum(rep_h)),
            "reports_source": "NYC 311 (erm2-nwe9) flood/sewer complaints, Sept 1–2 2021",
        },
        "envelope": {"rain_in_hr": env("rain_in_hr"), "depth_max_sensor_m": env("depth_max_sensor_m")},
        "members": members,
        "notes": [
            "Envelope = min/max over P10/P50/P90 × S01–S07; centre line = S01 P50 (the verified hindcast baseline).",
            "S01–S05 and S07 share identical forcing and physics; only S06 (green infrastructure, −28 % depth) differs.",
            "P99 is not an available ensemble member (Earth-2 archive provides P10/P50/P90).",
        ],
    }
    _ENSEMBLE_CACHE[key] = out
    return out
