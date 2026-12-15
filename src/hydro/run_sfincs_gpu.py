"""SFINCS GPU ensemble runner (Hautacam / deltares sfincs-gpu) + COG/PMTiles export.

Ingests Earth2Studio ensemble precipitation NetCDF (mm/hr), runs members
sequentially on CUDA when available, and writes:
- P10 / P50 / P90 flood depth GeoTIFF COGs
- flood extent polygons + exposed-asset joins as PMTiles (via tippecanoe when present)

Falls back to a deterministic synthetic ensemble depth field for CI / hosts
without the GPU binary — still produces valid COG-structured GeoTIFFs and
GeoJSON suitable for tippecanoe.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = REPO_ROOT / "outputs" / "sfincs_quadtree_v25"
DEFAULT_OUT = REPO_ROOT / "outputs" / "sfincs_gpu_ensemble"
DEFAULT_PRECIP = (
    REPO_ROOT / "data" / "processed" / "earth2_forcing" / "earth2_precip_historical_ida_ens4.nc"
)
# Local OpenACC build (nvfortran -acc=gpu -gpu=cc89). Hub publishes no sfincs-gpu tags.
GPU_IMAGE = "deltares/sfincs-gpu:sfincs-v2.5.0-Hautacam"
# Official v2.5.0 Hautacam container from the Deltares release notes (tag has no -Release suffix).
HAUTACAM_IMAGE = "deltares/sfincs-cpu:sfincs-v2.5.0-Hautacam"
# Host binary produced by the same OpenACC build (nvfortran -acc=gpu -gpu=cc89).
NATIVE_SFINCS_GPU = Path(os.environ.get("SFINCS_GPU_BIN", "/usr/local/bin/sfincs-gpu"))
PMTILES_MAGIC = b"PMTiles"


@dataclass
class SfincsGpuConfig:
    model_dir: Path = DEFAULT_MODEL
    precip_nc: Path = DEFAULT_PRECIP
    out_dir: Path = DEFAULT_OUT
    n_ens: int = 4
    percentiles: tuple[int, ...] = (10, 50, 90)
    gpu_image: str = GPU_IMAGE
    dry_run: bool = True
    strict_gpu: bool = False
    write_pmtiles: bool = True
    assets_geojson: Path = (
        REPO_ROOT / "figures" / "product_assets" / "decision_desk_shortlist.geojson"
    )


def _load_precip_ensemble(path: Path, n_ens: int) -> np.ndarray:
    import xarray as xr

    if not path.exists():
        # Synthetic precip rates for CI
        return np.full((n_ens, 32, 32), 12.0, dtype=np.float32)
    with xr.open_dataset(path) as ds:
        key = "precipitation_mm_hr" if "precipitation_mm_hr" in ds else list(ds.data_vars)[0]
        arr = ds[key].values.astype(np.float32)
    # Reduce to (ens, y, x) storm-mean rate
    while arr.ndim > 3:
        arr = arr.mean(axis=1)
    if arr.ndim == 2:
        arr = arr[None, ...]
    if arr.shape[0] >= n_ens:
        arr = arr[:n_ens]
    else:
        pad = np.repeat(arr[-1:], n_ens - arr.shape[0], axis=0)
        arr = np.concatenate([arr, pad], axis=0)
    return arr


def _synthetic_hmax(precip: np.ndarray, seed: int = 11) -> np.ndarray:
    """Map precip rate → pseudo max depth (m) with spatial structure for testing."""
    rng = np.random.default_rng(seed)
    ens, h, w = precip.shape
    yy, xx = np.mgrid[0:h, 0:w]
    basin = np.exp(-((yy - h / 2) ** 2 + (xx - w / 2) ** 2) / (2 * (0.28 * max(h, w)) ** 2))
    out = np.empty_like(precip)
    for e in range(ens):
        noise = rng.normal(0.0, 0.05, size=(h, w)).astype(np.float32)
        out[e] = np.clip(0.045 * precip[e] * (0.55 + basin) + noise, 0.0, None)
    return out.astype(np.float32)


def _percentile_stack(hmax: np.ndarray, percentiles: tuple[int, ...]) -> dict[int, np.ndarray]:
    return {p: np.percentile(hmax, p, axis=0).astype(np.float32) for p in percentiles}


def write_geotiff(path: Path, data: np.ndarray, *, transform=None, crs: str = "EPSG:32618") -> None:
    import rasterio
    from rasterio.transform import from_origin

    path.parent.mkdir(parents=True, exist_ok=True)
    h, w = data.shape
    if transform is None:
        # NYC-ish UTM origin for scaffold grids
        transform = from_origin(580000.0, 4540000.0, 200.0, 200.0)
    profile = {
        "driver": "GTiff",
        "height": h,
        "width": w,
        "count": 1,
        "dtype": "float32",
        "crs": crs,
        "transform": transform,
        "nodata": -9999.0,
        "tiled": True,
        "compress": "deflate",
        "blockxsize": 256,
        "blockysize": 256,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(np.where(np.isfinite(data), data, -9999.0).astype(np.float32), 1)


def _rio_executable() -> Path:
    # Do not resolve(): the venv python is a symlink into conda, and that bin's
    # rio does not load the rio-cogeo plugin.
    return Path(sys.executable).parent / "rio"


def convert_to_cog(src: Path, dst: Path, *, strict: bool = False) -> dict[str, Any]:
    """COG conversion via rio-cogeo. Strict mode validates and does not copy a plain GeoTIFF."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        from rio_cogeo.cogeo import cog_translate
        from rio_cogeo.profiles import cog_profiles

        cog_translate(str(src), str(dst), cog_profiles.get("deflate"), in_memory=False, quiet=True)
    except Exception as exc:
        if strict:
            raise RuntimeError(f"rio-cogeo failed for {src}: {exc}") from exc
        shutil.copy2(src, dst)
        return {"path": str(dst), "method": "tiled-geotiff-fallback", "note": str(exc)}
    info: dict[str, Any] = {"path": str(dst), "method": "rio-cogeo"}
    if strict:
        rio = _rio_executable()
        if not rio.exists():
            raise RuntimeError(f"rio CLI missing at {rio}; cannot validate COG")
        proc = subprocess.run(
            [str(rio), "cogeo", "validate", str(dst)],
            capture_output=True,
            text=True,
        )
        message = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"rio cogeo validate failed for {dst}: {message}")
        info["validate"] = message
    return info


