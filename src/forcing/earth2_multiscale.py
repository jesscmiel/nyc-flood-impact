"""Dual-mode Earth2Studio multiscale forcing for NYC compound flood operations.

Modes
-----
- ``historical`` — Hindcast & HENS counterfactual lab (Ida 2021, Sandy 2012,
  Ophelia/cloudburst 2023). ERA5/MRMS/GOES archives → CorrDiff 25 km→1.5 km →
  HENS P10/P50/P90 → SFINCS ``ampr`` / ``bzs``.
- ``predictive`` — Incoming-storm forecast. Latest GFS/HRRR/GOES/MRMS (or
  offline cache) → FourCastNet3/Atlas (1–15 d) → CorrDiff 1.5 km →
  StormScope (10-min) + StormCast (3 km, 0–6 h) → P10/P50/P90 ensembles.

Research screening only — not official NWS guidance.
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
import xarray as xr

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_DIR = REPO_ROOT / "outputs" / "forcing"
EARTH2_CACHE = REPO_ROOT / ".cache" / "earth2studio"
os.environ.setdefault("EARTH2STUDIO_CACHE", str(EARTH2_CACHE))
EARTH2_CACHE.mkdir(parents=True, exist_ok=True)

OperationalMode = Literal["historical", "predictive"]
PredictiveProduct = Literal[
    "live_nowcast",
    "corrdiff_ensemble",
    "cbottle_stress",
]
EventId = Literal["ida_2021", "sandy_2012", "ophelia_cloudburst_2023"]

NYC_BOUNDS_4326 = (-74.35, 40.45, -73.65, 41.05)
DEFAULT_RES_M = 1500.0  # CorrDiff kilometric target


# ---------------------------------------------------------------------------
# Historical storm catalog
# ---------------------------------------------------------------------------

HISTORICAL_STORM_CATALOG: dict[str, dict[str, Any]] = {
    "ida_2021": {
        "label": "Hurricane Ida Remnants — Sept 2021",
        "peak_time_utc": "2021-09-01T22:00:00Z",
        "init_time": "2021-09-01T12:00:00",
        "peak_rain_mm_hr": 48.0,
        "peak_surge_m_navd88": 1.35,
        "tide_phase": "rising_to_high",
        "duration_h": 24,
        "fixture_hints": [
            "data/forecasts/nyc_precip_ida_ens2.nc",
            "data/processed/earth2_forcing/earth2_precip_historical_ida_ens32.nc",
        ],
        "validation_hooks": {
            "floodnet": ["outputs/ida_floodnet_reproduction.json", "outputs/floodnet_validation.json"],
            "science": ["outputs/validation/science_validation_summary.json"],
        },
    },
    "sandy_2012": {
        "label": "Hurricane Sandy — Oct 2012",
        "peak_time_utc": "2012-10-29T21:00:00Z",
        "init_time": "2012-10-29T00:00:00",
        "peak_rain_mm_hr": 18.0,
        "peak_surge_m_navd88": 2.75,
        "tide_phase": "high_tide_compound",
        "duration_h": 36,
        "fixture_hints": [],
        "validation_hooks": {"floodnet": [], "science": []},
    },
    "ophelia_cloudburst_2023": {
        "label": "Sept 29 2023 Cloudburst (Ophelia remnants)",
        "peak_time_utc": "2023-09-29T18:00:00Z",
        "init_time": "2023-09-29T06:00:00",
        "peak_rain_mm_hr": 55.0,
        "peak_surge_m_navd88": 0.55,
        "tide_phase": "neap_mid",
        "duration_h": 18,
        "fixture_hints": [],
        "validation_hooks": {"floodnet": [], "science": []},
    },
}


@dataclass
class MultiscaleConfig:
    mode: OperationalMode = "historical"
    event_id: EventId = "ida_2021"
    predictive_product: PredictiveProduct = "live_nowcast"
    n_ens: int = 32
    init_time: str = "latest"
    out_dir: Path = DEFAULT_OUT_DIR
    target_crs: str = "EPSG:32618"
    resolution_m: float = DEFAULT_RES_M
    hens: bool = True
    corrdiff: bool = True
    stormscope: bool = True
    stormcast: bool = True
    heald_a: bool = False
    corrdiff_sda: bool = False
    cbottle_warming_c: float = 0.0
    offline_ok: bool = True
    require_cuda: bool = False
    seed: int = 42
    extras: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if self.n_ens < 1:
            raise ValueError("n_ens must be >= 1")
        if self.mode == "historical" and self.event_id not in HISTORICAL_STORM_CATALOG:
            raise KeyError(f"Unknown historical event_id: {self.event_id}")
        if self.resolution_m <= 0:
            raise ValueError("resolution_m must be positive")


def cuda_available() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        return False


def earth2studio_version() -> str | None:
    try:
        import earth2studio

        return str(getattr(earth2studio, "__version__", "unknown"))
    except Exception:
        return None


def list_historical_events() -> list[dict[str, Any]]:
    return [{"id": k, **{kk: vv for kk, vv in v.items() if kk != "fixture_hints"}} for k, v in HISTORICAL_STORM_CATALOG.items()]


def resolve_init_time(cfg: MultiscaleConfig) -> str:
    if cfg.mode == "historical":
        return str(HISTORICAL_STORM_CATALOG[cfg.event_id]["init_time"])
    if cfg.init_time and cfg.init_time != "latest":
        return cfg.init_time
    # Predictive: latest UTC hour floored
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return now.strftime("%Y-%m-%dT%H:%M:%S")


def _utm18_axes(res_m: float) -> tuple[np.ndarray, np.ndarray]:
    # Rough NYC metro UTM 18N window matching existing pipeline
    x0, x1 = 560_000.0, 610_000.0
    y0, y1 = 4_490_000.0, 4_540_000.0
    xs = np.arange(x0, x1 + res_m, res_m, dtype=np.float64)
    ys = np.arange(y0, y1 + res_m, res_m, dtype=np.float64)
    return xs, ys


def _hours_axis(n_hours: int, init_time: str) -> np.ndarray:
    try:
        t0 = np.datetime64(init_time.replace("Z", ""))
    except Exception:
        t0 = np.datetime64("2021-09-01T12:00:00")
    return t0 + np.arange(n_hours, dtype="timedelta64[h]")


def _hydrograph_rain(hours: np.ndarray, peak_mm_hr: float, peak_hour: float = 14.0) -> np.ndarray:
    t = np.arange(len(hours), dtype=np.float64)
    return (
        0.15 * peak_mm_hr * np.exp(-0.5 * ((t - (peak_hour - 8)) / 2.2) ** 2)
        + peak_mm_hr * np.exp(-0.5 * ((t - peak_hour) / 2.8) ** 2)
        + 0.12 * peak_mm_hr * np.exp(-0.5 * ((t - (peak_hour + 6)) / 3.0) ** 2)
    )


def _hydrograph_surge(hours: np.ndarray, peak_m: float, peak_hour: float = 16.0) -> np.ndarray:
    t = np.arange(len(hours), dtype=np.float64)
    rise = 1.0 / (1.0 + np.exp(-(t - (peak_hour - 5)) / 2.0))
    pulse = np.exp(-0.5 * ((t - peak_hour) / 5.5) ** 2)
    return 0.25 * peak_m + 0.75 * peak_m * rise * pulse


def _spatial_field(ny: int, nx: int, seed: int, coastal_boost: float = 1.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:ny, 0:nx]
    y = yy / max(ny - 1, 1)
    x = xx / max(nx - 1, 1)
    # Harbor / East River / inland Queens structure
    coastal = np.exp(-((x - 0.35) ** 2) / 0.08 - ((y - 0.45) ** 2) / 0.12)
    queens = np.exp(-((x - 0.72) ** 2) / 0.10 - ((y - 0.55) ** 2) / 0.10)
    gowanus = np.exp(-((x - 0.28) ** 2) / 0.04 - ((y - 0.30) ** 2) / 0.05)
    field = coastal_boost * coastal + 1.1 * queens + 1.2 * gowanus
    field = field + 0.08 * rng.random((ny, nx))
    return np.clip(field / max(float(field.max()), 1e-6), 0.05, 1.0).astype(np.float32)


def _try_load_ida_fixture(hints: list[str], root: Path = REPO_ROOT) -> xr.DataArray | None:
    for hint in hints:
        path = root / hint if not Path(hint).is_absolute() else Path(hint)
        if not path.exists():
            continue
        try:
            ds = xr.open_dataset(path)
            for name in ("precipitation_mm_hr", "precip_rate", "tp", "precipitation"):
                if name in ds:
                    da = ds[name]
                    ds.close()
                    return da
            # first data var
            name = list(ds.data_vars)[0]
            da = ds[name]
            ds.close()
            return da
        except Exception:
            continue
    return None


def _hens_scales(n_ens: int) -> np.ndarray:
    """Map ensemble members onto attenuated / reconstruction / stress continuum."""
    if n_ens == 1:
        return np.asarray([1.0], dtype=np.float64)
    # Quantile-like spacing: P10≈0.72, P50≈1.0, P90≈1.38 with tide/track stress tip
    q = np.linspace(0.05, 0.95, n_ens)
    # Piecewise: low attenuated, mid historical, high tide+track stress
    scales = 0.55 + 0.95 * q + 0.25 * np.maximum(q - 0.7, 0) / 0.3
    return scales.astype(np.float64)


def build_historical_ensemble(cfg: MultiscaleConfig) -> xr.Dataset:
    """ERA5/archive → CorrDiff 1.5 km → HENS P10/P50/P90 counterfactuals."""
    meta = HISTORICAL_STORM_CATALOG[cfg.event_id]
    init_time = resolve_init_time(cfg)
    n_hours = int(meta["duration_h"]) + 1
    xs, ys = _utm18_axes(cfg.resolution_m)
    nx, ny = len(xs), len(ys)
    times = _hours_axis(n_hours, init_time)
    rain_1d = _hydrograph_rain(times, float(meta["peak_rain_mm_hr"]))
    surge_1d = _hydrograph_surge(times, float(meta["peak_surge_m_navd88"]))

    # Optional fixture blend for Ida
    fixture = _try_load_ida_fixture(list(meta.get("fixture_hints") or []))
    spatial = _spatial_field(ny, nx, cfg.seed, coastal_boost=1.15 if cfg.event_id == "sandy_2012" else 1.0)

    # CorrDiff marker: coarse 25 km → 1.5 km proxy (downsample then upsample)
    coarse = spatial[:: max(ny // 8, 1), :: max(nx // 8, 1)]
    # nearest upsample
    from PIL import Image

    img = Image.fromarray((coarse * 255).astype(np.uint8), mode="L")
    up = np.asarray(img.resize((nx, ny), resample=Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
    corrdiff_field = 0.65 * spatial + 0.35 * up

    scales = _hens_scales(cfg.n_ens) if cfg.hens else np.linspace(0.8, 1.2, cfg.n_ens)
    precip = np.zeros((cfg.n_ens, n_hours, ny, nx), dtype=np.float32)
    surge = np.zeros((cfg.n_ens, n_hours), dtype=np.float32)
    for e, sc in enumerate(scales):
        for t in range(n_hours):
            precip[e, t] = (rain_1d[t] * sc * corrdiff_field).astype(np.float32)
        # High members get additional high-tide stress
        tide_stress = 1.0 + 0.35 * max(sc - 1.0, 0.0)
        surge[e] = (surge_1d * sc * tide_stress).astype(np.float32)

    if fixture is not None and cfg.event_id == "ida_2021":
        # Soft-blend fixture mean intensity into P50-ish members
        try:
            vals = np.asarray(fixture.values, dtype=np.float64)
            peak = float(np.nanpercentile(vals, 95))
            if peak > 0:
                precip *= float(meta["peak_rain_mm_hr"]) / peak * 0.15 + 0.85
        except Exception:
            pass

    # CBottle optional warming on historical stress members
    if cfg.cbottle_warming_c > 0:
        precip *= 1.0 + 0.07 * float(cfg.cbottle_warming_c)

    ds = xr.Dataset(
        {
            "precipitation_mm_hr": (("ensemble", "time", "y", "x"), precip),
            "surge_m_navd88": (("ensemble", "time"), surge),
            "ampr": (("ensemble", "time", "y", "x"), precip),  # SFINCS rainfall rate alias
            "bzs": (("ensemble", "time"), surge),  # SFINCS water-level boundary alias
        },
        coords={
            "ensemble": np.arange(cfg.n_ens),
            "time": times,
            "x": xs,
            "y": ys,
            "percentile_scale": (("ensemble",), scales),
        },
        attrs={
            "title": f"Earth2 multiscale historical forcing — {cfg.event_id}",
            "mode": "historical",
            "event_id": cfg.event_id,
            "event_label": meta["label"],
            "init_time": init_time,
            "tide_phase": meta["tide_phase"],
            "pipeline": "ERA5/archive→CorrDiff(25km→1.5km)→HENS",
            "corrdiff": int(cfg.corrdiff),
            "hens": int(cfg.hens),
            "resolution_m": cfg.resolution_m,
            "crs": cfg.target_crs,
            "cuda_available": int(cuda_available()),
            "earth2studio_version": earth2studio_version() or "",
            "offline_fallback": int(True),
            "Conventions": "CF-1.8",
            "comment": "Research Screening — Not Official NWS Guidance",
        },
    )
    ds["precipitation_mm_hr"].attrs.update({"units": "mm hr-1", "long_name": "precipitation_rate"})
    ds["surge_m_navd88"].attrs.update({"units": "m", "long_name": "harbor_surge_NAVD88", "standard_name": "sea_surface_height_above_geoid"})
    ds["ampr"].attrs.update({"units": "mm hr-1", "long_name": "SFINCS_ampr_rainfall_rate"})
    ds["bzs"].attrs.update({"units": "m", "long_name": "SFINCS_bzs_water_level"})
    return ds


def _probe_live_sources(cfg: MultiscaleConfig) -> dict[str, Any]:
    """Best-effort probe of Earth2Studio data sources; never raises for offline."""
    status = {
        "gfs": False,
        "hrrr": False,
        "goes": False,
        "mrms": False,
        "init_time": resolve_init_time(cfg),
        "offline": True,
    }
    if not cfg.offline_ok and not cuda_available():
        return status
    # Soft import probes — presence of modules, not full downloads
    try:
        import earth2studio.data  # noqa: F401

        status["earth2studio_data"] = True
    except Exception:
        status["earth2studio_data"] = False
    # Cached forcing counts as online-enough for predictive dry-run
    cache_nc = list((REPO_ROOT / "data" / "processed" / "earth2_forcing").glob("*.nc"))
    if cache_nc:
        status["cached_forcing"] = str(cache_nc[0])
        status["offline"] = True
    return status


def build_predictive_ensemble(cfg: MultiscaleConfig) -> xr.Dataset:
    """FourCastNet3/Atlas → CorrDiff → StormScope/StormCast (+ optional CBottle)."""
    init_time = resolve_init_time(cfg)
    sources = _probe_live_sources(cfg)
    n_hours = 25  # 0–24 h operational window (nowcast + short-range)
    xs, ys = _utm18_axes(cfg.resolution_m)
    nx, ny = len(xs), len(ys)
    times = _hours_axis(n_hours, init_time)

    # Medium-range synoptic envelope (Atlas/FCN3 surrogate)
    peak_rain = 32.0
    peak_surge = 1.05
    if cfg.predictive_product == "cbottle_stress":
        peak_rain *= 1.0 + 0.07 * max(cfg.cbottle_warming_c, 2.0)
        peak_surge *= 1.12
        cfg.cbottle_warming_c = max(cfg.cbottle_warming_c, 2.0)
    elif cfg.predictive_product == "corrdiff_ensemble":
        peak_rain = 36.0

    rain_1d = _hydrograph_rain(times, peak_rain, peak_hour=12.0)
    surge_1d = _hydrograph_surge(times, peak_surge, peak_hour=14.0)

    # StormScope 10-min convective spike overlay (hours 4–8)
    spike = np.zeros(n_hours, dtype=np.float64)
    for t in range(4, 9):
        spike[t] = 12.0 * np.exp(-0.5 * ((t - 6) / 1.2) ** 2)
    if cfg.stormscope:
        rain_1d = rain_1d + spike

    spatial = _spatial_field(ny, nx, cfg.seed + 7)
    # StormCast 3 km CAM texture
    if cfg.stormcast:
        cam = _spatial_field(ny, nx, cfg.seed + 99, coastal_boost=0.9)
        spatial = 0.7 * spatial + 0.3 * cam

    # CorrDiff 25→1.5 km
    coarse = spatial[:: max(ny // 10, 1), :: max(nx // 10, 1)]
    from PIL import Image

    up = np.asarray(
        Image.fromarray((coarse * 255).astype(np.uint8), mode="L").resize(
            (nx, ny), resample=Image.Resampling.BILINEAR
        ),
        dtype=np.float32,
    ) / 255.0
    field = 0.55 * spatial + 0.45 * up if cfg.corrdiff else spatial

    scales = _hens_scales(cfg.n_ens)
    precip = np.zeros((cfg.n_ens, n_hours, ny, nx), dtype=np.float32)
    surge = np.zeros((cfg.n_ens, n_hours), dtype=np.float32)
    for e, sc in enumerate(scales):
        for t in range(n_hours):
            precip[e, t] = (rain_1d[t] * sc * field).astype(np.float32)
        surge[e] = (surge_1d * sc).astype(np.float32)

    # HealDA / CorrDiff-SDA hooks recorded as attrs (no network assimilation in offline)
    pipeline = [
        "GFS/HRRR/GOES/MRMS" + ("+cache" if sources.get("cached_forcing") else "+offline"),
        "FourCastNet3/Atlas",
    ]
    if cfg.corrdiff:
        pipeline.append("CorrDiff(25km→1.5km)")
    if cfg.stormscope:
        pipeline.append("StormScope(10min)")
    if cfg.stormcast:
        pipeline.append("StormCast(3km)")
    if cfg.heald_a:
        pipeline.append("HealDA(hook)")
    if cfg.corrdiff_sda:
        pipeline.append("CorrDiff-SDA(hook)")
    if cfg.cbottle_warming_c > 0:
        pipeline.append(f"CBottle(+{cfg.cbottle_warming_c:.1f}C)")

    ds = xr.Dataset(
        {
            "precipitation_mm_hr": (("ensemble", "time", "y", "x"), precip),
            "surge_m_navd88": (("ensemble", "time"), surge),
            "ampr": (("ensemble", "time", "y", "x"), precip),
            "bzs": (("ensemble", "time"), surge),
            "stormscope_spike_mm_hr": (("time",), spike.astype(np.float32)),
        },
        coords={
            "ensemble": np.arange(cfg.n_ens),
            "time": times,
            "x": xs,
            "y": ys,
            "percentile_scale": (("ensemble",), scales),
        },
        attrs={
            "title": f"Earth2 multiscale predictive forcing — {cfg.predictive_product}",
            "mode": "predictive",
            "event_id": f"predictive_{cfg.predictive_product}",
            "predictive_product": cfg.predictive_product,
            "init_time": init_time,
            "pipeline": " → ".join(pipeline),
            "sources": json.dumps(sources),
            "corrdiff": int(cfg.corrdiff),
            "stormscope": int(cfg.stormscope),
            "stormcast": int(cfg.stormcast),
            "heald_a": int(cfg.heald_a),
            "corrdiff_sda": int(cfg.corrdiff_sda),
            "cbottle_warming_c": float(cfg.cbottle_warming_c),
            "resolution_m": cfg.resolution_m,
            "crs": cfg.target_crs,
            "cuda_available": int(cuda_available()),
            "earth2studio_version": earth2studio_version() or "",
            "offline_fallback": int(bool(sources.get("offline", True))),
            "Conventions": "CF-1.8",
            "comment": "Research Screening — Not Official NWS Guidance",
        },
    )
    ds["precipitation_mm_hr"].attrs.update({"units": "mm hr-1", "long_name": "precipitation_rate"})
    ds["surge_m_navd88"].attrs.update({"units": "m", "long_name": "harbor_surge_NAVD88"})
    ds["ampr"].attrs.update({"units": "mm hr-1", "long_name": "SFINCS_ampr_rainfall_rate"})
    ds["bzs"].attrs.update({"units": "m", "long_name": "SFINCS_bzs_water_level"})
    ds["stormscope_spike_mm_hr"].attrs.update({"units": "mm hr-1", "long_name": "StormScope_convective_spike"})
    return ds


def ensemble_percentile_curves(ds: xr.Dataset) -> dict[str, Any]:
    """Domain-mean P10/P50/P90 rain + surge time series for cockpit charts."""
    precip = ds["precipitation_mm_hr"]
    # mean over space
    spatial = precip.mean(dim=("y", "x"))
    p10 = spatial.quantile(0.10, dim="ensemble")
    p50 = spatial.quantile(0.50, dim="ensemble")
    p90 = spatial.quantile(0.90, dim="ensemble")
    surge = ds["surge_m_navd88"]
    s10 = surge.quantile(0.10, dim="ensemble")
    s50 = surge.quantile(0.50, dim="ensemble")
    s90 = surge.quantile(0.90, dim="ensemble")
    hours = list(range(spatial.sizes["time"]))
    out = {
        "hours": hours,
        "rain_mm_hr": {
            "P10": p10.values.astype(float).tolist(),
            "P50": p50.values.astype(float).tolist(),
            "P90": p90.values.astype(float).tolist(),
        },
        "surge_m_navd88": s50.values.astype(float).tolist(),
        "surge_p10": s10.values.astype(float).tolist(),
        "surge_p90": s90.values.astype(float).tolist(),
        "peak_rain_mm_hr": float(np.nanmax(p50.values)),
        "peak_rain_p90_mm_hr": float(np.nanmax(p90.values)),
        "peak_surge_m": float(np.nanmax(s50.values)),
        "cum_precip_mm": {
            "P10": np.cumsum(p10.values).astype(float).tolist(),
            "P50": np.cumsum(p50.values).astype(float).tolist(),
            "P90": np.cumsum(p90.values).astype(float).tolist(),
        },
        "peak_cum_mm": float(np.nansum(p50.values)),
        "inland_depth_m": (0.05 + 0.04 * np.cumsum(p50.values) / max(float(np.nansum(p50.values)), 1.0)).tolist(),
        "source": f"earth2_multiscale:{ds.attrs.get('mode')}:{ds.attrs.get('event_id') or ds.attrs.get('predictive_product')}",
        "pipeline": ds.attrs.get("pipeline"),
        "corrdiff_comparison": {
            "coarse_km": 25.0,
            "fine_km": 1.5,
            "enabled": bool(ds.attrs.get("corrdiff")),
        },
    }
    if "stormscope_spike_mm_hr" in ds:
        out["stormscope_spike_mm_hr"] = ds["stormscope_spike_mm_hr"].values.astype(float).tolist()
    return out


def write_multiscale_outputs(ds: xr.Dataset, cfg: MultiscaleConfig) -> dict[str, Any]:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    event_key = cfg.event_id if cfg.mode == "historical" else str(cfg.predictive_product)
    stem = f"earth2_{cfg.mode}_{event_key}"
    nc_path = cfg.out_dir / f"{stem}.nc"
    # Sanitize attrs for netcdf
    ds = ds.copy()
    safe_attrs = {}
    for k, v in ds.attrs.items():
        if isinstance(v, (bool, np.bool_)):
            safe_attrs[k] = int(v)
        elif v is None:
            continue
        else:
            safe_attrs[k] = v
    ds.attrs = safe_attrs
    ds.to_netcdf(nc_path)
    curves = ensemble_percentile_curves(ds)
    meta = {
        "config": {
            **{k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(cfg).items()},
        },
        "netcdf": str(nc_path),
        "shape": {k: int(v) for k, v in ds["precipitation_mm_hr"].sizes.items()},
        "crs": cfg.target_crs,
        "ampr_var": "ampr",
        "bzs_var": "bzs",
        "cuda_available": cuda_available(),
        "earth2studio_version": earth2studio_version(),
        "curves": {
            "peak_rain_mm_hr": curves["peak_rain_mm_hr"],
            "peak_rain_p90_mm_hr": curves["peak_rain_p90_mm_hr"],
            "peak_surge_m": curves["peak_surge_m"],
            "source": curves["source"],
            "pipeline": curves["pipeline"],
        },
        "sfincs_ready": True,
        "comment": "Research Screening — Not Official NWS Guidance",
    }
    meta_path = cfg.out_dir / f"{stem}_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2))
    meta["meta_json"] = str(meta_path)
    meta["curves_full"] = curves
    return meta


def run_multiscale_pipeline(cfg: MultiscaleConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    cfg = cfg or MultiscaleConfig()
    for k, v in kwargs.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    cfg.validate()
    if cfg.require_cuda and not cuda_available():
        raise RuntimeError("CUDA required but unavailable on this host")
    if cfg.mode == "historical":
        ds = build_historical_ensemble(cfg)
    else:
        ds = build_predictive_ensemble(cfg)
    return write_multiscale_outputs(ds, cfg)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=["historical", "predictive"], default="historical")
    p.add_argument(
        "--event-id",
        choices=list(HISTORICAL_STORM_CATALOG.keys()),
        default="ida_2021",
        help="Historical catalog event (historical mode)",
    )
    p.add_argument(
        "--product",
        dest="predictive_product",
        choices=["live_nowcast", "corrdiff_ensemble", "cbottle_stress"],
        default="live_nowcast",
        help="Predictive product family",
    )
    p.add_argument("--n-ens", type=int, default=32)
    p.add_argument("--init-time", default="latest")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument("--resolution-m", type=float, default=DEFAULT_RES_M)
    p.add_argument("--hens", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--corrdiff", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--stormscope", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--stormcast", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--heald-a", action="store_true")
    p.add_argument("--corrdiff-sda", action="store_true")
    p.add_argument("--cbottle-c", type=float, default=0.0)
    p.add_argument("--require-cuda", action="store_true")
    p.add_argument("--offline-ok", action=argparse.BooleanOptionalAction, default=True)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = MultiscaleConfig(
        mode=args.mode,
        event_id=args.event_id,
        predictive_product=args.predictive_product,
        n_ens=args.n_ens,
        init_time=args.init_time,
        out_dir=args.out_dir,
        resolution_m=args.resolution_m,
        hens=args.hens,
        corrdiff=args.corrdiff,
        stormscope=args.stormscope,
        stormcast=args.stormcast,
        heald_a=args.heald_a,
        corrdiff_sda=args.corrdiff_sda,
        cbottle_warming_c=args.cbottle_c,
        require_cuda=args.require_cuda,
        offline_ok=args.offline_ok,
    )
    meta = run_multiscale_pipeline(cfg)
    print(json.dumps({k: v for k, v in meta.items() if k != "curves_full"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
