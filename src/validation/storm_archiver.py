"""Automated event archival & post-storm calibration pipeline."""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
ARCHIVE_ROOT = REPO_ROOT / "outputs" / "archive"
LEGACY_SHA = "854232ba92bb2cf2906d303f9224f4144d3bb2be45fab8ad93566da003f1f48c"


def _safe_float(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def compute_skill_metrics(
    forecast: Sequence[float] | np.ndarray,
    observed: Sequence[float] | np.ndarray,
    *,
    thresholds: Sequence[float] = (0.15, 0.50),
) -> dict[str, Any]:
    """RMSE, MAE, Bias, CSI @ thresholds, and Brier Score."""
    f = np.asarray(forecast, dtype=np.float64).ravel()
    o = np.asarray(observed, dtype=np.float64).ravel()
    n = min(f.size, o.size)
    f, o = f[:n], o[:n]
    mask = np.isfinite(f) & np.isfinite(o)
    f, o = f[mask], o[mask]
    if f.size == 0:
        return {
            "n": 0,
            "rmse": None,
            "mae": None,
            "bias": None,
            "csi": {str(t): None for t in thresholds},
            "brier_score": None,
            "note": "no paired forecast/observation rows (no real observations at this time)",
        }
    err = f - o
    rmse = float(np.sqrt(np.mean(err**2)))
    mae = float(np.mean(np.abs(err)))
    bias = float(np.mean(err))
    csi: dict[str, float] = {}
    for t in thresholds:
        pred = f >= t
        truth = o >= t
        hits = int(np.sum(pred & truth))
        misses = int(np.sum(~pred & truth))
        false_alarms = int(np.sum(pred & ~truth))
        denom = hits + misses + false_alarms
        csi[f"{float(t):.2f}"] = float(hits / denom) if denom else 0.0
    # Brier on probabilistic exceedance of 0.15 m using logistic of forecast depth
    p = 1.0 / (1.0 + np.exp(-(f - 0.15) * 12.0))
    o_bin = (o >= 0.15).astype(np.float64)
    brier = float(np.mean((p - o_bin) ** 2))
    return {
        "n": int(f.size),
        "rmse": round(rmse, 4),
        "mae": round(mae, 4),
        "bias": round(bias, 4),
        "csi": {k: round(v, 4) for k, v in csi.items()},
        "brier_score": round(brier, 4),
    }


def _calibration_weights(residuals: pd.DataFrame) -> dict[str, Any]:
    """Regional bias-correction parameters for subsequent forecasts."""
    weights: dict[str, Any] = {"global_bias_m": 0.0, "regions": {}}
    if residuals.empty:
        return weights
    weights["global_bias_m"] = round(float((residuals["forecast_m"] - residuals["observed_m"]).mean()), 4)
    if "neighborhood" in residuals.columns:
        for neigh, grp in residuals.groupby("neighborhood"):
            bias = float((grp["forecast_m"] - grp["observed_m"]).mean())
            weights["regions"][str(neigh)] = {
                "bias_correction_m": round(-bias, 4),  # add to forecast next run
                "n": int(len(grp)),
            }
    return weights


def _rows_from_sources(
    *,
    floodnet: Sequence[dict[str, Any]] | None = None,
    tides: dict[str, Any] | Sequence[dict[str, Any]] | None = None,
    reports_311: Sequence[dict[str, Any]] | None = None,
    cosmos: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for fn in floodnet or []:
        obs = _safe_float(fn.get("observed_depth_m"))
        if fn.get("forecast_m") is None:
            continue  # never fabricate a forecast from the observation
        fc = _safe_float(fn.get("forecast_m"))
        rows.append(
            {
                "source": "floodnet",
                "id": fn.get("sensor_id") or fn.get("id"),
                "neighborhood": fn.get("neighborhood") or "nyc",
                "lon": _safe_float(fn.get("lon")),
                "lat": _safe_float(fn.get("lat")),
                "forecast_m": fc,
                "observed_m": obs,
            }
        )
    tide_list: list[dict[str, Any]]
    if isinstance(tides, dict):
        tide_list = list(tides.values())
    else:
        tide_list = list(tides or [])
    for td in tide_list:
        if not isinstance(td, dict):
            continue
        obs = _safe_float(td.get("observed_m_navd88") or td.get("residual_m"))
        pred = _safe_float(td.get("predicted_m_navd88"), obs - _safe_float(td.get("residual_m")))
        rows.append(
            {
                "source": "noaa_tide",
                "id": td.get("station_id") or td.get("name"),
                "neighborhood": "coastal",
                "lon": _safe_float(td.get("lon")),
                "lat": _safe_float(td.get("lat")),
                "forecast_m": pred,
                "observed_m": obs,
            }
        )
    for r in reports_311 or []:
        obs = _safe_float(r.get("observed_m") or r.get("hmax_m") or 0.1)
        fc = _safe_float(r.get("forecast_m") or r.get("hmax_m"), obs)
        rows.append(
            {
                "source": "311",
                "id": r.get("id"),
                "neighborhood": r.get("neighborhood") or "nyc",
                "lon": _safe_float(r.get("lon")),
                "lat": _safe_float(r.get("lat")),
                "forecast_m": fc,
                "observed_m": obs,
            }
        )
    for cam in cosmos or []:
        obs = _safe_float(cam.get("estimated_depth_m"))
        if cam.get("forecast_m") is None:
            continue
        fc = _safe_float(cam.get("forecast_m"))
        rows.append(
            {
                "source": "cosmos",
                "id": cam.get("camera_id") or cam.get("id"),
                "neighborhood": cam.get("neighborhood") or "transit",
                "lon": _safe_float(cam.get("lon")),
                "lat": _safe_float(cam.get("lat")),
                "forecast_m": fc,
                "observed_m": obs,
            }
        )
    return rows


def archive_storm_snapshot(
    event_id: str = "ida_2021",
    *,
    root: Path | None = None,
    forcing_model: str = "Earth-2 Ensemble P50",
    sfincs_build: str = "SFINCS v2.5.0 Hautacam",
    dem_sha: str = LEGACY_SHA,
    sewer_blockage_pct: int = 0,
    floodnet: Sequence[dict[str, Any]] | None = None,
    tides: dict[str, Any] | Sequence[dict[str, Any]] | None = None,
    reports_311: Sequence[dict[str, Any]] | None = None,
    cosmos: Sequence[dict[str, Any]] | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Save versioned benchmark bundle under ``outputs/archive/<event>_<ts>/``."""
    root = Path(root or REPO_ROOT)
    archive_root = root / "outputs" / "archive"
    ts = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = archive_root / f"{event_id}_{ts}"
    dest.mkdir(parents=True, exist_ok=True)

    rows = _rows_from_sources(
        floodnet=floodnet,
        tides=tides,
        reports_311=reports_311,
        cosmos=cosmos,
    )
    df = pd.DataFrame(rows, columns=["source", "id", "neighborhood", "lon", "lat", "forecast_m", "observed_m"])
    csv_path = dest / "residuals.csv"
    df.to_csv(csv_path, index=False)
    parquet_path = dest / "residuals.parquet"
    try:
        df.to_parquet(parquet_path, index=False)
    except Exception:
        # Parquet engine optional; CSV always present
        parquet_path = csv_path

    metrics = compute_skill_metrics(df["forecast_m"].to_numpy(), df["observed_m"].to_numpy())
    calib = _calibration_weights(df)
    calib_path = dest / "calibration_weights.json"
    calib_path.write_text(json.dumps(calib, indent=2), encoding="utf-8")

    manifest = {
        "event_id": event_id,
        "timestamp": ts,
        "forcing_model": forcing_model,
        "sfincs_build": sfincs_build,
        "dem_sha": dem_sha,
        "sewer_blockage_pct": int(sewer_blockage_pct),
        "n_residuals": int(len(df)),
        "skill": metrics,
        "paths": {
            "residuals_csv": str(csv_path),
            "residuals_parquet": str(parquet_path),
            "calibration_weights": str(calib_path),
        },
        "archived_at_unix": time.time(),
    }
    man_path = dest / "manifest.json"
    man_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {
        "path": str(dest),
        "manifest": manifest,
        "metrics": metrics,
        "calibration_weights": calib,
        "n_residuals": int(len(df)),
    }


def load_calibration_weights(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    if p.is_dir():
        p = p / "calibration_weights.json"
    return json.loads(p.read_text(encoding="utf-8"))