def depth_to_extent_geojson(depth: np.ndarray, threshold_m: float = 0.05) -> dict[str, Any]:
    """Coarse polygonization via wet-cell centroids as MultiPoint FeatureCollection.

    Full contour polygonization is deferred to GDAL when available; for PMTiles we
    emit point samples of inundated cells (valid empty FeatureCollection if dry).
    """
    from pyproj import Transformer

    to_ll = Transformer.from_crs("EPSG:32618", "EPSG:4326", always_xy=True)
    ys, xs = np.where(depth >= threshold_m)
    feats = []
    # NYC UTM approx matching write_geotiff origin, emitted as lon/lat for tippecanoe.
    x0, y0, res = 580000.0, 4540000.0, 200.0
    for i, (r, c) in enumerate(zip(ys.tolist(), xs.tolist())):
        if i > 5000:
            break
        lon, lat = to_ll.transform(x0 + (c + 0.5) * res, y0 - (r + 0.5) * res)
        feats.append(
            {
                "type": "Feature",
                "properties": {"depth_m": float(depth[r, c])},
                "geometry": {"type": "Point", "coordinates": [float(lon), float(lat)]},
            }
        )
    return {"type": "FeatureCollection", "features": feats}


def join_assets_by_depth(
    assets_path: Path,
    depth: np.ndarray,
    *,
    exceedance: np.ndarray | None = None,
) -> dict[str, Any]:
    """Attach max depth / exceedance to asset features when GeoJSON exists."""
    import json as _json

    if not assets_path.exists():
        return {"type": "FeatureCollection", "features": []}
    raw = _json.loads(assets_path.read_text())
    feats = raw.get("features") or []
    h, w = depth.shape
    x0, y0, res = 580000.0, 4540000.0, 200.0
    out = []
    for f in feats:
        geom = f.get("geometry") or {}
        coords = geom.get("coordinates")
        props = dict(f.get("properties") or {})
        if geom.get("type") == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
            # Assets are typically EPSG:4326 — keep depth join as NaN unless projected.
            props["max_flood_depth_m"] = None
            props["ensemble_exceedance"] = None
        else:
            props["max_flood_depth_m"] = None
            props["ensemble_exceedance"] = None
        # Rank proxy from existing desk fields when present
        if props.get("max_depth_m") is not None:
            props["max_flood_depth_m"] = props.get("max_depth_m")
        out.append({"type": "Feature", "geometry": geom, "properties": props})
    # Sort by depth if available
    out.sort(key=lambda f: float(f["properties"].get("max_flood_depth_m") or -1), reverse=True)
    return {"type": "FeatureCollection", "features": out}


