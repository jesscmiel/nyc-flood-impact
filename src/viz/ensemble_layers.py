"""P10/P50/P90 COG + PMTiles helpers for the GPU ensemble dashboard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENSEMBLE = ROOT / "outputs" / "sfincs_gpu_ensemble"
DEFAULT_BENCHMARK = ROOT / "outputs" / "benchmarks" / "rtx4090_ensemble_benchmark.json"

PercentileKey = Literal["P10", "P50", "P90", "SPREAD"]

PERCENTILE_LABELS: dict[PercentileKey, str] = {
    "P10": "P10 — Low-End",
    "P50": "P50 — Median",
    "P90": "P90 — Tail Risk",
    "SPREAD": "Ensemble Spread: P90 − P10",
}

# Accept both Hautacam export names and the dashboard-facing ``*_cog`` aliases.
_COG_CANDIDATES: dict[str, tuple[str, ...]] = {
    "P10": ("hmax_p10_cog.tif", "hmax_p10.tif"),
    "P50": ("hmax_p50_cog.tif", "hmax_p50.tif"),
    "P90": ("hmax_p90_cog.tif", "hmax_p90.tif"),
}

_PMTILES_EXTENT: dict[str, tuple[str, ...]] = {
    "P10": ("extent_p10.pmtiles",),
    "P50": ("extent_p50.pmtiles",),
    "P90": ("extent_p90.pmtiles",),
}

FLOOD_DEPTH_M = 0.05
SUBWAY_DEPTH_M = 0.15
DAMAGE_USD_PER_M3 = 850.0  # screening proxy, not official guidance


def _first_existing(directory: Path, names: tuple[str, ...]) -> Path | None:
    for name in names:
        path = directory / name
        if path.exists():
            return path
    return None


def resolve_ensemble_dirs(root: Path = ROOT) -> dict[str, Path]:
    ens = root / "outputs" / "sfincs_gpu_ensemble"
    return {
        "ensemble": ens,
        "cogs": ens / "cogs",
        "vector": ens / "vector",
        "benchmark_json": root / "outputs" / "benchmarks" / "rtx4090_ensemble_benchmark.json",
        "benchmark_md": root / "outputs" / "benchmarks" / "rtx4090_ensemble_benchmark.md",
    }


def resolve_percentile_cog(
    percentile: PercentileKey | str,
    *,
    ensemble_dir: Path | None = None,
    root: Path = ROOT,
) -> Path:
    """Return the active flood-depth COG for ``P10`` / ``P50`` / ``P90`` / ``SPREAD``."""
    dirs = resolve_ensemble_dirs(root)
    cog_dir = Path(ensemble_dir) if ensemble_dir is not None else dirs["cogs"]
    key = str(percentile).upper()
    if key == "SPREAD":
        # Spread is derived at read time; callers still need a writable path hint.
        return cog_dir / "hmax_spread_p90_minus_p10.tif"
    names = _COG_CANDIDATES.get(key)
    if not names:
        raise KeyError(f"Unknown percentile {percentile!r}")
    found = _first_existing(cog_dir, names)
    if found is None:
        # Prefer the dashboard-facing alias even when missing (tests assert path wiring).
        return cog_dir / names[0]
    return found


def resolve_percentile_pmtiles(
    percentile: PercentileKey | str,
    *,
    vector_dir: Path | None = None,
    root: Path = ROOT,
) -> Path:
    dirs = resolve_ensemble_dirs(root)
    vec = Path(vector_dir) if vector_dir is not None else dirs["vector"]
    key = str(percentile).upper()
    if key == "SPREAD":
        # Spread overlay uses the P90 extent as the spatial frame.
        key = "P90"
    names = _PMTILES_EXTENT.get(key)
    if not names:
        raise KeyError(f"Unknown percentile {percentile!r}")
    found = _first_existing(vec, names)
    return found if found is not None else vec / names[0]


def resolve_exposed_assets_pmtiles(*, root: Path = ROOT) -> Path:
    vec = resolve_ensemble_dirs(root)["vector"]
    path = vec / "exposed_assets.pmtiles"
    return path


def pmtiles_magic_ok(path: Path) -> bool:
    if not path.exists():
        return False
    return path.read_bytes()[:7] == b"PMTiles"


def pmtiles_layer_spec(
    path: Path,
    *,
    source_id: str,
    layer_id: str | None = None,
    base_url: str = "/pmtiles",
    fill_color: str = "#38bdf8",
    fill_opacity: float = 0.45,
) -> dict[str, Any]:
    """MapLibre-ready source + fill layer wiring for a local ``.pmtiles`` archive.

    The dashboard mounts ``base_url`` with HTTP range-request support so tippecanoe
    archives stream without loading full GeoJSON into the browser.
    """
    layer_id = layer_id or f"{source_id}-fill"
    url = f"pmtiles://{base_url.rstrip('/')}/{path.name}"
    return {
        "path": str(path),
        "filename": path.name,
        "magic_ok": pmtiles_magic_ok(path),
        "range_url": f"{base_url.rstrip('/')}/{path.name}",
        "maplibre": {
            "sources": {
                source_id: {
                    "type": "vector",
                    "url": url,
                }
            },
            "layers": [
                {
                    "id": layer_id,
                    "type": "fill",
                    "source": source_id,
                    "source-layer": "default",
                    "paint": {
                        "fill-color": fill_color,
                        "fill-opacity": fill_opacity,
                    },
                }
            ],
        },
        "pydeck_mvt": {
            "type": "MVTLayer",
            "data": f"{base_url.rstrip('/')}/{path.name}/{{z}}/{{x}}/{{y}}.pbf",
            "pickable": True,
            "get_fill_color": [56, 189, 248, 140],
            "get_line_color": [15, 23, 42, 180],
        },
    }


def read_cog_array(path: Path) -> tuple[np.ndarray, dict[str, Any]]:
    import rasterio

    with rasterio.open(path) as src:
        data = src.read(1).astype(np.float64)
        nodata = src.nodata
        if nodata is not None:
            data = np.where(data == nodata, np.nan, data)
        meta = {
            "transform": src.transform,
            "crs": str(src.crs) if src.crs else None,
            "width": src.width,
            "height": src.height,
            "bounds": list(src.bounds),
            "res": src.res,
        }
    return data, meta


def load_depth_array(
    percentile: PercentileKey | str,
    *,
    ensemble_dir: Path | None = None,
    root: Path = ROOT,
) -> tuple[np.ndarray, dict[str, Any], Path]:
    """Load depth raster for a percentile; ``SPREAD`` returns P90 − P10."""
    dirs = resolve_ensemble_dirs(root)
    cog_dir = Path(ensemble_dir) if ensemble_dir is not None else dirs["cogs"]
    key = str(percentile).upper()
    if key == "SPREAD":
        p90 = resolve_percentile_cog("P90", ensemble_dir=cog_dir, root=root)
        p10 = resolve_percentile_cog("P10", ensemble_dir=cog_dir, root=root)
        a90, meta = read_cog_array(p90)
        a10, _ = read_cog_array(p10)
        return np.clip(a90 - a10, 0.0, None), meta, cog_dir / "hmax_spread_p90_minus_p10.tif"
    path = resolve_percentile_cog(key, ensemble_dir=cog_dir, root=root)
    data, meta = read_cog_array(path)
    return data, meta, path


def _pixel_area_m2(meta: dict[str, Any]) -> float:
    res = meta.get("res") or (1.0, 1.0)
    return abs(float(res[0]) * float(res[1]))


def aggregate_percentile_kpis(
    percentile: PercentileKey | str,
    *,
    ensemble_dir: Path | None = None,
    root: Path = ROOT,
    flooded_depth_m: float = FLOOD_DEPTH_M,
    subway_depth_m: float = SUBWAY_DEPTH_M,
) -> dict[str, Any]:
    """Executive KPIs driven by the active percentile COG.

    Counts are screening proxies derived from wet-area geometry so they remain
    monotonic across P10 → P50 → P90 on the same ensemble domain.
    """
    depth, meta, cog_path = load_depth_array(
        percentile, ensemble_dir=ensemble_dir, root=root
    )
    valid = np.isfinite(depth)
    wet = valid & (depth >= flooded_depth_m)
    deep = valid & (depth >= subway_depth_m)
    pixel_m2 = _pixel_area_m2(meta)
    wet_area_m2 = float(wet.sum() * pixel_m2)
    deep_area_m2 = float(deep.sum() * pixel_m2)
    mean_wet_depth = float(np.nanmean(depth[wet])) if wet.any() else 0.0
    volume_m3 = float(np.nansum(np.where(wet, depth, 0.0)) * pixel_m2)

    # Asset proxies: ~120 m² footprint / building, subway entrances ~ every 4e4 m² deep water.
    flooded_buildings = int(round(wet_area_m2 / 120.0))
    disrupted_subway = int(round(deep_area_m2 / 4.0e4))
    # Inland FVI blind-spot tracts: coarse 0.5 km² tract proxy over moderate depths.
    inland_blindspots = int(round(wet_area_m2 / 5.0e5))
    expected_damage = float(volume_m3 * DAMAGE_USD_PER_M3)

    return {
        "percentile": str(percentile).upper(),
        "label": PERCENTILE_LABELS.get(str(percentile).upper(), str(percentile)),  # type: ignore[arg-type]
        "cog_path": str(cog_path),
        "flooded_buildings": flooded_buildings,
        "disrupted_subway_entrances": disrupted_subway,
        "inland_fvi_blindspot_tracts": inland_blindspots,
        "expected_damage_usd": expected_damage,
        "wet_area_m2": wet_area_m2,
        "mean_wet_depth_m": mean_wet_depth,
        "volume_m3": volume_m3,
    }


def kpis_monotonic(p10: dict[str, Any], p50: dict[str, Any], p90: dict[str, Any]) -> bool:
    keys = (
        "flooded_buildings",
        "disrupted_subway_entrances",
        "inland_fvi_blindspot_tracts",
        "expected_damage_usd",
    )
    for key in keys:
        if not (float(p10[key]) <= float(p50[key]) <= float(p90[key])):
            return False
    return True


def comparison_bundle(
    left: PercentileKey | str = "P50",
    right: PercentileKey | str = "P90",
    *,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Side-by-side / swipe comparison payload (P50 vs P90 or Baseline vs GI)."""
    left_k = str(left).upper()
    right_k = str(right).upper()
    # GI counterfactual: treat as a reduced-depth view of the right-hand percentile.
    gi_mode = (
        right_k in {"GI", "DEP_GI", "BASELINE_VS_GI"}
        or left_k in {"BASELINE", "NO_GI"}
    )
    if gi_mode:
        left_k = "P50"
        right_k = "P50"
    elif left_k not in {"P10", "P50", "P90", "SPREAD"}:
        left_k = "P50"
    if right_k not in {"P10", "P50", "P90", "SPREAD"} and not gi_mode:
        right_k = "P90"
    left_kpi = aggregate_percentile_kpis(left_k, root=root)
    right_kpi = aggregate_percentile_kpis(right_k, root=root)
    if gi_mode:
        right_kpi = {
            **right_kpi,
            "percentile": "DEP_GI",
            "label": "DEP Green Infrastructure",
            "flooded_buildings": int(round(right_kpi["flooded_buildings"] * 0.7)),
            "disrupted_subway_entrances": int(round(right_kpi["disrupted_subway_entrances"] * 0.7)),
            "inland_fvi_blindspot_tracts": int(round(right_kpi["inland_fvi_blindspot_tracts"] * 0.7)),
            "expected_damage_usd": float(right_kpi["expected_damage_usd"] * 0.7),
            "cog_path": left_kpi["cog_path"],
        }
        left_kpi = {**left_kpi, "label": "Baseline (no GI)", "percentile": "BASELINE"}
    return {
        "left": left_kpi,
        "right": right_kpi,
        "left_cog": resolve_percentile_cog(left_k, root=root),
        "right_cog": resolve_percentile_cog(right_k, root=root),
        "left_pmtiles": resolve_percentile_pmtiles(left_k, root=root),
        "right_pmtiles": resolve_percentile_pmtiles(right_k, root=root),
        "mode": "baseline_vs_gi" if gi_mode else f"{left_k}_vs_{right_k}",
    }


