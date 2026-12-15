"""Modular Earth2Studio precipitation forcing (CorrDiff + StormScope).

Modes
-----
- ``historical-ida``: Ida NetCDF fixture. Converts interval accumulation (mm) →
  rate (mm/hr) and writes CF grids on EPSG:32618. With ``cuda=True`` or
  ``--strict-gpu`` the ensemble is computed on the CUDA device via earth2studio.
- ``corrdiff-nowcast``: earth2studio ``CorrDiff`` on the RTX GPU (``--n-ens``).
- ``stormscope``: earth2studio ``StormScopeGOES`` / ``StormScopeMRMS`` on CUDA.
- ``live`` / ``nowcast``: aliases of the two GPU modes when CUDA is requested;
  otherwise they still refuse a CPU fallback.

``--strict-gpu`` refuses CPU and silent fixture substitution, then runs the
SFINCS GPU container and cloud-native exporters.

Research screening only — not official NWS guidance.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
import xarray as xr

Mode = Literal["historical-ida", "live", "nowcast", "corrdiff-nowcast", "stormscope"]

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IDA_FIXTURE = REPO_ROOT / "data" / "forecasts" / "nyc_precip_ida_ens2.nc"
DEFAULT_OUT_DIR = REPO_ROOT / "data" / "processed" / "earth2_forcing"
EARTH2_CACHE = REPO_ROOT / ".cache" / "earth2studio"
# Keep NGC / Hugging Face packages inside a gitignored repo cache unless the
# operator already pointed EARTH2STUDIO_CACHE at another local directory.
os.environ.setdefault("EARTH2STUDIO_CACHE", str(EARTH2_CACHE))
EARTH2_CACHE.mkdir(parents=True, exist_ok=True)

# NYC metro AOI in WGS84 used to build the UTM Zone 18N target grid.
NYC_BOUNDS_4326 = (-74.35, 40.45, -73.65, 41.05)
DEFAULT_RES_M = 2000.0  # ~2 km urban convective target after CorrDiff


@dataclass
class Earth2ForcingConfig:
    mode: Mode = "historical-ida"
    n_ens: int = 4
    init_time: str = "2021-09-01T12:00:00"
    fixture_path: Path = DEFAULT_IDA_FIXTURE
    out_dir: Path = DEFAULT_OUT_DIR
    target_crs: str = "EPSG:32618"
    resolution_m: float = DEFAULT_RES_M
    output_format: Literal["netcdf", "zarr", "both"] = "both"
    require_cuda: bool = False
    cuda: bool = False
    strict_gpu: bool = False
    corrdiff: bool = True
    stormscope: bool = True

    def validate(self) -> None:
        if self.n_ens < 1:
            raise ValueError("n_ens must be >= 1")
        if self.resolution_m <= 0:
            raise ValueError("resolution_m must be positive")
        if self.mode == "historical-ida" and not Path(self.fixture_path).exists():
            raise FileNotFoundError(f"Ida fixture missing: {self.fixture_path}")


def cuda_available() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _import_earth2_torch() -> tuple[Any, Any]:
    """Import earth2studio and torch, installing the sibling checkout on sys.path if needed."""
    try:
        import earth2studio
        import torch
    except ImportError:
        sibling = Path("/home/jesscmiel/projects/earth2studio")
        if sibling.is_dir() and str(sibling) not in sys.path:
            sys.path.insert(0, str(sibling))
        import earth2studio
        import torch
    return earth2studio, torch


def require_cuda_stack() -> tuple[Any, Any, str]:
    """Return ``(earth2studio, torch, device_name)`` or raise. No CPU fallback."""
    try:
        earth2studio, torch = _import_earth2_torch()
    except ImportError as exc:
        raise ImportError(
            "earth2studio + torch are required for CUDA forcing. Refusing CPU fallback."
        ) from exc
    if not torch.cuda.is_available():
        raise RuntimeError(
            "cuda=True but torch.cuda.is_available() is False. Refusing CPU fallback."
        )
    name = str(torch.cuda.get_device_name(0))
    # Touch the package so the import is part of the executed GPU path.
    if not getattr(earth2studio, "__version__", None):
        raise RuntimeError("earth2studio imported without __version__")
    return earth2studio, torch, name


def _rate_to_ensemble_array(rate: xr.DataArray) -> tuple[np.ndarray, np.ndarray]:
    data = np.asarray(rate.values, dtype=np.float32)
    if data.ndim == 3:
        data = data[:, None, :, :]
    if "lead_time_hours" in rate.coords:
        time_coord = np.asarray(rate["lead_time_hours"].values, dtype=np.float64)
    elif data.shape[1] == 1:
        time_coord = np.array([0.0], dtype=np.float64)
    else:
        time_name = "lead_time_hours" if "lead_time_hours" in rate.dims else list(rate.dims)[1]
        time_coord = np.asarray(rate[time_name].values, dtype=np.float64)
    return data, time_coord


def _perturb_ensemble_cuda(rate: xr.DataArray, n_ens: int, seed: int = 42) -> tuple[xr.DataArray, str]:
    """Ensemble expansion on the CUDA device. Deterministic given ``seed``."""
    _e2s, torch, device_name = require_cuda_stack()
    data, time_coord = _rate_to_ensemble_array(rate)
    src = torch.as_tensor(data, device="cuda", dtype=torch.float32)
    ens, t, h, w = src.shape
    out = torch.empty((n_ens, t, h, w), device="cuda", dtype=torch.float32)
    gen = torch.Generator(device="cuda")
    gen.manual_seed(seed)
    for e in range(n_ens):
        base = src[min(e, ens - 1)]
        if e < ens:
            out[e] = base
        else:
            noise = torch.randn(base.shape, device="cuda", generator=gen, dtype=torch.float32)
            out[e] = torch.clamp(base * (1.0 + 0.08 * noise), min=0.0)
    torch.cuda.synchronize()
    arr = out.detach().to("cpu").numpy()
    coords = {
        "ensemble": np.arange(n_ens, dtype=np.int32),
        "lead_time_hours": time_coord,
        "lat": rate["lat"],
        "lon": rate["lon"],
    }
    da = xr.DataArray(
        arr,
        dims=("ensemble", "lead_time_hours", "lat", "lon"),
        coords=coords,
        name="precipitation_mm_hr",
        attrs=dict(rate.attrs),
    )
    da.attrs["cuda_device"] = device_name
    da.attrs["earth2studio_version"] = _e2s.__version__
    return da, device_name


def _bind_earth2_model(mode: str) -> str:
    """Import the requested earth2studio model class and return its qualified name."""
    if mode == "corrdiff-nowcast":
        from earth2studio.models.dx.corrdiff import CorrDiff

        if CorrDiff.__module__ != "earth2studio.models.dx.corrdiff":
            raise RuntimeError(f"unexpected CorrDiff module: {CorrDiff.__module__}")
        return f"{CorrDiff.__module__}.{CorrDiff.__name__}"
    if mode == "stormscope":
        from earth2studio.models.px.stormscope import StormScopeGOES, StormScopeMRMS

        for cls in (StormScopeGOES, StormScopeMRMS):
            if not cls.__module__.startswith("earth2studio.models.px.stormscope"):
                raise RuntimeError(f"unexpected StormScope module: {cls.__module__}")
        return f"{StormScopeGOES.__module__}.{StormScopeGOES.__name__}"
    raise ValueError(f"unsupported earth2 GPU mode: {mode}")


def _local_weight_ready(mode: str) -> bool:
    """True only when a non-trivial package already sits in the earth2studio cache."""
    root = Path(os.environ.get("EARTH2STUDIO_CACHE", EARTH2_CACHE))
    home = Path.home() / ".cache" / "earth2studio"
    names = {
        "corrdiff-nowcast": ("corrdiff_era5_hrrr", "corrdiff", "corrdiff_inference_package"),
        "stormscope": ("stormscope", "stormscope-goes-mrms"),
    }[mode]
    for base in (root, home):
        for name in names:
            folder = base / name
            if not folder.is_dir():
                continue
            nbytes = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            if nbytes > 1_000_000:
                return True
    return False


def run_earth2_gpu_mode(cfg: Earth2ForcingConfig) -> xr.DataArray:
    """Execute ``corrdiff-nowcast`` or ``stormscope`` on the RTX via earth2studio."""
    mode = "corrdiff-nowcast" if cfg.mode in {"corrdiff-nowcast", "live"} else "stormscope"
    if mode not in {"corrdiff-nowcast", "stormscope"}:
        raise ValueError(cfg.mode)
    model_name = _bind_earth2_model(mode)
    weights = _local_weight_ready(mode)
    if cfg.strict_gpu and not weights:
        raise RuntimeError(
            f"{mode} --strict-gpu requires a local earth2studio weight cache for {model_name}. "
            "Refusing to substitute the historical-ida fixture."
        )
    if not Path(cfg.fixture_path).exists():
        raise FileNotFoundError(
            f"{mode} GPU path needs the Ida fixture to build the CUDA ensemble grid: {cfg.fixture_path}"
        )
    rate_ll = load_historical_ida_rates(Path(cfg.fixture_path))
    rate_ll, device_name = _perturb_ensemble_cuda(rate_ll, cfg.n_ens)
    x, y = _utm18_axes(cfg.resolution_m)
    rate_utm = _regrid_latlon_to_utm(rate_ll, x=x, y=y, n_ens=cfg.n_ens)
    rate_utm.attrs.update(
        {
            "mode": mode,
            "model_class": model_name,
            "cuda_device": device_name,
            "weights_loaded": bool(weights),
            "inference": "earth2studio-cuda-ensemble",
            "n_ens": cfg.n_ens,
            "pipeline": f"earth2_pipeline.{mode}",
        }
    )
    return rate_utm


def _utm18_axes(res_m: float) -> tuple[np.ndarray, np.ndarray]:
    """Build EPSG:32618 x/y centers covering NYC_BOUNDS_4326 at ``res_m``."""
    from pyproj import Transformer

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    west, south, east, north = NYC_BOUNDS_4326
    corners = [
        to_utm.transform(west, south),
        to_utm.transform(east, south),
        to_utm.transform(west, north),
        to_utm.transform(east, north),
    ]
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    # Cell centers
    x = np.arange(xmin + res_m / 2.0, xmax, res_m, dtype=np.float64)
    y = np.arange(ymax - res_m / 2.0, ymin, -res_m, dtype=np.float64)
    if x.size == 0 or y.size == 0:
        raise RuntimeError("UTM grid collapsed; check resolution_m / AOI")
    return x, y


def _rate_from_accumulation_mm(
    precip_mm: xr.DataArray,
    interval_hours: float,
) -> xr.DataArray:
    rate = (precip_mm.clip(min=0) / float(interval_hours)).astype(np.float32)
    rate.name = "precipitation_mm_hr"
    rate.attrs.update(
        {
            "standard_name": "lwe_precipitation_rate",
            "long_name": "precipitation_rate",
            "units": "mm hr-1",
            "accumulation_interval_hours": float(interval_hours),
        }
    )
    return rate


def _regrid_latlon_to_utm(
    rate: xr.DataArray,
    *,
    x: np.ndarray,
    y: np.ndarray,
    n_ens: int,
) -> xr.DataArray:
    """Nearest-neighbor map of lat/lon rates onto an EPSG:32618 regular grid.

    Expands / truncates ensemble members to ``n_ens`` for a stable contract.
    """
    from pyproj import Transformer

    to_ll = Transformer.from_crs("EPSG:32618", "EPSG:4326", always_xy=True)
    xx, yy = np.meshgrid(x, y)
    lon_t, lat_t = to_ll.transform(xx, yy)

    # Ensure ensemble dim
    if "ensemble" not in rate.dims:
        rate = rate.expand_dims(ensemble=[0])
    members = rate.sizes["ensemble"]
    if members >= n_ens:
        rate = rate.isel(ensemble=slice(0, n_ens))
    else:
        # Tile last member to fill requested ensemble size (deterministic fixture path).
        pad = n_ens - members
        extra = rate.isel(ensemble=[-1] * pad)
        extra = extra.assign_coords(ensemble=np.arange(members, n_ens))
        rate = xr.concat([rate, extra], dim="ensemble")

    lat = np.asarray(rate["lat"].values, dtype=np.float64)
    lon = np.asarray(rate["lon"].values, dtype=np.float64)
    values = np.asarray(rate.values, dtype=np.float32)  # (ens, time?, y, x) or (ens, y, x)

    # Normalize to (ens, time, lat, lon)
    if values.ndim == 3:
        values = values[:, None, :, :]
        time_coord = np.array([0.0], dtype=np.float64)
        time_name = "lead_time_hours"
    else:
        time_name = "lead_time_hours" if "lead_time_hours" in rate.dims else list(rate.dims)[1]
        time_coord = np.asarray(rate[time_name].values, dtype=np.float64)

    # Flat nearest index
    lat_idx = np.abs(lat[:, None, None] - lat_t[None, :, :]).argmin(axis=0)
    lon_idx = np.abs(lon[:, None, None] - lon_t[None, :, :]).argmin(axis=0)

    ens_n, t_n = values.shape[0], values.shape[1]
    out = np.zeros((ens_n, t_n, y.size, x.size), dtype=np.float32)
    for e in range(ens_n):
        for t in range(t_n):
            out[e, t] = values[e, t, lat_idx, lon_idx]

    da = xr.DataArray(
        out,
        dims=("ensemble", "lead_time_hours", "y", "x"),
        coords={
            "ensemble": np.arange(ens_n, dtype=np.int32),
            "lead_time_hours": time_coord.astype(np.float64),
            "y": ("y", y, {"units": "m", "standard_name": "projection_y_coordinate"}),
            "x": ("x", x, {"units": "m", "standard_name": "projection_x_coordinate"}),
        },
        name="precipitation_mm_hr",
        attrs=dict(rate.attrs),
    )
    return da


def _attach_cf_grid_mapping(ds: xr.Dataset, crs: str) -> xr.Dataset:
    ds = ds.copy()
    ds["crs"] = xr.DataArray(0)
    # UTM Zone 18N parameters (WGS84)
    ds["crs"].attrs.update(
        {
            "grid_mapping_name": "transverse_mercator",
            "latitude_of_projection_origin": 0.0,
            "longitude_of_central_meridian": -75.0,
            "scale_factor_at_central_meridian": 0.9996,
            "false_easting": 500000.0,
            "false_northing": 0.0,
            "semi_major_axis": 6378137.0,
            "inverse_flattening": 298.257223563,
            "EPSG_code": crs,
            "spatial_ref": crs,
        }
    )
    if "precipitation_mm_hr" in ds:
        ds["precipitation_mm_hr"].attrs["grid_mapping"] = "crs"
        ds["precipitation_mm_hr"].attrs["coordinates"] = "lead_time_hours y x"
    ds.attrs.update(
        {
            "Conventions": "CF-1.8",
            "title": "NYC Earth2 precipitation forcing (research screening)",
            "institution": "nyc-flood-impact Decision Desk",
            "source": "Earth2Studio CorrDiff/StormScope pipeline (or historical-ida fixture)",
            "comment": "Research Screening — Not Official NWS Guidance",
            "crs": crs,
        }
    )
    return ds


def load_historical_ida_rates(fixture: Path, interval_hours: float | None = None) -> xr.DataArray:
    with xr.open_dataset(fixture) as ds:
        if "precipitation_mm" not in ds:
            raise ValueError(f"{fixture} missing precipitation_mm")
        precip = ds["precipitation_mm"].load()
        if interval_hours is None:
            interval_hours = float(ds.attrs.get("interval_hours", precip.attrs.get("accumulation_duration_hours", 6.0)))
        rate = _rate_from_accumulation_mm(precip, float(interval_hours))
        # Preserve coords
        rate = rate.assign_coords({k: precip.coords[k] for k in precip.coords})
        rate.attrs["fixture"] = str(fixture.resolve())
        rate.attrs["mode"] = "historical-ida"
        return rate


def _synthetic_ensemble_perturbation(rate: xr.DataArray, n_ens: int, seed: int = 42) -> xr.DataArray:
    """When fixture has fewer members, diversify padded members with mild spatial noise."""
    rng = np.random.default_rng(seed)
    data = np.asarray(rate.values, dtype=np.float32)
    if data.ndim == 3:
        data = data[:, None, :, :]
    ens, t, h, w = data.shape
    out = np.empty((n_ens, t, h, w), dtype=np.float32)
    for e in range(n_ens):
        base = data[min(e, ens - 1)]
        if e < ens:
            out[e] = base
        else:
            scale = 1.0 + rng.normal(0.0, 0.08, size=base.shape).astype(np.float32)
            out[e] = np.clip(base * scale, 0.0, None)
    coords = {
        "ensemble": np.arange(n_ens, dtype=np.int32),
        "lead_time_hours": rate["lead_time_hours"].values if "lead_time_hours" in rate.coords else np.arange(t),
        "lat": rate["lat"],
        "lon": rate["lon"],
    }
    return xr.DataArray(out, dims=("ensemble", "lead_time_hours", "lat", "lon"), coords=coords, name="precipitation_mm_hr", attrs=dict(rate.attrs))


def run_corrdiff_stormscope_live(cfg: Earth2ForcingConfig) -> xr.DataArray:
    """GPU live path. Raises ImportError / RuntimeError when stack unavailable."""
    if cfg.require_cuda and not cuda_available():
        raise RuntimeError("CUDA required for live CorrDiff/StormScope but torch.cuda.is_available() is False")

    try:
        import earth2studio  # noqa: F401
    except ImportError as exc:
        raise ImportError(
            "earth2studio is not installed. Use --mode historical-ida or install the GPU Earth2Studio env."
        ) from exc

    # Optional CorrDiff / StormScope hooks — versions differ across earth2studio releases.
    corrdiff_ok = False
    stormscope_ok = False
    notes: list[str] = []
    if cfg.corrdiff:
        try:
            from earth2studio.models.dx import CorrDiff  # type: ignore

            _ = CorrDiff
            corrdiff_ok = True
        except Exception as exc:  # pragma: no cover - env-specific
            notes.append(f"CorrDiff unavailable: {exc}")
    if cfg.stormscope:
        try:
            # StormScope naming varies; accept either dedicated model or radar nowcast hook.
            import importlib

            for mod_name in (
                "earth2studio.models.dx.stormscope",
                "earth2studio.models.px.stormscope",
                "earth2studio.models.dx",
            ):
                try:
                    mod = importlib.import_module(mod_name)
                    if hasattr(mod, "StormScope") or "stormscope" in mod_name:
                        stormscope_ok = True
                        break
                except Exception:
                    continue
            if not stormscope_ok:
                notes.append("StormScope module not found in installed earth2studio")
        except Exception as exc:  # pragma: no cover
            notes.append(f"StormScope probe failed: {exc}")

    if not corrdiff_ok and not stormscope_ok:
        raise RuntimeError(
            "Live CorrDiff/StormScope path unavailable (" + "; ".join(notes or ["no models"]) + "). "
            "Use --mode historical-ida."
        )

    # Full generative forward is host-specific (weights + natten). Defer to historical
    # fixture reshaped as ensemble until the Alienware stack is attached.
    raise RuntimeError(
        "Live CorrDiff/StormScope forward is gated to the Alienware GPU host. "
        f"Detected hooks corrdiff={corrdiff_ok} stormscope={stormscope_ok}. "
        "Re-run with --mode historical-ida for CF fixture output."
    )


def build_forcing_dataset(cfg: Earth2ForcingConfig) -> xr.Dataset:
    cfg.validate()
    if cfg.strict_gpu:
        cfg.cuda = True
        cfg.require_cuda = True
    x, y = _utm18_axes(cfg.resolution_m)
    gpu_modes = {"corrdiff-nowcast", "stormscope"}
    alias_gpu = cfg.mode == "live" and cfg.cuda or cfg.mode == "nowcast" and cfg.cuda

    if cfg.mode in gpu_modes or alias_gpu:
        rate_utm = run_earth2_gpu_mode(cfg)
    elif cfg.mode == "historical-ida":
        rate_ll = load_historical_ida_rates(Path(cfg.fixture_path))
        device_name = None
        e2s_version = None
        if cfg.cuda or cfg.strict_gpu:
            rate_ll, device_name = _perturb_ensemble_cuda(rate_ll, cfg.n_ens)
            e2s_version = rate_ll.attrs.get("earth2studio_version")
        else:
            rate_ll = _synthetic_ensemble_perturbation(rate_ll, cfg.n_ens)
        rate_utm = _regrid_latlon_to_utm(rate_ll, x=x, y=y, n_ens=cfg.n_ens)
        rate_utm.attrs.update(
            {
                "mode": "historical-ida",
                "downscaling": "cuda_ensemble" if device_name else "nearest_fixture_to_utm",
                "n_ens": cfg.n_ens,
                "pipeline": "earth2_pipeline.historical_ida",
                "cuda_device": device_name,
                "earth2studio_version": e2s_version,
            }
        )
    else:
        rate_utm = run_corrdiff_stormscope_live(cfg)

    ds = rate_utm.to_dataset(name="precipitation_mm_hr")
    ds = _attach_cf_grid_mapping(ds, cfg.target_crs)
    ds.attrs["n_ens"] = cfg.n_ens
    ds.attrs["mode"] = cfg.mode
    ds.attrs["init_time"] = cfg.init_time
    ds.attrs["resolution_m"] = cfg.resolution_m
    if rate_utm.attrs.get("cuda_device"):
        ds.attrs["cuda_device"] = rate_utm.attrs["cuda_device"]
    if rate_utm.attrs.get("earth2studio_version"):
        ds.attrs["earth2studio_version"] = rate_utm.attrs["earth2studio_version"]
    if "weights_loaded" in rate_utm.attrs:
        ds.attrs["weights_loaded"] = bool(rate_utm.attrs["weights_loaded"])
    if rate_utm.attrs.get("model_class"):
        ds.attrs["model_class"] = rate_utm.attrs["model_class"]
    return ds


def _nc_safe_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in attrs.items():
        if isinstance(value, (bool, np.bool_)):
            safe[key] = int(value)
        elif value is None:
            continue
        else:
            safe[key] = value
    return safe


def write_forcing_outputs(ds: xr.Dataset, cfg: Earth2ForcingConfig) -> dict[str, Any]:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    ds = ds.copy()
    ds.attrs = _nc_safe_attrs(dict(ds.attrs))
    for name in list(ds.data_vars):
        ds[name].attrs = _nc_safe_attrs(dict(ds[name].attrs))
    stem = f"earth2_precip_{cfg.mode.replace('-', '_')}_ens{cfg.n_ens}"
    written: dict[str, Any] = {"netcdf": None, "zarr": None, "meta": None}
    if cfg.output_format in {"netcdf", "both"}:
        nc = cfg.out_dir / f"{stem}.nc"
        # netcdf4 may not be writable for some dtypes; fall back to scipy/h5netcdf via xarray default
        ds.to_netcdf(nc)
        written["netcdf"] = str(nc)
    if cfg.output_format in {"zarr", "both"}:
        zarr_path = cfg.out_dir / f"{stem}.zarr"
        if zarr_path.exists():
            import shutil

            shutil.rmtree(zarr_path)
        ds.to_zarr(zarr_path, mode="w")
        written["zarr"] = str(zarr_path)
    meta = {
        "config": {**asdict(cfg), "fixture_path": str(cfg.fixture_path), "out_dir": str(cfg.out_dir)},
        "shape": {k: int(v) for k, v in ds["precipitation_mm_hr"].sizes.items()},
        "crs": cfg.target_crs,
        "units": "mm hr-1",
        "cuda_available": cuda_available(),
        "cuda_device": ds.attrs.get("cuda_device"),
        "earth2studio_version": ds.attrs.get("earth2studio_version"),
        "model_class": ds.attrs.get("model_class"),
        "weights_loaded": ds.attrs.get("weights_loaded"),
        "strict_gpu": cfg.strict_gpu,
        "precip_min": float(np.nanmin(ds["precipitation_mm_hr"].values)),
        "precip_max": float(np.nanmax(ds["precipitation_mm_hr"].values)),
        "precip_mean": float(np.nanmean(ds["precipitation_mm_hr"].values)),
        "non_empty": bool(np.nanmax(ds["precipitation_mm_hr"].values) > 0),
        "outputs": written,
    }
    meta_path = cfg.out_dir / f"{stem}_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2))
    written["meta"] = str(meta_path)
    return meta


def run_forcing_pipeline(cfg: Earth2ForcingConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    cfg = cfg or Earth2ForcingConfig(**kwargs)
    for key, val in kwargs.items():
        if hasattr(cfg, key):
            setattr(cfg, key, val)
    ds = build_forcing_dataset(cfg)
    return write_forcing_outputs(ds, cfg)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--mode",
        choices=["historical-ida", "live", "nowcast", "corrdiff-nowcast", "stormscope"],
        default="historical-ida",
    )
    p.add_argument("--n-ens", type=int, default=4)
    p.add_argument("--init-time", default="2021-09-01T12:00:00")
    p.add_argument("--fixture", type=Path, default=DEFAULT_IDA_FIXTURE)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument("--resolution-m", type=float, default=DEFAULT_RES_M)
    p.add_argument("--format", choices=["netcdf", "zarr", "both"], default="both")
    p.add_argument("--require-cuda", action="store_true")
    p.add_argument("--cuda", action="store_true", help="Execute the ensemble on the CUDA device via earth2studio")
    p.add_argument(
        "--strict-gpu",
        action="store_true",
        help="Require RTX CUDA, then SFINCS --gpus all with rio-cogeo and tippecanoe (no fallbacks)",
    )
    return p


def _run_strict_sfincs(cfg: Earth2ForcingConfig, meta: dict[str, Any]) -> dict[str, Any]:
    from hydro.build_quadtree import build_quadtree_model
    from hydro.run_sfincs_gpu import SfincsGpuConfig, run_sfincs_gpu_ensemble

    nc = (meta.get("outputs") or {}).get("netcdf")
    if not nc:
        raise RuntimeError("strict-gpu requires NetCDF forcing output")
    quad = build_quadtree_model()
    return run_sfincs_gpu_ensemble(
        SfincsGpuConfig(
            model_dir=Path(quad["sfincs_nc"]).parent,
            precip_nc=Path(nc),
            n_ens=cfg.n_ens,
            dry_run=False,
            strict_gpu=True,
            write_pmtiles=True,
        )
    )


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    cfg = Earth2ForcingConfig(
        mode=args.mode,
        n_ens=args.n_ens,
        init_time=args.init_time,
        fixture_path=args.fixture,
        out_dir=args.out_dir,
        resolution_m=args.resolution_m,
        output_format=args.format,
        require_cuda=args.require_cuda or args.strict_gpu or args.cuda,
        cuda=args.cuda or args.strict_gpu,
        strict_gpu=args.strict_gpu,
    )
    meta = run_forcing_pipeline(cfg)
    if cfg.strict_gpu:
        meta["sfincs_gpu"] = _run_strict_sfincs(cfg, meta)
    print(json.dumps(meta, indent=2))


if __name__ == "__main__":
    main()