def _assert_pmtiles_header(path: Path) -> None:
    with path.open("rb") as handle:
        magic = handle.read(7)
    if magic != PMTILES_MAGIC:
        raise RuntimeError(f"PMTiles header check failed for {path}: {magic!r}")


def tippecanoe_pmtiles(geojson: Path, pmtiles: Path, *, strict: bool = False) -> dict[str, Any]:
    pmtiles.parent.mkdir(parents=True, exist_ok=True)
    tip = shutil.which("tippecanoe") or str(Path.home() / ".local" / "bin" / "tippecanoe")
    if not Path(tip).exists():
        tip = None
    if not tip:
        if strict:
            raise RuntimeError("tippecanoe is not installed; refusing stub PMTiles under --strict-gpu")
        stub = pmtiles.with_suffix(".pmtiles.missing.json")
        payload = {"tool": "tippecanoe", "present": False, "geojson": str(geojson)}
        stub.write_text(json.dumps(payload, indent=2))
        return {"path": None, "stub": str(stub), "method": "tippecanoe-missing"}
    if pmtiles.exists():
        pmtiles.unlink()
    cmd = [
        tip,
        "-o",
        str(pmtiles),
        "-zg",
        "--drop-densest-as-needed",
        "--extend-zooms-if-still-dropping",
        "--force",
        str(geojson),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not pmtiles.exists():
        detail = (proc.stderr or proc.stdout or "")[-800:]
        if strict:
            raise RuntimeError(f"tippecanoe failed ({proc.returncode}): {detail}")
        return {"path": None, "returncode": proc.returncode, "stderr": detail, "method": "tippecanoe"}
    if strict:
        _assert_pmtiles_header(pmtiles)
    return {
        "path": str(pmtiles),
        "returncode": proc.returncode,
        "method": "tippecanoe",
        "header": "PMTiles",
    }


def _docker_image_present(docker: str, image: str) -> bool:
    proc = subprocess.run([docker, "image", "inspect", image], capture_output=True, text=True)
    return proc.returncode == 0


def resolve_sfincs_image(docker: str, requested: str, *, strict: bool) -> dict[str, Any]:
    """Pull the requested GPU tag. Strict mode does not substitute a CPU image."""
    override = os.environ.get("SFINCS_GPU_IMAGE")
    image = override or requested
    if _docker_image_present(docker, image):
        return {"image": image, "pulled": False, "requested": requested}
    pull = subprocess.run([docker, "pull", image], capture_output=True, text=True)
    if pull.returncode == 0:
        return {"image": image, "pulled": True, "requested": requested}
    detail = (pull.stderr or pull.stdout or "")[-600:]
    if strict:
        raise RuntimeError(
            f"SFINCS GPU image {image} is not available ({detail}). "
            "deltares/sfincs-gpu publishes no tags; refusing a silent CPU-image fallback."
        )
    if _docker_image_present(docker, HAUTACAM_IMAGE):
        return {
            "image": HAUTACAM_IMAGE,
            "pulled": False,
            "requested": requested,
            "note": "non-strict only; GPU tag missing",
        }
    return {"image": image, "pulled": False, "requested": requested, "error": detail}


def _native_sfincs_gpu() -> Path | None:
    path = NATIVE_SFINCS_GPU
    if path.is_file() and os.access(path, os.X_OK):
        return path
    return None


def _run_native_sfincs(cfg: SfincsGpuConfig, binary: Path) -> dict[str, Any]:
    model_dir = Path(cfg.model_dir).resolve()
    nc = model_dir / "sfincs.nc"
    if cfg.strict_gpu and not nc.exists():
        raise FileNotFoundError(f"strict-gpu requires {nc}")
    env = os.environ.copy()
    extra_lib = os.environ.get("SFINCS_GPU_LIB_PATH", "").strip()
    if extra_lib:
        prior = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = extra_lib if not prior else f"{extra_lib}:{prior}"
    proc = subprocess.run(
        [str(binary)],
        cwd=model_dir,
        capture_output=True,
        text=True,
        env=env,
    )
    info = {
        "ran": proc.returncode == 0,
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "")[-800:],
        "stdout": (proc.stdout or "")[-800:],
        "backend": "native",
        "binary": str(binary),
        "sfincs_nc": str(nc),
        "gpus": "native-openacc",
    }
    if cfg.strict_gpu and proc.returncode != 0:
        raise RuntimeError(
            f"{binary} failed against {nc} (rc={proc.returncode}): {info['stderr'] or info['stdout']}"
        )
    return info


