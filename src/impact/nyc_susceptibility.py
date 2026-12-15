#!/usr/bin/env python3
"""NYC flood susceptibility & impact scoring for exported SFINCS layers.

Overlays ``hmax`` COG / Zarr depths on building footprints, critical
infrastructure points, transit entrances, and census-tract SVI to produce
depth-damage tiers, duration-above-threshold estimates, and composite
tract-level susceptibility scores.

Usage::

    python -m src.impact.nyc_susceptibility \\
        --config configs/nyc_scenarios.yaml \\
        --scenario ida_tidesurge_rp10_pluvial \\
        --hmax-cog outputs/cpu_baseline/hmax_cog.tif \\
        --out-dir outputs/impact
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import rasterio
import yaml
from rasterio.sample import sample_gen

from compute.backend import ComputeContext, get_compute_context


TIER_ORDER = ("nuisance", "disruptive", "severe", "dry")


def load_scenario_config(path: Path) -> dict[str, Any]:
    with open(path) as f:
        cfg = yaml.safe_load(f)
    if "scenarios" not in cfg:
        raise ValueError(f"{path} missing 'scenarios' list")
    return cfg


def get_scenario(cfg: dict[str, Any], scenario_id: str) -> dict[str, Any]:
    for sc in cfg["scenarios"]:
        if sc["id"] == scenario_id:
            return sc
    raise KeyError(f"Scenario {scenario_id!r} not found in config")


def classify_depth(depth_m: float, tiers: dict[str, list]) -> str:
    if depth_m is None or not np.isfinite(depth_m) or depth_m <= 0:
        return "dry"
    nuisance = tiers.get("nuisance", [0.0, 0.15])
    disruptive = tiers.get("disruptive", [0.15, 0.5])
    severe = tiers.get("severe", [0.5, None])
    if depth_m < float(nuisance[1]):
        return "nuisance" if depth_m >= float(nuisance[0]) else "dry"
    if depth_m < float(disruptive[1]):
        return "disruptive"
    return "severe"


def estimate_duration_h(depth_m: float, threshold_m: float, recession_rate: float) -> float:
    """Simple recession-based duration above threshold (hours)."""
    if not np.isfinite(depth_m) or depth_m <= threshold_m or recession_rate <= 0:
        return 0.0
    return float((depth_m - threshold_m) / recession_rate)


def sample_raster_at_geoms(
    raster_path: Path,
    gdf: gpd.GeoDataFrame,
    *,
    use_centroid: bool = True,
) -> np.ndarray:
    """Sample raster values at feature centroids (or points)."""
    with rasterio.open(raster_path) as src:
        if gdf.crs and src.crs and gdf.crs != src.crs:
            gdf = gdf.to_crs(src.crs)
        coords = []
        for geom in gdf.geometry:
            if geom is None or geom.is_empty:
                coords.append((np.nan, np.nan))
                continue
            pt = geom.centroid if use_centroid and geom.geom_type != "Point" else geom
            if geom.geom_type != "Point" and not use_centroid:
                pt = geom.representative_point()
            coords.append((pt.x, pt.y))
        values = np.array(
            [v[0] if np.isfinite(v[0]) else np.nan for v in sample_gen(src, coords)],
            dtype=np.float64,
        )
        nodata = src.nodata
        if nodata is not None:
            values = np.where(values == nodata, np.nan, values)
    return values


def _tier_score(tier: str) -> float:
    return {"dry": 0.0, "nuisance": 0.25, "disruptive": 0.6, "severe": 1.0}.get(tier, 0.0)


def score_exposure_layer(
    gdf: gpd.GeoDataFrame,
    depths: np.ndarray,
    *,
    tiers: dict[str, list],
    duration_cfg: dict[str, Any],
    id_field: str | None = None,
) -> gpd.GeoDataFrame:
    out = gdf.copy()
    out["hmax_m"] = depths
    out["depth_tier"] = [classify_depth(float(d) if np.isfinite(d) else 0.0, tiers) for d in depths]
    out["duration_above_thr_h"] = [
        estimate_duration_h(
            float(d) if np.isfinite(d) else 0.0,
            float(duration_cfg.get("threshold_m", 0.15)),
            float(duration_cfg.get("recession_rate_m_per_h", 0.05)),
        )
        for d in depths
    ]
    out["impact_score"] = [_tier_score(t) for t in out["depth_tier"]]
    # Duration amplifies disruption (cap at 1.5×)
    dur = out["duration_above_thr_h"].to_numpy(dtype=float)
    out["impact_score"] = np.clip(out["impact_score"] * (1.0 + np.minimum(dur / 24.0, 0.5)), 0, 1.5)
    if id_field and id_field in out.columns:
        out = out.rename(columns={id_field: "feature_id"})
    return out


def overlay_exposures(
    hmax_cog: Path,
    vector_paths: dict[str, Path],
    cfg: dict[str, Any],
) -> dict[str, gpd.GeoDataFrame]:
    tiers = cfg.get("depth_tiers_m", {})
    duration_cfg = cfg.get("duration", {})
    results: dict[str, gpd.GeoDataFrame] = {}

    layer_id_fields = {
        "buildings": "building_id",
        "critical_infrastructure": "facility_id",
        "transit_entrances": "entrance_id",
        "census_tracts": "GEOID",
    }
    for name, path in vector_paths.items():
        if not path or not Path(path).exists():
            continue
        gdf = gpd.read_file(path)
        depths = sample_raster_at_geoms(hmax_cog, gdf)
        scored = score_exposure_layer(
            gdf,
            depths,
            tiers=tiers,
            duration_cfg=duration_cfg,
            id_field=layer_id_fields.get(name),
        )
        results[name] = scored
    return results


def composite_tract_scores(
    exposures: dict[str, gpd.GeoDataFrame],
    cfg: dict[str, Any],
    *,
    compute: ComputeContext | None = None,
) -> gpd.GeoDataFrame:
    """Aggregate exposure impacts to census tracts with SVI weighting."""
    if "census_tracts" not in exposures:
        raise KeyError("census_tracts layer required for composite scoring")

    ctx = compute or get_compute_context()
    tracts = exposures["census_tracts"].copy()
    weights = cfg.get("exposure_weights", {})
    svi_weight = float(cfg.get("social_vulnerability", {}).get("weight", 0.35))
    svi_field = cfg.get("social_vulnerability", {}).get("index_field", "svi")
    if svi_field not in tracts.columns and "RPL_THEMES" in tracts.columns:
        svi_field = "RPL_THEMES"
    if svi_field not in tracts.columns and "svi" in tracts.columns:
        svi_field = "svi"

    # Spatial join point/polygon exposures into tracts via ComputeContext
    tract_geom = tracts[["geometry"]].copy()
    tract_geom["tract_ix"] = np.arange(len(tract_geom))

    def mean_impact(layer_name: str) -> np.ndarray:
        if layer_name not in exposures:
            return np.zeros(len(tracts), dtype=float)
        layer = exposures[layer_name]
        if layer.empty:
            return np.zeros(len(tracts), dtype=float)
        joined = ctx.spatial_join(
            layer[["impact_score", "geometry"]],
            tract_geom,
            how="left",
            predicate="intersects",
        )
        means = joined.groupby("tract_ix")["impact_score"].mean()
        arr = np.zeros(len(tracts), dtype=float)
        arr[means.index.astype(int)] = means.values
        return arr

    bldg = mean_impact("buildings")
    crit = mean_impact("critical_infrastructure")
    transit = mean_impact("transit_entrances")

    # Tract self depth impact
    tract_depth_impact = tracts["impact_score"].to_numpy(dtype=float)
    svi = tracts[svi_field].to_numpy(dtype=float) if svi_field in tracts.columns else np.zeros(len(tracts))
    svi = np.nan_to_num(svi, nan=0.0)

    w_b = float(weights.get("buildings", 0.30))
    w_c = float(weights.get("critical_infrastructure", 0.25))
    w_t = float(weights.get("transit_entrances", 0.20))
    w_s = float(weights.get("social_vulnerability", 0.25))
    w_sum = w_b + w_c + w_t + w_s
    w_b, w_c, w_t, w_s = w_b / w_sum, w_c / w_sum, w_t / w_sum, w_s / w_sum

    # Blend physical exposure with SVI (svi_weight already reflected in w_s)
    physical = 0.5 * tract_depth_impact + 0.2 * bldg + 0.15 * crit + 0.15 * transit
    composite = (1.0 - w_s) * physical + w_s * (svi * np.maximum(physical, 0.05))
    # Also expose weighted form requested by config
    weighted = w_b * bldg + w_c * crit + w_t * transit + w_s * svi * np.maximum(tract_depth_impact, 0.05)
    tracts["exposure_buildings"] = bldg
    tracts["exposure_critical"] = crit
    tracts["exposure_transit"] = transit
    tracts["physical_impact"] = physical
    tracts["susceptibility_score"] = np.clip(0.5 * composite + 0.5 * weighted, 0, 1.5)
    tracts["susceptibility_score"] = np.clip(tracts["susceptibility_score"] / 1.5, 0, 1.0)
    return tracts


def _resolve_path(value: str | Path, root: Path | None = None) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    # Prefer CWD, then repo root (parent of configs/)
    if path.exists():
        return path.resolve()
    if root is not None:
        candidate = (root / path).resolve()
        if candidate.exists():
            return candidate
    return path


def resolve_vector_paths(cfg: dict[str, Any], *, root: Path | None = None) -> dict[str, Path]:
    """Prefer staged NYC Open Data GeoPackages; fall back to synthetic fixtures."""
    hooks = cfg.get("data_hooks", {}) or {}
    open_data = hooks.get("nyc_open_data", {}) or {}
    fixtures = hooks.get("local_fixtures", {}) or {}
    root = root or Path.cwd()

    # Map config keys → scorer layer names
    open_map = {
        "buildings": "buildings",
        "critical_infrastructure": "critical_infrastructure",
        "subway_entrances": "transit_entrances",
        "census_svi": "census_tracts",
    }
    fixture_keys = {
        "buildings",
        "critical_infrastructure",
        "transit_entrances",
        "census_tracts",
    }

    paths: dict[str, Path] = {}
    for src_key, layer_name in open_map.items():
        candidate = open_data.get(src_key)
        if not candidate:
            continue
        resolved = _resolve_path(candidate, root)
        if resolved.exists():
            paths[layer_name] = resolved

    for key in fixture_keys:
        if key in paths:
            continue
        candidate = fixtures.get(key)
        if not candidate:
            continue
        resolved = _resolve_path(candidate, root)
        if resolved.exists():
            paths[key] = resolved
    return paths

def score_scenario(
    cfg: dict[str, Any],
    scenario_id: str,
    hmax_cog: Path,
    vector_paths: dict[str, Path] | None = None,
    *,
    compute: ComputeContext | None = None,
) -> dict[str, Any]:
    scenario = get_scenario(cfg, scenario_id)
    if vector_paths is None:
        vector_paths = resolve_vector_paths(cfg)

    ctx = compute or get_compute_context()
    exposures = overlay_exposures(hmax_cog, vector_paths, cfg)
    tracts = composite_tract_scores(exposures, cfg, compute=ctx)

    tier_counts: dict[str, dict[str, int]] = {}
    for name, gdf in exposures.items():
        vc = gdf["depth_tier"].value_counts().to_dict()
        tier_counts[name] = {t: int(vc.get(t, 0)) for t in ("dry", "nuisance", "disruptive", "severe")}

    summary = {
        "scenario_id": scenario_id,
        "scenario_label": scenario.get("label"),
        "hmax_cog": str(hmax_cog),
        "n_tracts": int(len(tracts)),
        "mean_susceptibility": float(tracts["susceptibility_score"].mean()),
        "max_susceptibility": float(tracts["susceptibility_score"].max()),
        "tier_counts": tier_counts,
        "tidal_surge": scenario.get("tidal_surge"),
        "pluvial": scenario.get("pluvial"),
        "sea_level_rise": scenario.get("sea_level_rise"),
        "infiltration": scenario.get("infiltration"),
    }
    return {"summary": summary, "exposures": exposures, "tracts": tracts}


def run_susceptibility(
    config_path: Path,
    scenario_id: str,
    hmax_cog: Path,
    out_dir: Path,
    vector_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    cfg = load_scenario_config(config_path)
    result = score_scenario(cfg, scenario_id, hmax_cog, vector_paths=vector_paths)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    tracts: gpd.GeoDataFrame = result["tracts"]
    tracts_path = out_dir / f"tract_susceptibility_{scenario_id}.geojson"
    tracts.to_file(tracts_path, driver="GeoJSON")

    for name, gdf in result["exposures"].items():
        if name == "census_tracts":
            continue
        gdf.to_file(out_dir / f"exposure_{name}_{scenario_id}.geojson", driver="GeoJSON")

    summary_path = out_dir / f"impact_summary_{scenario_id}.json"
    summary_path.write_text(json.dumps(result["summary"], indent=2) + "\n")

    # Compact CSV without geometry
    csv_path = out_dir / f"tract_susceptibility_{scenario_id}.csv"
    tracts.drop(columns="geometry").to_csv(csv_path, index=False)

    return {
        "summary": result["summary"],
        "tracts_geojson": str(tracts_path),
        "summary_json": str(summary_path),
        "tracts_csv": str(csv_path),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.impact.nyc_susceptibility",
        description="Score NYC flood susceptibility from hmax COG + exposure vectors",
    )
    p.add_argument("--config", type=Path, default=Path("configs/nyc_scenarios.yaml"))
    p.add_argument("--scenario", type=str, required=True)
    p.add_argument("--hmax-cog", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out = run_susceptibility(args.config, args.scenario, args.hmax_cog, args.out_dir)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
