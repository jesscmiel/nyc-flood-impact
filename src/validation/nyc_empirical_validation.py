#!/usr/bin/env python3
"""Empirical NYC flood validation + FVI blind-spot analysis."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.windows import Window


def _meters_to_crs_units(distance_m: float, crs) -> float:
    if crs is None:
        return distance_m
    units = (getattr(crs, "linear_units", None) or "").lower()
    if "metre" in units or "meter" in units:
        return distance_m
    if "foot" in units:
        return distance_m * 3.280839895
    return distance_m


def _max_depth_with_buffer(src: rasterio.io.DatasetReader, x: float, y: float, buffer_units: float) -> float:
    col, row = src.index(x, y)
    if col < 0 or row < 0 or col >= src.width or row >= src.height:
        return float("nan")
    px = max(abs(src.transform.a), abs(src.transform.e))
    radius_px = max(1, int(np.ceil(buffer_units / max(px, 1e-6))))
    c0 = max(0, col - radius_px)
    r0 = max(0, row - radius_px)
    c1 = min(src.width, col + radius_px + 1)
    r1 = min(src.height, row + radius_px + 1)
    if c1 <= c0 or r1 <= r0:
        return float("nan")
    w = Window(c0, r0, c1 - c0, r1 - r0)
    arr = src.read(1, window=w)
    nodata = src.nodata
    if nodata is not None:
        arr = np.where(arr == nodata, np.nan, arr)
    return float(np.nanmax(arr)) if np.isfinite(arr).any() else float("nan")


def sample_depths_at_points(points: gpd.GeoDataFrame, hmax_cog: Path, buffer_m: float = 25.0) -> gpd.GeoDataFrame:
    out = points.copy()
    with rasterio.open(hmax_cog) as src:
        if out.crs != src.crs:
            out = out.to_crs(src.crs)
        buf_units = _meters_to_crs_units(buffer_m, src.crs)
        depths = []
        for geom in out.geometry:
            if geom is None or geom.is_empty:
                depths.append(np.nan)
                continue
            pt = geom if geom.geom_type == "Point" else geom.centroid
            depths.append(_max_depth_with_buffer(src, pt.x, pt.y, buf_units))
        out["hmax_model_m"] = depths
    return out


def empirical_point_metrics(sampled: gpd.GeoDataFrame, depth_threshold_m: float = 0.05) -> dict[str, Any]:
    depths = pd.to_numeric(sampled["hmax_model_m"], errors="coerce")
    n_total = int(len(depths))
    n_valid = int(depths.notna().sum())
    n_hits = int((depths >= depth_threshold_m).sum())
    recall = float(n_hits / n_valid) if n_valid else 0.0
    return {
        "n_points_total": n_total,
        "n_points_with_modeled_depth": n_valid,
        "n_hits_above_threshold": n_hits,
        "recall_hit_rate": recall,
        "depth_threshold_m": depth_threshold_m,
        "depth_distribution_m": {
            "mean": float(depths.mean()) if n_valid else 0.0,
            "p50": float(depths.quantile(0.5)) if n_valid else 0.0,
            "p90": float(depths.quantile(0.9)) if n_valid else 0.0,
            "max": float(depths.max()) if n_valid else 0.0,
        },
    }


def paired_depth_metrics(observed: Any, modeled: Any) -> dict[str, Any]:
    """RMSE / MAE / bias / R² over finite (obs, mod) pairs only — never returns NaN strings."""
    obs = np.asarray(observed, dtype=float).ravel()
    mod = np.asarray(modeled, dtype=float).ravel()
    if obs.size == 0 or mod.size == 0 or obs.size != mod.size:
        return {
            "n": 0,
            "rmse_m": None,
            "mae_m": None,
            "bias_m": None,
            "r2": None,
            "label": "N/A",
        }
    mask = np.isfinite(obs) & np.isfinite(mod)
    n = int(mask.sum())
    if n < 2:
        return {
            "n": n,
            "rmse_m": None,
            "mae_m": None,
            "bias_m": None,
            "r2": None,
            "label": "N/A",
        }
    o = obs[mask]
    m = mod[mask]
    resid = m - o
    rmse = float(np.sqrt(np.mean(resid**2)))
    mae = float(np.mean(np.abs(resid)))
    bias = float(np.mean(resid))
    denom = float(np.sum((o - np.mean(o)) ** 2))
    r2 = float(1.0 - np.sum((o - m) ** 2) / denom) if denom > 0 else 0.0
    if not np.isfinite(r2):
        r2 = 0.0
    return {
        "n": n,
        "rmse_m": rmse,
        "mae_m": mae,
        "bias_m": bias,
        "r2": r2,
        "label": f"RMSE {rmse:.2f} m · R² {r2:.2f}",
    }


def classify_blindspots(tracts: gpd.GeoDataFrame, fvi: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    t = tracts.copy()
    f = fvi.copy()
    if t.crs != f.crs:
        f = f.to_crs(t.crs)
    if "geoid" not in f.columns:
        f["geoid"] = f.get("GEOID", f.index.astype(str)).astype(str)
    if "feature_id" not in t.columns:
        t["feature_id"] = t.get("GEOID", t.index.astype(str)).astype(str)
    t["feature_id"] = t["feature_id"].astype(str)
    f["geoid"] = f["geoid"].astype(str)

    merged = t.merge(
        f[[c for c in ("geoid", "fshri", "ss_cur", "ss_50s", "ss_80s", "tid_20s", "tid_50s", "tid_80s", "geometry") if c in f.columns]],
        left_on="feature_id",
        right_on="geoid",
        how="left",
        suffixes=("", "_fvi"),
    )
    for col in ("susceptibility_score", "fshri", "ss_cur", "ss_50s"):
        if col not in merged.columns:
            merged[col] = np.nan
        merged[col] = pd.to_numeric(merged[col], errors="coerce")

    s_hi = merged["susceptibility_score"].median(skipna=True)
    f_hi = merged["ss_cur"].fillna(merged["ss_50s"]).median(skipna=True)
    if pd.isna(s_hi):
        s_hi = 0.5
    if pd.isna(f_hi):
        f_hi = 0.5

    surge = merged["ss_cur"].fillna(merged["ss_50s"]).fillna(merged["fshri"])
    sfincs_high = merged["susceptibility_score"] >= s_hi
    fvi_high = surge >= f_hi

    quadrant = np.where(
        sfincs_high & fvi_high,
        "Coastal + Pluvial Compound Hotspot",
        np.where(
            sfincs_high & ~fvi_high,
            "Inland Pluvial Blind-Spot",
            np.where(
                ~sfincs_high & fvi_high,
                "Coastal Surge Legacy Zone",
                "Low Compound Risk",
            ),
        ),
    )
    merged["blindspot_quadrant"] = quadrant
    merged["surge_fvi"] = surge
    # Keep a single active geometry column for file export.
    geom_cols = [c for c in merged.columns if c.startswith("geometry") and c != "geometry"]
    if geom_cols:
        merged = merged.drop(columns=geom_cols)
    return merged


def run_empirical_benchmark(
    *,
    hmax_cog: Path,
    susceptibility_tracts: Path,
    fvi_tracts: Path,
    reports_311: Path,
    floodnet_sensors: Path,
    out_json: Path,
    out_blindspot_gpkg: Path,
    buffer_m: float = 25.0,
    depth_threshold_m: float = 0.05,
) -> dict[str, Any]:
    tracts = gpd.read_file(susceptibility_tracts)
    fvi = gpd.read_file(fvi_tracts)
    r311 = gpd.read_file(reports_311)
    sensors = gpd.read_file(floodnet_sensors)

    r311_s = sample_depths_at_points(r311, hmax_cog=hmax_cog, buffer_m=buffer_m)
    sensors_s = sample_depths_at_points(sensors, hmax_cog=hmax_cog, buffer_m=buffer_m)

    blind = classify_blindspots(tracts, fvi)
    out_blindspot_gpkg.parent.mkdir(parents=True, exist_ok=True)
    if out_blindspot_gpkg.exists():
        out_blindspot_gpkg.unlink()
    blind.to_file(out_blindspot_gpkg, layer="fvi_blindspot_tracts", driver="GPKG")

    metrics_311 = empirical_point_metrics(r311_s, depth_threshold_m=depth_threshold_m)
    metrics_sensor = empirical_point_metrics(sensors_s, depth_threshold_m=depth_threshold_m)
    q_counts = (
        blind["blindspot_quadrant"].value_counts().rename_axis("quadrant").reset_index(name="count")
    )

    report = {
        "inputs": {
            "hmax_cog": str(hmax_cog),
            "susceptibility_tracts": str(susceptibility_tracts),
            "fvi_tracts": str(fvi_tracts),
            "reports_311": str(reports_311),
            "floodnet_sensors": str(floodnet_sensors),
        },
        "params": {"buffer_m": buffer_m, "depth_threshold_m": depth_threshold_m},
        "point_validation": {
            "nyc_311": metrics_311,
            "floodnet": metrics_sensor,
        },
        "fvi_blindspot_quadrants": q_counts.to_dict(orient="records"),
        "n_tracts": int(len(blind)),
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2) + "\n")
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--hmax-cog", type=Path, required=True)
    p.add_argument("--susceptibility-tracts", type=Path, required=True)
    p.add_argument("--fvi-tracts", type=Path, default=Path("data/validation/nyc_fvi_tracts.gpkg"))
    p.add_argument("--reports-311", type=Path, default=Path("data/validation/nyc_311_flood_reports.gpkg"))
    p.add_argument("--floodnet-sensors", type=Path, default=Path("data/validation/nyc_floodnet_sensors.gpkg"))
    p.add_argument("--buffer-m", type=float, default=25.0)
    p.add_argument("--depth-threshold-m", type=float, default=0.05)
    p.add_argument("--out-json", type=Path, default=Path("outputs/validation/nyc_empirical_benchmark.json"))
    p.add_argument("--out-blindspot-gpkg", type=Path, default=Path("outputs/validation/fvi_blindspot_tracts.gpkg"))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = run_empirical_benchmark(
        hmax_cog=args.hmax_cog,
        susceptibility_tracts=args.susceptibility_tracts,
        fvi_tracts=args.fvi_tracts,
        reports_311=args.reports_311,
        floodnet_sensors=args.floodnet_sensors,
        out_json=args.out_json,
        out_blindspot_gpkg=args.out_blindspot_gpkg,
        buffer_m=args.buffer_m,
        depth_threshold_m=args.depth_threshold_m,
    )
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