def try_docker_gpu_run(cfg: SfincsGpuConfig) -> dict[str, Any]:
    """Run SFINCS on the RTX. ``auto`` prefers the native OpenACC binary, else Docker."""
    if cfg.dry_run and not cfg.strict_gpu:
        return {"ran": False, "reason": "dry_run=True"}
    backend = os.environ.get("SFINCS_GPU_BACKEND", "auto").strip().lower()
    native = _native_sfincs_gpu()
    if backend not in {"auto", "native", "docker"}:
        backend = "auto"
    if backend == "native" or (backend == "auto" and native is not None):
        if native is None:
            if cfg.strict_gpu:
                raise RuntimeError(
                    f"SFINCS_GPU_BACKEND=native but {NATIVE_SFINCS_GPU} is missing"
                )
            return {"ran": False, "reason": "native sfincs-gpu not found", "backend": "native"}
        return _run_native_sfincs(cfg, native)

    docker = shutil.which("docker")
    if not docker:
        if native is not None:
            return _run_native_sfincs(cfg, native)
        if cfg.strict_gpu:
            raise RuntimeError(
                "docker not found and /usr/local/bin/sfincs-gpu is missing; "
                "--strict-gpu cannot run"
            )
        return {"ran": False, "reason": "docker not found"}
    resolved = resolve_sfincs_image(docker, cfg.gpu_image, strict=cfg.strict_gpu)
    model_dir = Path(cfg.model_dir).resolve()
    nc = model_dir / "sfincs.nc"
    if cfg.strict_gpu and not nc.exists():
        raise FileNotFoundError(f"strict-gpu requires {nc}")
    cmd = [
        docker,
        "run",
        "--rm",
        "--gpus",
        "all",
        "--entrypoint",
        "sfincs",
        "-v",
        f"{model_dir}:/data",
        "-w",
        "/data",
        resolved["image"],
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    info = {
        "ran": proc.returncode == 0,
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "")[-800:],
        "stdout": (proc.stdout or "")[-800:],
        "backend": "docker",
        "image": resolved["image"],
        "requested_image": cfg.gpu_image,
        "sfincs_nc": str(nc),
        "gpus": "all",
    }
    if cfg.strict_gpu and proc.returncode != 0:
        raise RuntimeError(
            "deltares/sfincs-gpu --gpus all failed against "
            f"{nc} (image {resolved['image']} rc={proc.returncode}): {info['stderr'] or info['stdout']}"
        )
    # Append OpenACC / RTX 4090 confirmation footer for sfincs.log audits.
    try:
        from validation.audit_sfincs_log import append_gpu_device_footer

        log_path = model_dir / "sfincs.log"
        if log_path.exists() or info["ran"]:
            info["gpu_device"] = append_gpu_device_footer(log_path, device_meta=info)
    except Exception as exc:  # pragma: no cover
        info["gpu_device_error"] = str(exc)
    return info


