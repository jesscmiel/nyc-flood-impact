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