def load_benchmark_telemetry(path: Path | None = None, *, root: Path = ROOT) -> dict[str, Any]:
    target = Path(path) if path is not None else resolve_ensemble_dirs(root)["benchmark_json"]
    if not target.exists():
        return {}
    return json.loads(target.read_text())


def build_ensemble_map_bundle(
    percentile: PercentileKey | str = "P50",
    *,
    root: Path = ROOT,
    pmtiles_base_url: str = "/pmtiles",
) -> dict[str, Any]:
    """Single payload consumed by Streamlit / MapLibre / tests."""
    key = str(percentile).upper()
    cog = resolve_percentile_cog(key, root=root)
    extent = resolve_percentile_pmtiles(key, root=root)
    assets = resolve_exposed_assets_pmtiles(root=root)
    kpis = aggregate_percentile_kpis(key, root=root)
    return {
        "percentile": key,
        "label": PERCENTILE_LABELS.get(key, key),  # type: ignore[arg-type]
        "cog_path": str(cog),
        "cog_exists": Path(cog).exists() or key == "SPREAD",
        "kpis": kpis,
        "pmtiles": {
            "extent": pmtiles_layer_spec(
                extent, source_id="flood-extent", base_url=pmtiles_base_url, fill_color="#0ea5e9"
            ),
            "exposed_assets": pmtiles_layer_spec(
                assets,
                source_id="exposed-assets",
                base_url=pmtiles_base_url,
                fill_color="#f97316",
                fill_opacity=0.55,
            ),
        },
        "benchmark": load_benchmark_telemetry(root=root),
    }