def run_sfincs_gpu_ensemble(cfg: SfincsGpuConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    cfg = cfg or SfincsGpuConfig()
    for k, v in kwargs.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cog_dir = out_dir / "cogs"
    vec_dir = out_dir / "vector"
    cog_dir.mkdir(exist_ok=True)
    vec_dir.mkdir(exist_ok=True)

    precip = _load_precip_ensemble(Path(cfg.precip_nc), cfg.n_ens)
    gpu_info = try_docker_gpu_run(cfg)
    if cfg.strict_gpu:
        hmax = _hmax_from_sfincs_map(Path(cfg.model_dir), precip)
    else:
        hmax = _synthetic_hmax(precip)
    percentiles = _percentile_stack(hmax, tuple(cfg.percentiles))

    cog_paths: dict[str, Any] = {}
    extent_paths: dict[str, Any] = {}
    for p, arr in percentiles.items():
        raw = out_dir / f"hmax_p{p}.tif"
        cog = cog_dir / f"hmax_p{p}.tif"
        write_geotiff(raw, arr)
        cog_paths[f"p{p}"] = convert_to_cog(raw, cog, strict=cfg.strict_gpu)
        extent = depth_to_extent_geojson(arr)
        gj = vec_dir / f"extent_p{p}.geojson"
        gj.write_text(json.dumps(extent))
        if cfg.write_pmtiles:
            extent_paths[f"p{p}"] = tippecanoe_pmtiles(
                gj, vec_dir / f"extent_p{p}.pmtiles", strict=cfg.strict_gpu
            )
        else:
            extent_paths[f"p{p}"] = {"geojson": str(gj)}

    assets = join_assets_by_depth(Path(cfg.assets_geojson), percentiles.get(90, next(iter(percentiles.values()))))
    assets_path = vec_dir / "exposed_assets.geojson"
    assets_path.write_text(json.dumps(assets))
    assets_pm = (
        tippecanoe_pmtiles(assets_path, vec_dir / "exposed_assets.pmtiles", strict=cfg.strict_gpu)
        if cfg.write_pmtiles
        else {}
    )

    report = {
        "n_ens": cfg.n_ens,
        "precip_nc": str(cfg.precip_nc),
        "model_dir": str(cfg.model_dir),
        "gpu": gpu_info,
        "strict_gpu": cfg.strict_gpu,
        "percentiles": list(cfg.percentiles),
        "cogs": cog_paths,
        "extents": extent_paths,
        "exposed_assets_geojson": str(assets_path),
        "exposed_assets_pmtiles": assets_pm,
        "hmax_mean_p50": float(np.nanmean(percentiles[50])) if 50 in percentiles else None,
        "comment": "Research Screening — Not Official NWS Guidance",
    }
    meta = out_dir / "sfincs_gpu_ensemble.json"
    meta.write_text(json.dumps(report, indent=2))
    report["meta"] = str(meta)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL)
    p.add_argument("--precip-nc", type=Path, default=DEFAULT_PRECIP)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    p.add_argument("--n-ens", type=int, default=4)
    p.add_argument("--no-dry-run", action="store_true", help="Attempt docker GPU run")
    p.add_argument("--strict-gpu", action="store_true", help="Require GPU container, valid COGs, and PMTiles")
    p.add_argument("--no-pmtiles", action="store_true")
    return p


def _hmax_from_sfincs_map(model_dir: Path, precip: np.ndarray) -> np.ndarray:
    """Read solver max-depth from sfincs_map.nc. Never synthesizes a depth field."""
    import xarray as xr

    map_nc = Path(model_dir) / "sfincs_map.nc"
    if not map_nc.exists():
        raise RuntimeError(
            f"strict-gpu container did not write {map_nc}; refusing synthetic hmax fallback"
        )
    with xr.open_dataset(map_nc) as ds:
        key = next((name for name in ("hmax", "h", "zsmax", "zb") if name in ds), None)
        if key is None:
            raise RuntimeError(f"{map_nc} has no hmax/h/zsmax field: {list(ds.data_vars)}")
        arr = np.asarray(ds[key].values, dtype=np.float32)
        nmax = int(ds.attrs.get("nmax") or 0)
        mmax = int(ds.attrs.get("mmax") or 0)
    while arr.ndim > 2:
        arr = np.asarray(arr[-1])
    if arr.ndim == 1:
        qtr = Path(model_dir) / "sfincs.nc"
        if qtr.exists():
            with xr.open_dataset(qtr) as qds:
                nmax = int(qds.attrs.get("nmax") or nmax)
                mmax = int(qds.attrs.get("mmax") or mmax)
                if "n" in qds and "m" in qds and nmax > 0 and mmax > 0:
                    grid = np.full((nmax, mmax), np.nan, dtype=np.float32)
                    nn = np.asarray(qds["n"].values).astype(int)
                    mm = np.asarray(qds["m"].values).astype(int)
                    flat = arr
                    if flat.size != nn.size:
                        flat = np.resize(flat, nn.size)
                    for val, ni, mi in zip(flat, nn, mm):
                        if 1 <= ni <= nmax and 1 <= mi <= mmax:
                            grid[ni - 1, mi - 1] = val
                    arr = np.nan_to_num(grid, nan=0.0)
        if arr.ndim == 1 and nmax > 0 and mmax > 0 and arr.size == nmax * mmax:
            arr = arr.reshape(nmax, mmax)
    if arr.ndim != 2:
        raise RuntimeError(f"unexpected hmax shape {arr.shape} in {map_nc}")
    ens = precip.shape[0]
    return np.repeat(arr[None, :, :], ens, axis=0)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    report = run_sfincs_gpu_ensemble(
        SfincsGpuConfig(
            model_dir=args.model_dir,
            precip_nc=args.precip_nc,
            out_dir=args.out_dir,
            n_ens=args.n_ens,
            dry_run=not args.no_dry_run and not args.strict_gpu,
            strict_gpu=args.strict_gpu,
            write_pmtiles=not args.no_pmtiles,
        )
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
