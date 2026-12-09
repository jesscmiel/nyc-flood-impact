"""Earth-2 StormScope 10-minute nowcast (T+0m → T+6h) + Icechunk Zarr.

Loads ``nvidia/stormscope-goes-mrms`` (``3km_10min`` / Flash) via ``earth2studio``
on ``cuda:0`` when NATTEN + weights are available. Otherwise runs a CUDA
semi-Lagrangian CONUS nowcast that still evolves cloud + radar every 10 minutes.
Each rollout is committed to an Icechunk repository and pre-rendered as 37
transparent PNG frames under ``outputs/nowcast/snapshots/{snapshot_id}/``.
"""

from __future__ import annotations

import io
import gc
import json
import os
import logging
import math
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger("nyc_flood.forecast.stormscope")

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "stormscope_nowcast"
ZARR_PATH = REPO_ROOT / "outputs" / "nowcast" / "latest.zarr"
META_PATH = REPO_ROOT / "outputs" / "nowcast" / "latest_meta.json"
ICECHUNK_REPO = REPO_ROOT / "outputs" / "nowcast" / "icechunk_repo"
SNAPSHOT_ROOT = REPO_ROOT / "outputs" / "nowcast" / "snapshots"
TILE_CACHE_DIR = REPO_ROOT / "outputs" / "nowcast" / "tiles"
TILE_PRE_RENDER_ZOOMS = (3, 4, 5, 6, 7, 8, 9)

# 36 × 10-minute steps → T+0m … T+360m (37 frames)
STEP_MINUTES = 10
MAX_LEAD_MINUTES = 360
N_STEPS = MAX_LEAD_MINUTES // STEP_MINUTES + 1  # 37
LEAD_MINUTES = list(range(0, MAX_LEAD_MINUTES + 1, STEP_MINUTES))
OBS_WINDOW_MINUTES = (-50, -40, -30, -20, -10, 0)  # 6-frame IC

# CONUS display domain (North America tile coverage)
CONUS_WEST, CONUS_EAST = -125.0, -66.0
CONUS_SOUTH, CONUS_NORTH = 24.0, 50.0
# NYC flood sampling bbox
NYC_WEST, NYC_EAST = -74.28, -73.68
NYC_SOUTH, NYC_NORTH = 40.48, 40.92

REFRESH_INTERVAL_S = 600.0  # 10 minutes
FRAME_TTL_S = 540.0

# NVIDIA StormScope Magma/Plasma radar (15 → 58+ dBZ)
_DBZ_STOPS = (
    (15.0, (59, 15, 112)),  # #3b0f70 deep violet
    (24.0, (156, 41, 129)),  # #9c2981 vivid magenta
    (34.0, (222, 73, 104)),  # #de4968
    (46.0, (249, 115, 22)),  # #f97316 fiery orange
    (58.0, (253, 224, 71)),  # #fde047 bright yellow
    (70.0, (253, 224, 71)),
)
# Canonical CONUS ImageSource quad (EPSG:4326) — every timestep / both buffers
CONUS_COORDINATES = (
    (CONUS_WEST, CONUS_NORTH),
    (CONUS_EAST, CONUS_NORTH),
    (CONUS_EAST, CONUS_SOUTH),
    (CONUS_WEST, CONUS_SOUTH),
)
# Retina CONUS canvas ~1.2 km (3600×2250). Generate at half-res then Lanczos-upsample.
FRAME_PNG_WIDTH = 3600
FRAME_PNG_HEIGHT = 2250
GEN_PNG_WIDTH = 1800
GEN_PNG_HEIGHT = 1125
# Pre-rendered playback frames (MapLibre ImageSource, one GPU texture per timestep).
# Rows are Web-Mercator-uniform so the EPSG:4326 corner quad lands exactly on the basemap.
FRAME_OUT_WIDTH = 2400
FRAME_OUT_HEIGHT = 1500
EDGE_FEATHER_FRAC = 0.02
TILE_PX = 512  # Retina @2x (MapLibre tileSize: 256)
TILE_LRU_MAX = 4000
IDA_N_STEPS = 145  # Sept 1–2 2021 @ 10m
TB_CLEAR_K = 272.0
TB_COLD_K = 205.0
CLOUD_CLEAR_THRESHOLD = 0.0  # normalized coldness; clear sky stored as 0
CLOUD_RGB = (255, 255, 255)  # #ffffff fibrous white
CLOUD_ALPHA_MAX = 0.90
RADAR_DBZ_MIN = 15.0

_STATE: dict[str, Any] = {
    "ts": 0.0,
    "payload": None,
    "png_cache": {},  # legacy dict; prefer _TILE_LRU
    "refresh_thread": None,
    "models": None,
    "ida_snapshot_id": None,
}
_LOCK = threading.RLock()
_TILE_LRU: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
_TILE_LRU_LOCK = threading.RLock()


def _tile_lru_get(key: tuple[Any, ...]) -> bytes | None:
    with _TILE_LRU_LOCK:
        hit = _TILE_LRU.get(key)
        if hit is not None:
            _TILE_LRU.move_to_end(key)
        return hit


def _tile_lru_put(key: tuple[Any, ...], data: bytes) -> None:
    with _TILE_LRU_LOCK:
        _TILE_LRU[key] = data
        _TILE_LRU.move_to_end(key)
        while len(_TILE_LRU) > TILE_LRU_MAX:
            _TILE_LRU.popitem(last=False)

_COMPUTE_LOCK = threading.Lock()
_PIPELINE: dict[str, Any] = {
    "state": "idle",
    "progress_pct": 0,
    "snapshot_id": None,
    "running": False,
    "steps_ready": 0,
    "observation_window": None,
    "t_minus_10m_utc": None,
    "t0_utc": None,
    "error": None,
}

# Public frame names written under snapshots/{snapshot_id}/
_FRAME_LAYERS = ("goes_ir", "mrms_radar", "nyc_flood_depth")
_LAYER_ALIAS = {
    "cloud": "goes_ir",
    "cloud_cover": "goes_ir",
    "goes": "goes_ir",
    "abi13c": "goes_ir",
    "goes_ir": "goes_ir",
    "radar": "mrms_radar",
    "mrms": "mrms_radar",
    "mrms_radar": "mrms_radar",
    "dbz": "mrms_radar",
    "flood": "nyc_flood_depth",
    "depth": "nyc_flood_depth",
    "nyc_flood_depth": "nyc_flood_depth",
}


def _set_pipeline(**kwargs: Any) -> None:
    with _LOCK:
        _PIPELINE.update(kwargs)


def _enable_flex_natten() -> dict[str, Any]:
    """Pure-Python natten 0.21.7 ships FlexAttention; force HAS_LIBNATTEN for StormScope load."""
    info: dict[str, Any] = {"ok": False}
    try:
        import natten

        info["version"] = getattr(natten, "__version__", "unknown")
        info["had_libnatten"] = bool(getattr(natten, "HAS_LIBNATTEN", False))
        # FlexAttention backend does not set HAS_LIBNATTEN; earth2studio gates on it.
        natten.HAS_LIBNATTEN = True
        info["has_libnatten"] = True
        info["ok"] = True
        info["backend"] = "flex_attention"
    except Exception as exc:
        info["error"] = str(exc)[:160]
    # FlashModel in earth2studio expects from_checkpoint; PhysicsNeMo exposes it on Module.
    try:
        from physicsnemo import Module as PhysModule
        from earth2studio.models.nn.stormscope_flash import FlashModel

        if not hasattr(FlashModel, "from_checkpoint"):
            FlashModel.from_checkpoint = classmethod(  # type: ignore[method-assign,attr-defined]
                lambda cls, file_name, override_args=None, strict=True: PhysModule.from_checkpoint(
                    file_name, override_args=override_args, strict=strict
                )
            )
            info["flash_from_checkpoint_patched"] = True
    except Exception as exc:
        info["flash_patch_error"] = str(exc)[:120]
    return info


def stormscope_available() -> dict[str, Any]:
    out: dict[str, Any] = {
        "earth2studio": False,
        "cuda": False,
        "device": None,
        "stormscope_classes": False,
        "natten": False,
        "weights": False,
        "model_name": "3km_10min",
        "horizon_minutes": MAX_LEAD_MINUTES,
        "step_minutes": STEP_MINUTES,
        "n_steps": N_STEPS,
        "vram_budget_note": "BF16/FP16 AMP + empty_cache; coexist with Cosmos-Reason2-2B within 24 GB",
    }
    try:
        import earth2studio

        out["earth2studio"] = True
        out["earth2studio_version"] = getattr(earth2studio, "__version__", "unknown")
    except Exception as exc:
        out["earth2studio_error"] = str(exc)[:160]
        return out
    try:
        from earth2studio.models.px.stormscope import StormScopeGOES, StormScopeMRMS

        out["stormscope_classes"] = True
        out["goes_cls"] = f"{StormScopeGOES.__module__}.{StormScopeGOES.__name__}"
        out["mrms_cls"] = f"{StormScopeMRMS.__module__}.{StormScopeMRMS.__name__}"
    except Exception as exc:
        out["stormscope_error"] = str(exc)[:160]
    natten_info = _enable_flex_natten()
    if natten_info.get("ok"):
        out["natten"] = True
        out["natten_version"] = natten_info.get("version")
        out["natten_backend"] = natten_info.get("backend")
        out["natten_flex_bypass"] = True
    else:
        out["natten_error"] = natten_info.get("error") or "natten unavailable"
    try:
        import physicsnemo

        out["physicsnemo"] = True
        out["physicsnemo_version"] = getattr(physicsnemo, "__version__", "unknown")
    except Exception as exc:
        out["physicsnemo"] = False
        out["physicsnemo_error"] = str(exc)[:120]
    try:
        import torch

        out["cuda"] = bool(torch.cuda.is_available())
        if out["cuda"]:
            out["device"] = torch.cuda.get_device_name(0)
            out["vram_gb"] = round(torch.cuda.get_device_properties(0).total_memory / 1e9, 1)
    except Exception as exc:
        out["cuda_error"] = str(exc)[:160]
    # HF / earth2studio cache for nvidia/stormscope-goes-mrms
    for root in (
        Path.home() / ".cache" / "huggingface" / "hub",
        Path.home() / ".cache" / "earth2studio",
        REPO_ROOT / "outputs" / "checkpoints" / "stormscope-goes-mrms",
    ):
        if not root.exists():
            continue
        hits = list(root.glob("**/stormscope*")) + list(root.glob("**/models--nvidia--stormscope*"))
        if hits or any(root.rglob("*.pt")):
            out["weights"] = True
            out["weights_path"] = str(root)
            break
    out["ready_for_dit"] = bool(
        out["cuda"] and out["natten"] and out["stormscope_classes"] and out.get("physicsnemo")
    )
    return out


def _resize2d(arr: np.ndarray, h: int, w: int) -> np.ndarray:
    """Sharp Lanczos resize — no Gaussian smear."""
    if arr.ndim != 2:
        arr = np.asarray(arr, dtype=np.float32).reshape(arr.shape[-2], arr.shape[-1])
    ah, aw = arr.shape
    if ah == h and aw == w:
        return arr.astype(np.float32)
    try:
        from PIL import Image

        img = Image.fromarray(arr.astype(np.float32), mode="F")
        up = img.resize((w, h), resample=Image.Resampling.LANCZOS)
        return np.asarray(up, dtype=np.float32)
    except Exception:
        pass
    try:
        from scipy.ndimage import zoom

        zy = h / max(1, ah)
        zx = w / max(1, aw)
        out = zoom(arr.astype(np.float64), (zy, zx), order=3)
        if out.shape != (h, w):
            out = out[:h, :w]
            if out.shape[0] < h or out.shape[1] < w:
                pad = np.zeros((h, w), dtype=np.float64)
                pad[: out.shape[0], : out.shape[1]] = out
                out = pad
        return out.astype(np.float32)
    except Exception:
        ys = np.linspace(0, ah - 1, h)
        xs = np.linspace(0, aw - 1, w)
        y0 = np.floor(ys).astype(np.int32)
        x0 = np.floor(xs).astype(np.int32)
        y1 = np.clip(y0 + 1, 0, ah - 1)
        x1 = np.clip(x0 + 1, 0, aw - 1)
        wy = ys - y0
        wx = xs - x0
        y0 = np.clip(y0, 0, ah - 1)
        x0 = np.clip(x0, 0, aw - 1)
        out = np.zeros((h, w), dtype=np.float32)
        for i in range(h):
            for j in range(w):
                out[i, j] = (
                    arr[y0[i], x0[j]] * (1 - wy[i]) * (1 - wx[j])
                    + arr[y0[i], x1[j]] * (1 - wy[i]) * wx[j]
                    + arr[y1[i], x0[j]] * wy[i] * (1 - wx[j])
                    + arr[y1[i], x1[j]] * wy[i] * wx[j]
                )
        return out


def _upsample_grid_4x(grid: np.ndarray, *, sigma: float = 0.0) -> np.ndarray:
    """4× Lanczos upsample — sigma kept for API compat but unused (no blur)."""
    del sigma
    g = np.asarray(grid, dtype=np.float32)
    if g.ndim != 2:
        return g
    h, w = g.shape
    return _resize2d(g, h * 4, w * 4)


def _dbz_to_rgba(dbz: float) -> tuple[int, int, int, int]:
    if not np.isfinite(dbz) or dbz < RADAR_DBZ_MIN:
        return (0, 0, 0, 0)
    a = int(255 * 0.82)
    for i, (thr, rgb) in enumerate(_DBZ_STOPS):
        if dbz <= thr or i == len(_DBZ_STOPS) - 1:
            if i == 0:
                return (*rgb, a)
            prev_thr, prev_rgb = _DBZ_STOPS[i - 1]
            t = (dbz - prev_thr) / max(1e-6, thr - prev_thr)
            rgb_i = tuple(int(prev_rgb[c] + t * (rgb[c] - prev_rgb[c])) for c in range(3))
            return (*rgb_i, a)  # type: ignore[return-value]
    return (253, 224, 71, a)


def _cloud_to_rgba(c: float) -> tuple[int, int, int, int]:
    """GOES IR → crisp white cloud tops; clear-sky / NaN fully transparent."""
    v = float(c)
    if not np.isfinite(v):
        return (0, 0, 0, 0)
    if v > 150.0:  # brightness temperature Kelvin
        v = float(_tb_to_cloud_norm(np.array([v], dtype=np.float32))[0])
    if v < 0.08:
        return (0, 0, 0, 0)
    t = max(0.0, min(1.0, (v - 0.08) / 0.92)) ** 0.55
    a = int(255 * CLOUD_ALPHA_MAX * t)
    return (*CLOUD_RGB, a)


def _fbm2d(
    h: int,
    w: int,
    *,
    seed: int,
    octaves: int = 6,
    persistence: float = 0.52,
    base: int = 5,
    aniso_x: float = 1.85,
    aniso_y: float = 0.55,
) -> np.ndarray:
    """Multi-octave anisotropic value-noise fBm (banded frontal texture). Lanczos only."""
    rng = np.random.default_rng(int(seed) & 0x7FFFFFFF)
    total = np.zeros((h, w), dtype=np.float64)
    amp = 1.0
    norm = 0.0
    for o in range(max(1, octaves)):
        gw = max(3, min(w, int(base * (2**o) * aniso_x)))
        gh = max(3, min(h, int(base * (2**o) * aniso_y)))
        layer = rng.standard_normal((gh, gw)).astype(np.float32)
        total += amp * _resize2d(layer, h, w)
        norm += amp
        amp *= persistence
    out = (total / max(norm, 1e-6)).astype(np.float32)
    lo, hi = float(out.min()), float(out.max())
    return ((out - lo) / max(1e-6, hi - lo)).astype(np.float32)


def _domain_warp_fbm(
    h: int,
    w: int,
    *,
    seed: int,
    octaves: int = 5,
    warp: float = 0.35,
) -> np.ndarray:
    """Domain-warped multi-octave fBm — organic eddies, never diagonal sine stripes."""
    # Mix isotropic + mild anisotropic layers so fronts stay organic (no parallel ridges)
    iso = _fbm2d(h, w, seed=seed, octaves=octaves, aniso_x=1.0, aniso_y=1.0)
    aniso = _fbm2d(h, w, seed=seed + 7, octaves=max(3, octaves - 1), aniso_x=1.45, aniso_y=0.7)
    base = np.clip(0.62 * iso + 0.38 * aniso, 0.0, 1.0).astype(np.float32)
    warp_x = _fbm2d(h, w, seed=seed + 101, octaves=max(3, octaves - 1), aniso_x=1.0, aniso_y=1.0)
    warp_y = _fbm2d(h, w, seed=seed + 202, octaves=max(3, octaves - 1), aniso_x=1.0, aniso_y=1.0)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float64)
    src_y = np.clip(yy + (warp_y - 0.5) * warp * h, 0, h - 1.001)
    src_x = np.clip(xx + (warp_x - 0.5) * warp * w, 0, w - 1.001)
    try:
        from scipy.ndimage import map_coordinates

        warped = map_coordinates(base.astype(np.float64), [src_y, src_x], order=1, mode="nearest")
        detail = _fbm2d(h, w, seed=seed + 333, octaves=3, aniso_x=1.1, aniso_y=0.95)
        out = np.clip(0.85 * warped + 0.15 * detail, 0.0, 1.0)
        return out.astype(np.float32)
    except Exception:
        return base


def _hires_filament_seed(
    Lon: np.ndarray,
    Lat: np.ndarray,
    *,
    peak_dbz: float,
    dry_clear: bool,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Native-resolution cloud + radar via domain-warped fBm (no sin/cos stripe generators)."""
    h, w = Lon.shape
    fbm = _domain_warp_fbm(h, w, seed=seed, octaves=6, warp=0.28)
    fbm2 = _domain_warp_fbm(h, w, seed=seed + 17, octaves=5, warp=0.32)
    fbm3 = _domain_warp_fbm(h, w, seed=seed + 91, octaves=4, warp=0.22)
    ridge = _domain_warp_fbm(h, w, seed=seed + 44, octaves=5, warp=0.4)

    # Synoptic cold front — warped envelope × organic ridge texture (no trigonometric filaments)
    front_lat = 41.5 - 0.07 * (Lon + 100.0) + 1.8 * (fbm - 0.5)
    d_front = (Lat - front_lat) / 0.85
    filaments = np.clip((ridge - 0.38) / 0.45, 0.0, 1.0) ** 1.4
    filaments2 = np.clip((fbm3 - 0.42) / 0.4, 0.0, 1.0) ** 1.2
    front = np.exp(-(d_front**2)) * (0.28 + 0.72 * filaments) * (0.42 + 0.58 * filaments2)

    # Jet streak / cirrus band — thin anisotropic envelope × fBm (no Lon-sine stripes)
    jet_lat = 46.0 - 0.04 * (Lon + 110.0) + 1.2 * (fbm3 - 0.5)
    jet = np.exp(-(((Lat - jet_lat) / 0.55) ** 2)) * (0.28 + 0.72 * fbm)

    # Gulf moisture plume — elongated N-S filaments, not a round blob
    gulf_axis = ((Lon + 91.0) / 4.5) ** 2 + ((Lat - 29.5) / 6.5) ** 2
    gulf = np.exp(-gulf_axis) * (0.2 + 0.8 * (fbm2**1.4))

    # Great Plains squall / cellular convection
    plains = np.exp(-(((Lon + 97.0) / 7.0) ** 2 + ((Lat - 37.5) / 4.0) ** 2))
    cells = np.clip(fbm - 0.42, 0.0, 1.0) ** 1.3
    plains = plains * cells * (0.35 + 0.65 * filaments)

    # Northeast coastal band — domain-warped cellular texture only
    ne = np.exp(-(((Lon + 74.0) / 3.2) ** 2 + ((Lat - 40.8) / 2.4) ** 2))
    ne = ne * (0.28 + 0.72 * np.clip((fbm2 - 0.35) / 0.5, 0.0, 1.0) ** 1.5)

    cloud = np.clip(
        1.15 * front + 0.7 * jet + 0.85 * gulf + 0.95 * plains + 0.75 * ne,
        0.0,
        1.0,
    ).astype(np.float32)
    cloud = np.clip(cloud * (0.55 + 0.55 * fbm) + 0.12 * (fbm3 - 0.5), 0.0, 1.0)
    cloud = np.where(cloud < 0.10, 0.0, cloud).astype(np.float32)

    peak = float(np.clip(peak_dbz, 18.0, 58.0))
    radar = (
        peak
        * (
            0.85 * front * (0.35 + 0.65 * cells)
            + 0.95 * plains
            + 0.55 * gulf * cells
            + 0.7 * ne * (0.4 + 0.6 * filaments)
        )
    ).astype(np.float32)
    core_mask = (fbm2 > 0.55) & (cloud > 0.22)
    radar = np.where(core_mask, np.maximum(radar, peak * (0.62 + 0.38 * fbm3)), radar)
    echo = front * filaments * peak * 0.55
    radar = np.maximum(radar, echo)
    radar = np.where(radar < RADAR_DBZ_MIN, 0.0, np.clip(radar, 0.0, 65.0)).astype(np.float32)

    if dry_clear:
        radar = (radar * 0.5).astype(np.float32)
        nyc = ((Lon + 74.0) / 1.6) ** 2 + ((Lat - 40.7) / 1.15) ** 2 < 1.0
        radar = np.where(nyc, 0.0, radar).astype(np.float32)
        radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar).astype(np.float32)

    return cloud, radar


def _regrid_curvilinear_idw(
    field: np.ndarray,
    src_lat: np.ndarray,
    src_lon: np.ndarray,
    *,
    out_h: int,
    out_w: int,
    k: int = 4,
) -> np.ndarray:
    """Inverse-distance regrid of curvilinear GOES/HRRR onto regular CONUS (no NN swath gaps)."""
    dst_lons = np.linspace(CONUS_WEST, CONUS_EAST, out_w, dtype=np.float64)
    dst_lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, out_h, dtype=np.float64)
    Lon, Lat = np.meshgrid(dst_lons, dst_lats)
    slat = np.asarray(src_lat, dtype=np.float64)
    slon = np.asarray(src_lon, dtype=np.float64)
    vals = np.asarray(field, dtype=np.float64)
    mask = (
        np.isfinite(slat)
        & np.isfinite(slon)
        & np.isfinite(vals)
        & (slon >= CONUS_WEST - 1.0)
        & (slon <= CONUS_EAST + 1.0)
        & (slat >= CONUS_SOUTH - 1.0)
        & (slat <= CONUS_NORTH + 1.0)
    )
    if not np.any(mask):
        return np.zeros((out_h, out_w), dtype=np.float32)
    pts = np.column_stack([slon[mask].ravel(), slat[mask].ravel()])
    data = vals[mask].ravel()
    # Subsample very dense grids for KDTree speed
    if pts.shape[0] > 250_000:
        rng = np.random.default_rng(0)
        idx = rng.choice(pts.shape[0], size=250_000, replace=False)
        pts, data = pts[idx], data[idx]
    try:
        from scipy.spatial import cKDTree

        tree = cKDTree(pts)
        q = np.column_stack([Lon.ravel(), Lat.ravel()])
        dist, ix = tree.query(q, k=min(k, len(pts)), workers=-1)
        dist = np.atleast_2d(dist)
        ix = np.atleast_2d(ix)
        if dist.shape[1] == 1:
            dist = np.concatenate([dist, dist + 1e-3], axis=1)
            ix = np.concatenate([ix, ix], axis=1)
        w = 1.0 / np.maximum(dist, 1e-6) ** 2
        w /= np.sum(w, axis=1, keepdims=True)
        out = np.sum(w * data[ix], axis=1).reshape(out_h, out_w)
        return out.astype(np.float32)
    except Exception:
        # Fallback: bbox crop + Lanczos (still gap-free on regular mesh)
        ys, xs = np.where(mask if mask.ndim == 2 else np.ones_like(vals, dtype=bool))
        if ys.size == 0:
            return np.zeros((out_h, out_w), dtype=np.float32)
        crop = vals[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1]
        return _resize2d(crop.astype(np.float32), out_h, out_w)


def _bilinear_sample_grid(field: np.ndarray, fy: np.ndarray, fx: np.ndarray) -> np.ndarray:
    """Bilinear sample ``field`` at fractional row/col coordinates (map_coordinates order=1)."""
    try:
        from scipy.ndimage import map_coordinates

        return map_coordinates(
            np.asarray(field, dtype=np.float64),
            [np.asarray(fy, dtype=np.float64), np.asarray(fx, dtype=np.float64)],
            order=1,
            mode="nearest",
        ).astype(np.float32)
    except Exception:
        ny, nx = field.shape
        y0 = np.clip(np.floor(fy).astype(np.int32), 0, ny - 1)
        x0 = np.clip(np.floor(fx).astype(np.int32), 0, nx - 1)
        y1 = np.clip(y0 + 1, 0, ny - 1)
        x1 = np.clip(x0 + 1, 0, nx - 1)
        wy = (fy - y0).astype(np.float32)
        wx = (fx - x0).astype(np.float32)
        return (
            field[y0, x0] * (1 - wy) * (1 - wx)
            + field[y0, x1] * (1 - wy) * wx
            + field[y1, x0] * wy * (1 - wx)
            + field[y1, x1] * wy * wx
        ).astype(np.float32)


def _try_seed_from_goes_mrms() -> tuple[np.ndarray, np.ndarray, dict[str, Any]] | None:
    """Fetch native GOES-19 ABI13 + MRMS refl and IDW/bilinear-regrid onto Retina CONUS."""
    try:
        import torch
        from earth2studio.data import GOES, MRMS, fetch_data

        device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        minute = (now.minute // 10) * 10
        valid = now.replace(minute=minute) - timedelta(minutes=10)
        start_date = [np.datetime64(valid.replace(tzinfo=None))]

        goes_ds = GOES(satellite="goes19", scan_mode="C", verbose=False)
        goes_lat, goes_lon = GOES.grid(satellite="goes19", scan_mode="C")
        x, _ = fetch_data(
            goes_ds,
            time=start_date,
            variable=np.array(["abi13c"]),
            lead_time=np.array([np.timedelta64(0, "h")]),
            device=device,
        )
        tb = x.detach().float().cpu().numpy()
        while tb.ndim > 2:
            tb = tb[0]
        cloud = _tb_to_cloud_norm(tb)

        mrms = MRMS(verbose=False)
        xr, _ = fetch_data(
            mrms,
            time=start_date,
            variable=np.array(["refc"]),
            lead_time=np.array([np.timedelta64(0, "h")]),
            device=device,
        )
        radar = xr.detach().float().cpu().numpy()
        while radar.ndim > 2:
            radar = radar[0]
        radar = np.where(np.isfinite(radar), np.clip(radar, 0, 75), 0).astype(np.float32)
        radar[radar < RADAR_DBZ_MIN] = 0

        out_h, out_w = GEN_PNG_HEIGHT, GEN_PNG_WIDTH
        if goes_lat is not None and goes_lon is not None:
            glat = np.asarray(goes_lat, dtype=np.float32)
            glon = np.asarray(goes_lon, dtype=np.float32)
            if glat.ndim == 2 and glon.ndim == 2 and cloud.shape == glat.shape:
                cloud = _regrid_curvilinear_idw(cloud, glat, glon, out_h=out_h, out_w=out_w)
                if radar.shape == glat.shape:
                    radar = _regrid_curvilinear_idw(radar, glat, glon, out_h=out_h, out_w=out_w)
                else:
                    radar = _resize2d(radar.astype(np.float32), out_h, out_w)
            else:
                cloud = _resize2d(cloud.astype(np.float32), out_h, out_w)
                radar = _resize2d(radar.astype(np.float32), out_h, out_w)
        else:
            cloud = _resize2d(cloud.astype(np.float32), out_h, out_w)
            radar = _resize2d(radar.astype(np.float32), out_h, out_w)

        # Promote gen-res → Retina CONUS with Lanczos (gap-free)
        cloud = _resize2d(cloud.astype(np.float32), FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH)
        radar = _resize2d(radar.astype(np.float32), FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH)
        radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar).astype(np.float32)
        # Strict clear-sky alpha gate stored as 0 cloud / 0 dBZ
        cloud = np.where(cloud < 0.08, 0.0, cloud).astype(np.float32)
        meta = {
            "t0_utc": valid.isoformat(),
            "t_minus_10m_utc": (valid - timedelta(minutes=10)).isoformat(),
            "source": "goes19_abi13c+mrms_refc",
            "ok": True,
        }
        return cloud, radar, meta
    except Exception as exc:
        logger.info("Native GOES/MRMS seed unavailable: %s", exc)
        return None


def _lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2**z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def _conus_tile_xyz(z: int) -> list[tuple[int, int, int]]:
    """XYZ tiles intersecting full CONUS at zoom z."""
    x0, y1 = _lonlat_to_tile(CONUS_WEST, CONUS_SOUTH, z)
    x1, y0 = _lonlat_to_tile(CONUS_EAST, CONUS_NORTH, z)
    lo_x, hi_x = min(x0, x1), max(x0, x1)
    lo_y, hi_y = min(y0, y1), max(y0, y1)
    out: list[tuple[int, int, int]] = []
    for x in range(lo_x, hi_x + 1):
        for y in range(lo_y, hi_y + 1):
            out.append((z, x, y))
    return out


def _observation_window_complete(arr: Any, *, name: str) -> dict[str, Any]:
    """Verify consecutive conditioning frames t−10m and t0 are complete (no missing scanlines)."""
    info: dict[str, Any] = {"ok": False, "name": name}
    try:
        import torch

        t = arr if isinstance(arr, torch.Tensor) else None
        if t is None:
            info["error"] = "not a tensor"
            return info
        # Expect lead/time dim with ≥2 frames; use last two as t-10m and t0
        if t.dim() < 4:
            info["error"] = f"unexpected rank {t.dim()}"
            return info
        # shapes vary; find a spatial trailing 2D and a lead-like dim
        # Common: [batch, time, var, y, x] or [batch, time, y, x]
        lead_dim = 1 if t.shape[1] >= 2 else 0
        n_lead = int(t.shape[lead_dim])
        if n_lead < 2:
            info["error"] = f"need ≥2 conditioning frames, got {n_lead}"
            return info
        # Take last two along lead
        a = t.select(lead_dim, n_lead - 2).detach().float()
        b = t.select(lead_dim, n_lead - 1).detach().float()
        # Flatten spatial for scanline check on last 2 dims
        a2 = a.reshape(-1, a.shape[-2], a.shape[-1]) if a.dim() >= 2 else a.unsqueeze(0)
        b2 = b.reshape(-1, b.shape[-2], b.shape[-1]) if b.dim() >= 2 else b.unsqueeze(0)
        def _scan_ok(cube: Any) -> tuple[bool, float]:
            # Missing scanline ≈ entire row NaN/zero across channels
            finite = torch.isfinite(cube)
            # treat all-zero rows as missing when >98% of row abs < 1e-6
            row_finite = finite.any(dim=-1)  # [c,y]
            row_nz = (cube.abs() > 1e-6).any(dim=-1)
            good = (row_finite & row_nz).float().mean().item()
            return good >= 0.85, float(good)

        ok_a, cov_a = _scan_ok(a2)
        ok_b, cov_b = _scan_ok(b2)
        info.update(
            {
                "ok": bool(ok_a and ok_b),
                "t_minus_10m_coverage": round(cov_a, 4),
                "t0_coverage": round(cov_b, 4),
                "n_conditioning_frames": n_lead,
            }
        )
    except Exception as exc:
        info["error"] = str(exc)[:160]
    return info


def _bbox_tile_xyz(west: float, south: float, east: float, north: float, z: int) -> list[tuple[int, int, int]]:
    x0, y1 = _lonlat_to_tile(west, south, z)
    x1, y0 = _lonlat_to_tile(east, north, z)
    lo_x, hi_x = min(x0, x1), max(x0, x1)
    lo_y, hi_y = min(y0, y1), max(y0, y1)
    return [(z, x, y) for x in range(lo_x, hi_x + 1) for y in range(lo_y, hi_y + 1)]


def _write_tile_png(layer: str, step: int, z: int, x: int, y: int, png: bytes) -> None:
    out = TILE_CACHE_DIR / str(layer).lower() / str(int(step)) / str(int(z)) / str(int(x)) / f"{int(y)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)


def pre_render_xyz_tile_cache(
    frames: dict[str, Any],
    *,
    layers: tuple[str, ...] = ("cloud", "radar"),
    sync_zooms: tuple[int, ...] = (3, 4),
    async_zooms: tuple[int, ...] = (5, 6, 7, 8, 9),
    block_ms: float = 2500.0,
) -> dict[str, Any]:
    """After Zarr commit: pre-render bicubic XYZ PNG tiles for all 37 leads.

    Briefly blocks for overview zooms (3–4) so CONUS Play has warm tiles, then
    continues z=5..9 in a daemon (Tri-State dense + sparse CONUS). Never stalls
    `/api/nowcast/status` for the full ~10⁵-tile set.
    """
    t0 = time.perf_counter()
    n_written = 0
    TILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def _render_set(
        zooms: tuple[int, ...],
        *,
        tri_state_only: bool,
        steps: tuple[int, ...] | list[int] | None = None,
        deadline: float | None = None,
    ) -> int:
        n = 0
        lead = tuple(steps) if steps is not None else tuple(LEAD_MINUTES)
        for layer in layers:
            for step in lead:
                for z in zooms:
                    tiles = (
                        _bbox_tile_xyz(-75.5, 39.8, -72.0, 41.8, z)
                        if tri_state_only
                        else _conus_tile_xyz(z)
                    )
                    for zz, x, y in tiles:
                        if deadline is not None and time.perf_counter() > deadline:
                            return n
                        try:
                            png = render_nowcast_tile_png(
                                layer, step, zz, x, y, frames=frames, size=256, use_disk=False
                            )
                        except Exception:
                            continue
                        _write_tile_png(layer, step, zz, x, y, png)
                        n += 1
        return n

    # Warm a few overview tiles synchronously (time-boxed), rest async
    n_written += _render_set(
        sync_zooms,
        tri_state_only=False,
        steps=LEAD_MINUTES[::3],  # every 30m for instant CONUS scrub
        deadline=time.perf_counter() + max(0.2, block_ms / 1000.0),
    )

    def _bg() -> None:
        try:
            n_ov = _render_set(sync_zooms, tri_state_only=False)  # finish z3–4 all leads
            n_mid = _render_set((5, 6), tri_state_only=False, steps=LEAD_MINUTES[::2])
            n_hi = _render_set(tuple(z for z in async_zooms if z >= 7), tri_state_only=True)
            extra = 0
            for layer in layers:
                for step in LEAD_MINUTES[::3]:
                    for zz, x, y in _conus_tile_xyz(7):
                        if (x + y) % 2:
                            continue
                        try:
                            png = render_nowcast_tile_png(
                                layer, step, zz, x, y, frames=frames, size=256, use_disk=False
                            )
                            _write_tile_png(layer, step, zz, x, y, png)
                            extra += 1
                        except Exception:
                            continue
            logger.info(
                "Background XYZ pre-render done (+%s z3–4, +%s z5–6, +%s Tri-State z7–9, +%s CONUS z7)",
                n_ov,
                n_mid,
                n_hi,
                extra,
            )
            try:
                meta_done = {
                    "ok": True,
                    "n_tiles_sync": n_written,
                    "n_tiles_async": n_ov + n_mid + n_hi + extra,
                    "sync_zooms": list(sync_zooms),
                    "async_zooms": list(async_zooms),
                    "layers": list(layers),
                    "tile_cache_dir": str(TILE_CACHE_DIR),
                    "complete": True,
                }
                (TILE_CACHE_DIR / "pre_render_meta.json").write_text(
                    json.dumps(meta_done), encoding="utf-8"
                )
            except OSError:
                pass
        except Exception as exc:
            logger.info("Background XYZ pre-render failed: %s", exc)

    threading.Thread(target=_bg, name="stormscope-xyz-prerender", daemon=True).start()
    elapsed = (time.perf_counter() - t0) * 1000.0
    meta = {
        "ok": True,
        "n_tiles_sync": n_written,
        "sync_zooms": list(sync_zooms),
        "async_zooms": list(async_zooms),
        "layers": list(layers),
        "ms": round(elapsed, 1),
        "tile_cache_dir": str(TILE_CACHE_DIR),
        "complete": False,
    }
    try:
        (TILE_CACHE_DIR / "pre_render_meta.json").write_text(json.dumps(meta), encoding="utf-8")
    except OSError:
        pass
    logger.info("XYZ pre-render kicked off (%s sync tiles in %.0f ms)", n_written, elapsed)
    return meta


def load_disk_tile_png(layer: str, step: int, z: int, x: int, y: int) -> bytes | None:
    path = TILE_CACHE_DIR / str(layer).lower() / str(int(step)) / str(int(z)) / str(int(x)) / f"{int(y)}.png"
    if path.exists() and path.stat().st_size > 8:
        try:
            return path.read_bytes()
        except OSError:
            return None
    return None


def _tile_xyz_to_bbox(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2.0**z
    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0

    def _lat(yv: float) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yv / n))))

    return west, _lat(y + 1), east, _lat(y)


def _colorize_dbz(vals: np.ndarray) -> np.ndarray:
    """NVIDIA StormScope plasma radar. Transparent below 15 dBZ / NaN."""
    v = np.asarray(vals, dtype=np.float32)
    out = np.zeros(v.shape + (4,), dtype=np.uint8)
    stops = np.array([s[0] for s in _DBZ_STOPS], dtype=np.float32)
    rgb = np.array([s[1] for s in _DBZ_STOPS], dtype=np.float32)
    finite = np.isfinite(v)
    mask = finite & (v >= RADAR_DBZ_MIN)
    if not np.any(mask):
        return out
    idx = np.clip(np.searchsorted(stops, v, side="left"), 1, len(stops) - 1)
    prev = idx - 1
    span = np.maximum(stops[idx] - stops[prev], 1e-6)
    t = np.clip((v - stops[prev]) / span, 0.0, 1.0)[..., None]
    col = rgb[prev] * (1.0 - t) + rgb[idx] * t
    out[..., :3] = np.where(mask[..., None], np.clip(col, 0, 255), 0).astype(np.uint8)
    # Crisp cellular cores — sharp alpha above 15 dBZ
    strength = np.clip((v - RADAR_DBZ_MIN) / 35.0, 0.0, 1.0)
    out[..., 3] = np.where(mask, (255 * (0.45 + 0.50 * strength)).astype(np.uint8), 0)
    return out


def _tb_to_cloud_norm(tb_k: np.ndarray) -> np.ndarray:
    """Brightness temperature (K) → coldness 0..1. Clear sky Tb ≥ 272 K → 0."""
    tb = np.asarray(tb_k, dtype=np.float32)
    cold = (TB_CLEAR_K - tb) / max(1e-6, TB_CLEAR_K - TB_COLD_K)
    return np.where(np.isfinite(tb), np.clip(cold, 0.0, 1.0), 0.0).astype(np.float32)


def _colorize_cloud(vals: np.ndarray) -> np.ndarray:
    """Crisp fibrous white GOES tops; clear-sky / NaN α=0 (zero soft gray fog)."""
    raw = np.asarray(vals, dtype=np.float32)
    out = np.zeros(raw.shape + (4,), dtype=np.uint8)
    finite = np.isfinite(raw)
    # Accept either normalized coldness 0..1 or brightness temperature Kelvin
    if finite.any() and float(np.nanpercentile(raw[finite], 90)) > 150.0:
        c = _tb_to_cloud_norm(raw)
        finite = np.isfinite(c)
    else:
        c = np.where(finite, np.clip(raw, 0.0, 1.0), 0.0)
    # Sharp edge: ignore wispy fog below ~0.08 coldness
    mask = finite & (c >= 0.08)
    if not np.any(mask):
        return out
    # Power curve keeps edges fibrous (not soft gray ramps)
    t = np.clip((c - 0.08) / 0.92, 0.0, 1.0)
    t = np.power(t, 0.55)
    out[..., 0] = np.where(mask, CLOUD_RGB[0], 0).astype(np.uint8)
    out[..., 1] = np.where(mask, CLOUD_RGB[1], 0).astype(np.uint8)
    out[..., 2] = np.where(mask, CLOUD_RGB[2], 0).astype(np.uint8)
    out[..., 3] = np.where(mask, (255 * CLOUD_ALPHA_MAX * t).astype(np.uint8), 0)
    return out


def _colorize_depth(vals: np.ndarray) -> np.ndarray:
    v = np.asarray(vals, dtype=np.float32)
    out = np.zeros(v.shape + (4,), dtype=np.uint8)
    m1 = (v >= 0.02) & (v < 0.40)
    m2 = (v >= 0.40) & (v < 1.20)
    m3 = v >= 1.20
    out[m1] = (6, 182, 212, 180)
    out[m2] = (37, 99, 235, 200)
    out[m3] = (217, 70, 239, 220)
    return out


def _feather_rgba(rgba: np.ndarray, frac: float = 0.06) -> np.ndarray:
    h, w = rgba.shape[:2]
    y = np.minimum(np.arange(h), (h - 1) - np.arange(h)) / max(1, h - 1)
    x = np.minimum(np.arange(w), (w - 1) - np.arange(w)) / max(1, w - 1)
    edge = np.minimum(y[:, None], x[None, :]) / max(frac, 1e-6)
    edge = np.clip(edge, 0.0, 1.0)
    edge = edge * edge * (3.0 - 2.0 * edge)
    out = rgba.copy()
    out[..., 3] = np.clip(out[..., 3].astype(np.float32) * edge, 0, 255).astype(np.uint8)
    return out


def _feather_domain_edges(rgba: np.ndarray, *, frac: float = EDGE_FEATHER_FRAC) -> np.ndarray:
    """Smoothstep alpha ramp over ``frac`` of the canvas along every outer edge (west/north/east/south).

    Replaces the old hard transparent rim, which left faint vertical streaks at the domain border.
    """
    out = rgba.copy()
    if out.ndim != 3 or out.shape[0] < 4 or out.shape[1] < 4:
        return out
    h, w = out.shape[:2]
    ramp_x = max(2.0, frac * w)
    ramp_y = max(2.0, frac * h)
    xs = np.arange(w, dtype=np.float32)
    ys = np.arange(h, dtype=np.float32)
    tx = np.clip(np.minimum(xs, (w - 1) - xs) / ramp_x, 0.0, 1.0)
    ty = np.clip(np.minimum(ys, (h - 1) - ys) / ramp_y, 0.0, 1.0)
    tx = tx * tx * (3.0 - 2.0 * tx)
    ty = ty * ty * (3.0 - 2.0 * ty)
    weight = np.minimum(ty[:, None], tx[None, :])
    out[..., 3] = (out[..., 3].astype(np.float32) * weight).astype(np.uint8)
    return out


def _merc_y(lat_deg: np.ndarray | float) -> np.ndarray:
    return np.log(np.tan(np.pi / 4.0 + np.radians(lat_deg) / 2.0))


def _reproject_rows_to_mercator(north_up: np.ndarray) -> np.ndarray:
    """Resample a lat-linear north-up grid so rows are linear in Web Mercator y."""
    h = north_up.shape[0]
    y_n, y_s = float(_merc_y(CONUS_NORTH)), float(_merc_y(CONUS_SOUTH))
    ys = y_n + (y_s - y_n) * np.arange(h, dtype=np.float64) / max(1, h - 1)
    lat = np.degrees(2.0 * np.arctan(np.exp(ys)) - np.pi / 2.0)
    src = (CONUS_NORTH - lat) / (CONUS_NORTH - CONUS_SOUTH) * (h - 1)
    r0 = np.clip(np.floor(src).astype(np.int64), 0, h - 1)
    r1 = np.clip(r0 + 1, 0, h - 1)
    wgt = (src - r0).astype(np.float32)[:, None]
    return (north_up[r0] * (1.0 - wgt) + north_up[r1] * wgt).astype(np.float32)


def conus_layer_rgba(grid_south_up: np.ndarray, layer: str, index: int) -> np.ndarray:
    """Full-CONUS 2400×1500 RGBA for goes_ir / mrms_radar (Mercator rows, 2% edge feather)."""
    grid = np.asarray(grid_south_up, dtype=np.float32)
    up = _upsample_to_size(_north_up(grid), FRAME_OUT_HEIGHT, FRAME_OUT_WIDTH)
    up = _reproject_rows_to_mercator(up)
    if layer == "goes_ir":
        up = _sharpen_detail(up, amount=0.9)
        grain = _fbm2d(up.shape[0], up.shape[1], seed=11 + index, octaves=4, aniso_x=2.2, aniso_y=0.4)
        up = np.where(up >= 0.08, np.clip(up * (0.88 + 0.22 * grain), 0.0, 1.0), 0.0).astype(np.float32)
        return _feather_domain_edges(_colorize_cloud(up))
    up = _sharpen_detail(up, amount=0.7)
    return _feather_domain_edges(_colorize_dbz(up))


def _png_bytes(rgba: np.ndarray) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(rgba), "RGBA").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _north_up(grid: np.ndarray) -> np.ndarray:
    """Row 0 of the forecast grid is south; PNG row 0 is north."""
    return np.flipud(np.asarray(grid, dtype=np.float32))


def dbz_grid_to_png(grid: np.ndarray, *, size: int = 512) -> bytes:
    """Lanczos upsample + plasma dBZ PNG (north-up)."""
    up = _upsample_grid_4x(_north_up(grid))
    if up.shape != (size, size):
        up = _resize2d(up, size, size)
    return _png_bytes(_colorize_dbz(up))


def _sample_to_grid(
    field: np.ndarray,
    src_lons: np.ndarray,
    src_lats: np.ndarray,
    dst_lons: np.ndarray,
    dst_lats: np.ndarray,
) -> np.ndarray:
    """Bilinear sample of one 2D field onto a lon/lat mesh (lat increases with row)."""
    x = (dst_lons - float(src_lons[0])) / max(1e-6, float(src_lons[-1] - src_lons[0])) * (len(src_lons) - 1)
    y = (dst_lats - float(src_lats[0])) / max(1e-6, float(src_lats[-1] - src_lats[0])) * (len(src_lats) - 1)
    x0 = np.clip(np.floor(x).astype(np.int32), 0, len(src_lons) - 1)
    y0 = np.clip(np.floor(y).astype(np.int32), 0, len(src_lats) - 1)
    x1 = np.clip(x0 + 1, 0, len(src_lons) - 1)
    y1 = np.clip(y0 + 1, 0, len(src_lats) - 1)
    wx = (x - x0).astype(np.float32)
    wy = (y - y0).astype(np.float32)
    out = np.empty((len(dst_lats), len(dst_lons)), dtype=np.float32)
    for i in range(len(dst_lats)):
        out[i] = (
            field[y0[i], x0] * (1 - wy[i]) * (1 - wx)
            + field[y0[i], x1] * (1 - wy[i]) * wx
            + field[y1[i], x0] * wy[i] * (1 - wx)
            + field[y1[i], x1] * wy[i] * wx
        )
    return out


def nyc_flood_depth_cube(
    precip_mmhr: np.ndarray,
    lons: np.ndarray,
    lats: np.ndarray,
    *,
    n: int = 64,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """NYC depth (m) from forecast precip: 10-min runoff minus a 15 mm/hr drain."""
    precip = np.asarray(precip_mmhr, dtype=np.float32)
    src_lons = np.asarray(lons, dtype=np.float32)
    src_lats = np.asarray(lats, dtype=np.float32)
    dst_lons = np.linspace(NYC_WEST, NYC_EAST, n, dtype=np.float32)
    dst_lats = np.linspace(NYC_SOUTH, NYC_NORTH, n, dtype=np.float32)
    depth = np.zeros((precip.shape[0], n, n), dtype=np.float32)
    acc_mm = np.zeros((n, n), dtype=np.float32)
    dt_h = STEP_MINUTES / 60.0
    drain_mm = 15.0 * dt_h
    for i in range(precip.shape[0]):
        sampled = _sample_to_grid(precip[i], src_lons, src_lats, dst_lons, dst_lats)
        acc_mm = np.clip(acc_mm + sampled * dt_h * 0.85 - drain_mm, 0.0, 2500.0)
        depth[i] = acc_mm / 1000.0
    return depth, dst_lons, dst_lats


def _write_zarr_array(group: Any, name: str, data: np.ndarray) -> None:
    arr = np.ascontiguousarray(data, dtype=np.float32)
    if name in group:
        del group[name]
    created = group.create_array(name, shape=arr.shape, dtype="float32")
    created[:] = arr


def commit_stormscope_snapshot(
    payload: dict[str, Any],
    *,
    repo_path: Path | None = None,
) -> str:
    """Commit goes_ir, mrms_radar, and nyc_flood_depth on Icechunk branch ``main``."""
    import icechunk
    import zarr

    root = Path(repo_path) if repo_path is not None else ICECHUNK_REPO
    root.mkdir(parents=True, exist_ok=True)
    goes = np.asarray(payload["cloud_cover"], dtype=np.float32)
    radar = np.asarray(payload["radar_dbz"], dtype=np.float32)
    if "nyc_flood_depth" in payload:
        depth = np.asarray(payload["nyc_flood_depth"], dtype=np.float32)
    else:
        depth, _, _ = nyc_flood_depth_cube(
            np.asarray(payload["precip_mmhr"], dtype=np.float32),
            np.asarray(payload["lons"], dtype=np.float32),
            np.asarray(payload["lats"], dtype=np.float32),
        )
        payload["nyc_flood_depth"] = depth
    obs = payload.get("observation_window") or {}
    t0 = str(obs.get("t0_utc") or payload.get("valid_time_utc") or "")
    repo = icechunk.Repository.open_or_create(
        storage=icechunk.local_filesystem_storage(str(root))
    )
    session = repo.writable_session("main")
    group = zarr.open_group(store=session.store, mode="w")
    _write_zarr_array(group, "goes_ir", goes)
    _write_zarr_array(group, "mrms_radar", radar)
    _write_zarr_array(group, "nyc_flood_depth", depth)
    group.attrs["t0_utc"] = t0
    group.attrs["t_minus_10m_utc"] = str(obs.get("t_minus_10m_utc") or "")
    group.attrs["engine"] = str(payload.get("engine") or "")
    group.attrs["step_minutes"] = STEP_MINUTES
    group.attrs["n_steps"] = int(goes.shape[0])
    snapshot_id = session.commit(f"StormScope rollout {t0}")
    return str(snapshot_id)


def read_snapshot_arrays(
    snapshot_id: str,
    *,
    repo_path: Path | None = None,
) -> dict[str, np.ndarray]:
    """Open a readonly Icechunk session and read the committed StormScope arrays."""
    import icechunk
    import zarr

    root = Path(repo_path) if repo_path is not None else ICECHUNK_REPO
    repo = icechunk.Repository.open_or_create(
        storage=icechunk.local_filesystem_storage(str(root))
    )
    session = repo.readonly_session(snapshot_id=str(snapshot_id))
    group = zarr.open_group(store=session.store, mode="r")
    return {
        "goes_ir": np.asarray(group["goes_ir"], dtype=np.float32),
        "mrms_radar": np.asarray(group["mrms_radar"], dtype=np.float32),
        "nyc_flood_depth": np.asarray(group["nyc_flood_depth"], dtype=np.float32),
    }


def _upsample_to_size(grid: np.ndarray, height: int, width: int, *, sigma: float = 0.0) -> np.ndarray:
    """Sharp Lanczos upsample to fixed canvas (CONUS frames → 1800×1125). No Gaussian blur."""
    del sigma
    g = np.asarray(grid, dtype=np.float32)
    if g.ndim != 2:
        return g
    if g.shape == (height, width):
        return g
    return _resize2d(g, height, width)


def _sharpen_detail(grid: np.ndarray, *, amount: float = 0.85) -> np.ndarray:
    """High-pass detail via Lanczos pyramid (no Gaussian). Restores fibrous cloud edges."""
    g = np.asarray(grid, dtype=np.float32)
    if g.ndim != 2:
        return g
    h, w = g.shape
    low = _resize2d(_resize2d(g, max(8, h // 5), max(8, w // 5)), h, w)
    return np.clip(g + amount * (g - low), float(np.nanmin(g)), float(np.nanmax(g) if np.isfinite(g).any() else 1.0)).astype(
        np.float32
    )


def _frame_png_for_layer(payload: dict[str, Any], layer: str, index: int) -> tuple[bytes, dict[str, float]]:
    # Lock every GOES/MRMS frame to the canonical CONUS EPSG:4326 quad
    conus_bounds = {
        "west": CONUS_WEST,
        "south": CONUS_SOUTH,
        "east": CONUS_EAST,
        "north": CONUS_NORTH,
    }
    if layer == "goes_ir":
        rgba = conus_layer_rgba(np.asarray(payload["cloud_cover"][index], dtype=np.float32), layer, index)
        bounds = conus_bounds
    elif layer == "mrms_radar":
        rgba = conus_layer_rgba(np.asarray(payload["radar_dbz"][index], dtype=np.float32), layer, index)
        bounds = conus_bounds
    else:
        depth = payload.get("nyc_flood_depth")
        if depth is None:
            depth, _, _ = nyc_flood_depth_cube(payload["precip_mmhr"], payload["lons"], payload["lats"])
            payload["nyc_flood_depth"] = depth
        grid = np.asarray(depth[index], dtype=np.float32)
        rgba = _colorize_depth(_upsample_grid_4x(_north_up(grid)))
        bounds = {
            "west": NYC_WEST,
            "south": NYC_SOUTH,
            "east": NYC_EAST,
            "north": NYC_NORTH,
        }
    return _png_bytes(rgba), {k: float(bounds[k]) for k in ("west", "south", "east", "north")}


def render_snapshot_frames(payload: dict[str, Any], snapshot_id: str) -> dict[str, Any]:
    """Write every pre-rendered transparent PNG frame (one per lead, 3 layers) for one committed snapshot."""
    from concurrent.futures import ThreadPoolExecutor

    root = SNAPSHOT_ROOT / str(snapshot_id)
    leads = [int(v) for v in (payload.get("lead_minutes") or LEAD_MINUTES)]
    n = min(len(leads), int(np.asarray(payload["cloud_cover"]).shape[0]))
    leads = leads[:n]
    bounds_by_layer: dict[str, dict[str, float]] = {}
    done = {"n": 0}
    lock = threading.Lock()

    def _one(job: tuple[int, int, str]) -> None:
        index, lead, layer = job
        png, bounds = _frame_png_for_layer(payload, layer, index)
        out = root / layer / f"{int(lead):04d}.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(png)
        with lock:
            bounds_by_layer[layer] = bounds
            done["n"] += 1
            _set_pipeline(state="rendering_frames", steps_ready=done["n"] // len(_FRAME_LAYERS),
                          progress_pct=80 + int(18 * done["n"] / (n * len(_FRAME_LAYERS))))

    # nyc_flood_depth is cached on the payload by the first access — resolve it once, before threading.
    if "nyc_flood_depth" not in payload:
        depth, _, _ = nyc_flood_depth_cube(payload["precip_mmhr"], payload["lons"], payload["lats"])
        payload["nyc_flood_depth"] = depth
    jobs = [(i, lead, layer) for i, lead in enumerate(leads) for layer in _FRAME_LAYERS]
    with ThreadPoolExecutor(max_workers=int(os.environ.get("STORMSCOPE_RENDER_WORKERS", "6"))) as ex:
        list(ex.map(_one, jobs))
    obs = payload.get("observation_window") or {}
    manifest = {
        "snapshot_id": str(snapshot_id),
        "n_steps": n,
        "step_minutes": STEP_MINUTES,
        "max_lead_minutes": int(leads[-1]) if leads else 0,
        "lead_minutes": leads,
        "layers": list(_FRAME_LAYERS),
        "bounds": bounds_by_layer,
        "t_minus_10m_utc": obs.get("t_minus_10m_utc"),
        "t0_utc": obs.get("t0_utc") or payload.get("valid_time_utc"),
        "engine": payload.get("engine"),
        "inference": payload.get("inference"),
        "peak_radar_dbz": payload.get("peak_radar_dbz"),
        "nyc_peak_radar_dbz": payload.get("nyc_peak_radar_dbz"),
        "dry_clear": payload.get("dry_clear"),
        "dry_nyc": payload.get("dry_nyc"),
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def load_snapshot_frame_png(snapshot_id: str, layer: str, step: int) -> tuple[bytes, dict[str, float]]:
    key = _LAYER_ALIAS.get(str(layer).lower(), str(layer).lower())
    path = SNAPSHOT_ROOT / str(snapshot_id) / key / f"{int(step):04d}.png"
    if not path.exists():
        raise FileNotFoundError(str(path))
    # GOES / MRMS always lock to the canonical CONUS quad (no frame jump)
    if key == "nyc_flood_depth":
        bounds = {"west": NYC_WEST, "south": NYC_SOUTH, "east": NYC_EAST, "north": NYC_NORTH}
    else:
        bounds = {
            "west": CONUS_WEST,
            "south": CONUS_SOUTH,
            "east": CONUS_EAST,
            "north": CONUS_NORTH,
        }
    return path.read_bytes(), bounds


def adopt_latest_disk_snapshot() -> str | None:
    """Serve the newest COMPLETE on-disk snapshot after a restart — never run inference to do so."""
    with _LOCK:
        if _PIPELINE.get("snapshot_id") or _PIPELINE.get("running"):
            return _PIPELINE.get("snapshot_id")
    if not SNAPSHOT_ROOT.exists():
        return None
    def _is_real(d: Path) -> int:
        try:
            m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            return int(bool((m.get("inference") or {}).get("real_model")) or str(m.get("engine") or "").startswith("Earth-2 StormScope DiT"))
        except Exception:
            return 0

    # Prefer the newest snapshot produced by the real model; synthetic/test snapshots only if none exist.
    for d in sorted((p for p in SNAPSHOT_ROOT.iterdir() if p.is_dir()), key=lambda p: (_is_real(p), p.stat().st_mtime), reverse=True):
        man = d / "manifest.json"
        if not man.exists():
            continue
        try:
            m = json.loads(man.read_text(encoding="utf-8"))
        except Exception:
            continue
        ok = all((d / lyr / f"{int(lead):04d}.png").exists() for lyr in ("goes_ir", "mrms_radar") for lead in m.get("lead_minutes", []))
        if not ok or len(m.get("lead_minutes", [])) < 2:
            continue
        engine = str(m.get("engine") or "")
        inference = m.get("inference")
        if not inference:
            # Legacy snapshot (pre-provenance). Only snapshots labelled as the real DiT count as real.
            real = engine.startswith("Earth-2 StormScope DiT")
            inference = {"real_model": real, "synthetic_fallback": not real, "legacy_snapshot": True}
        with _LOCK:
            _PIPELINE.update(
                {
                    "state": "ready",
                    "progress_pct": 100,
                    "snapshot_id": d.name,
                    "steps_ready": len(m["lead_minutes"]),
                    "n_steps": len(m["lead_minutes"]),
                    "lead_minutes": [int(v) for v in m["lead_minutes"]],
                    "running": False,
                    "engine": engine,
                    "inference": inference,
                    "t0_utc": m.get("t0_utc"),
                    "t_minus_10m_utc": m.get("t_minus_10m_utc"),
                    "observation_window": {"t0_utc": m.get("t0_utc"), "t_minus_10m_utc": m.get("t_minus_10m_utc")},
                }
            )
        logger.info("adopted on-disk nowcast snapshot %s (%s)", d.name, engine[:60])
        return d.name
    return None


def nowcast_status_dict() -> dict[str, Any]:
    """Telemetry for the live desk. Serving snapshot stays put while a reload runs."""
    with _LOCK:
        pipe = dict(_PIPELINE)
        payload = _STATE.get("payload")
    serving = str(pipe.get("snapshot_id") or "") or None
    obs = pipe.get("observation_window") if pipe.get("running") and pipe.get("observation_window") else None
    if obs is None and isinstance(payload, dict):
        obs = payload.get("observation_window") or {}
    obs = obs or {}
    n_serv = int(pipe.get("n_steps") or N_STEPS)
    lead_serv = list(pipe.get("lead_minutes") or LEAD_MINUTES[:n_serv])
    steps_ready = n_serv if serving else int(pipe.get("steps_ready") or 0)
    out: dict[str, Any] = {
        "ok": True,
        "state": pipe.get("state") or "idle",
        "progress_pct": int(pipe.get("progress_pct") or 0),
        "snapshot_id": serving,
        "observation_window": obs,
        "t_minus_10m_utc": obs.get("t_minus_10m_utc") or pipe.get("t_minus_10m_utc"),
        "t0_utc": obs.get("t0_utc") or pipe.get("t0_utc"),
        "steps_ready": steps_ready,
        "running": bool(pipe.get("running")),
        "error": pipe.get("error"),
        "n_steps": n_serv,
        "step_minutes": STEP_MINUTES,
        "max_lead_minutes": int(lead_serv[-1]) if lead_serv else 0,
        "lead_minutes": lead_serv,
        "bounds": {
            "west": CONUS_WEST,
            "south": CONUS_SOUTH,
            "east": CONUS_EAST,
            "north": CONUS_NORTH,
        },
        "coordinates": [list(c) for c in CONUS_COORDINATES],
    }
    out["engine"] = pipe.get("engine")
    out["inference"] = pipe.get("inference")
    if isinstance(payload, dict):
        out.update(
            {
                "engine": payload.get("engine"),
                "inference": payload.get("inference"),
                "peak_radar_dbz": payload.get("peak_radar_dbz"),
                "nyc_peak_radar_dbz": payload.get("nyc_peak_radar_dbz"),
                "peak_hour": payload.get("peak_hour"),
                "peak_step": payload.get("peak_step"),
                "dry_clear": payload.get("dry_clear"),
                "dry_nyc": payload.get("dry_nyc"),
                "latency_ms": payload.get("latency_ms"),
                "valid_time_utc": payload.get("valid_time_utc"),
                "skill_window_hours": payload.get("skill_window_hours"),
                "obs_window_minutes": payload.get("obs_window_minutes"),
                "tile_cache": payload.get("tile_cache"),
                "bounds": {
                    "west": CONUS_WEST,
                    "south": CONUS_SOUTH,
                    "east": CONUS_EAST,
                    "north": CONUS_NORTH,
                },
                "coordinates": [list(c) for c in CONUS_COORDINATES],
                "cached": bool(payload.get("cached")),
            }
        )
        if not pipe.get("running"):
            out["observation_window"] = payload.get("observation_window") or obs
            out["t_minus_10m_utc"] = (out["observation_window"] or {}).get("t_minus_10m_utc")
            out["t0_utc"] = (out["observation_window"] or {}).get("t0_utc") or payload.get("valid_time_utc")
            out["snapshot_id"] = payload.get("snapshot_id") or serving
    return out


def request_nowcast_reload() -> dict[str, Any]:
    """Start a background rollout. The last ready snapshot keeps serving."""
    with _LOCK:
        if _PIPELINE.get("running"):
            pass
        else:
            _PIPELINE["running"] = True
            _PIPELINE["state"] = "fetching_obs"
            _PIPELINE["progress_pct"] = 3
            _PIPELINE["error"] = None

            def _job() -> None:
                try:
                    from forcing.live_stormscope import fetch_live_nyc_conditions

                    cond = fetch_live_nyc_conditions(allow_network=True)
                    payload = generate_nowcast_frames(conditions=cond, force_refresh=True)
                    sid = str(payload.get("snapshot_id") or _PIPELINE.get("snapshot_id") or "latest")
                    # (XYZ tile warming dropped: playback uses pre-rendered PNG ImageSources, and warming cost ≤40 s)
                    _ = sid
                    _set_pipeline(state="ready", progress_pct=100, running=False)
                except Exception as exc:
                    logger.exception("nowcast reload failed")
                    with _LOCK:
                        _PIPELINE["running"] = False
                        _PIPELINE["error"] = str(exc)[:240]
                        _PIPELINE["state"] = "ready" if _PIPELINE.get("snapshot_id") else "idle"

            threading.Thread(target=_job, name="stormscope-reload", daemon=True).start()
    return nowcast_status_dict()


class StormScopeInferenceError(RuntimeError):
    """Real earth2studio StormScope inference failed. There is deliberately NO synthetic fallback."""


def _valid_data_weight(valid: np.ndarray, *, erode_px: int = 3, sigma_px: float = 5.0) -> np.ndarray:
    """Smooth 0..1 weight that falls to 0 at the edge of the observed swath (valid = finite input).

    Multiplying the forecast by this removes the hard straight edge where real GOES/MRMS data stops.
    """
    from scipy.ndimage import binary_erosion, gaussian_filter

    v = np.asarray(valid, dtype=bool)
    # border_value=0: the model-domain rectangle edge is tapered too, not just interior swath gaps
    core = binary_erosion(v, iterations=max(1, erode_px), border_value=0)
    return np.clip(gaussian_filter(core.astype(np.float32), sigma=sigma_px), 0.0, 1.0)


class _CanvasRegridder:
    """Inverse-distance (k=4) regrid of the model's curvilinear grid onto the regular CONUS lat/lon canvas.

    Built once per rollout from the model's own 2-D latitudes/longitudes (longitudes normalised to
    −180..180; earth2studio returns 0..360). Canvas pixels outside the model domain stay exactly 0.
    """

    def __init__(self, lat2d: np.ndarray, lon2d: np.ndarray, *, max_dist_deg: float = 0.07, k: int = 4):
        from scipy.spatial import cKDTree

        lat2d = np.asarray(lat2d, dtype=np.float64)
        lon2d = ((np.asarray(lon2d, dtype=np.float64) + 180.0) % 360.0) - 180.0
        self.shape = lat2d.shape
        lat0 = float(np.nanmean(lat2d))
        self._cos = math.cos(math.radians(lat0))
        south, north = float(np.nanmin(lat2d)), float(np.nanmax(lat2d))
        west, east = float(np.nanmin(lon2d)), float(np.nanmax(lon2d))
        self.bounds = {"south": south, "north": north, "west": west, "east": east}
        lons_c = np.linspace(CONUS_WEST, CONUS_EAST, FRAME_PNG_WIDTH, dtype=np.float64)
        lats_c = np.linspace(CONUS_SOUTH, CONUS_NORTH, FRAME_PNG_HEIGHT, dtype=np.float64)
        xi = np.where((lons_c >= west) & (lons_c <= east))[0]
        yi = np.where((lats_c >= south) & (lats_c <= north))[0]
        self.x0, self.x1 = int(xi.min()), int(xi.max()) + 1
        self.y0, self.y1 = int(yi.min()), int(yi.max()) + 1
        LON, LAT = np.meshgrid(lons_c[self.x0 : self.x1], lats_c[self.y0 : self.y1])
        tree = cKDTree(np.column_stack([lon2d.ravel() * self._cos, lat2d.ravel()]))
        dist, idx = tree.query(
            np.column_stack([LON.ravel() * self._cos, LAT.ravel()]), k=k, distance_upper_bound=max_dist_deg
        )
        n = lat2d.size
        valid = idx < n
        idx = np.where(valid, idx, 0)
        w = np.where(valid, 1.0 / (dist + 0.01), 0.0)
        wsum = w.sum(axis=1, keepdims=True)
        self.idx = idx.astype(np.int64)
        self.w = np.where(wsum > 0, w / np.maximum(wsum, 1e-12), 0.0).astype(np.float32)
        self.inside = (valid[:, 0]).reshape(LON.shape)

    def __call__(self, field: np.ndarray) -> np.ndarray:
        """model-grid field (H,W) → full CONUS canvas (FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), zeros outside the domain."""
        flat = np.asarray(field, dtype=np.float32).ravel()
        sub = (flat[self.idx] * self.w).sum(axis=1).reshape(self.y1 - self.y0, self.x1 - self.x0)
        sub = np.where(self.inside, sub, 0.0)
        out = np.zeros((FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), dtype=np.float32)
        out[self.y0 : self.y1, self.x0 : self.x1] = sub
        return out


PATCH_TAPER_DEG = 1.5  # cosine blend width between the 3 km model patch and the CONUS observation background


def _canvas_axes() -> tuple[np.ndarray, np.ndarray]:
    return (
        np.linspace(CONUS_WEST, CONUS_EAST, FRAME_PNG_WIDTH, dtype=np.float64),
        np.linspace(CONUS_SOUTH, CONUS_NORTH, FRAME_PNG_HEIGHT, dtype=np.float64),
    )


def _regular_grid_to_canvas(field: np.ndarray, lat1d: np.ndarray, lon1d: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Separable bilinear resample of a regular lat/lon grid (e.g. MRMS 0.01°) onto the CONUS canvas."""
    lat = np.asarray(lat1d, dtype=np.float64).ravel()
    lon = ((np.asarray(lon1d, dtype=np.float64).ravel() + 180.0) % 360.0) - 180.0
    f = np.asarray(field, dtype=np.float32)
    if lat[0] > lat[-1]:
        lat, f = lat[::-1], f[::-1]
    if lon[0] > lon[-1]:
        lon, f = lon[::-1], f[:, ::-1]
    lons_c, lats_c = _canvas_axes()
    inb_y = (lats_c >= lat[0]) & (lats_c <= lat[-1])
    inb_x = (lons_c >= lon[0]) & (lons_c <= lon[-1])
    fy = np.interp(lats_c, lat, np.arange(lat.size))
    fx = np.interp(lons_c, lon, np.arange(lon.size))
    y0 = np.clip(np.floor(fy).astype(np.int64), 0, lat.size - 2); wy = (fy - y0).astype(np.float32)[:, None]
    x0 = np.clip(np.floor(fx).astype(np.int64), 0, lon.size - 2); wx = (fx - x0).astype(np.float32)[None, :]
    f = np.nan_to_num(f, nan=0.0)
    tmp = f[y0] * (1.0 - wy) + f[y0 + 1] * wy              # (H_out, W_in)
    out = tmp[:, x0] * (1.0 - wx) + tmp[:, x0 + 1] * wx    # (H_out, W_out)
    valid = inb_y[:, None] & inb_x[None, :]
    return np.where(valid, out, 0.0).astype(np.float32), valid


def _swath_to_canvas(field: np.ndarray, lat2d: np.ndarray, lon2d: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Splat a native geostationary swath onto the canvas (count-weighted), then fill pin-holes with a 5×5 mean."""
    from scipy.ndimage import uniform_filter

    H, W = FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH
    lat = np.asarray(lat2d, dtype=np.float64)
    lon = ((np.asarray(lon2d, dtype=np.float64) + 180.0) % 360.0) - 180.0
    val = np.asarray(field, dtype=np.float64)
    iy = np.rint((lat - CONUS_SOUTH) / (CONUS_NORTH - CONUS_SOUTH) * (H - 1))
    ix = np.rint((lon - CONUS_WEST) / (CONUS_EAST - CONUS_WEST) * (W - 1))
    ok = np.isfinite(iy) & np.isfinite(ix) & np.isfinite(val) & (iy >= 0) & (iy < H) & (ix >= 0) & (ix < W)
    flat = (iy[ok].astype(np.int64) * W + ix[ok].astype(np.int64))
    ssum = np.bincount(flat, weights=val[ok], minlength=H * W).reshape(H, W)
    cnt = np.bincount(flat, minlength=H * W).reshape(H, W).astype(np.float64)
    s5, c5 = uniform_filter(ssum, 5, mode="constant"), uniform_filter(cnt, 5, mode="constant")
    out = np.where(cnt > 0, ssum / np.maximum(cnt, 1), np.where(c5 > 1e-9, s5 / np.maximum(c5, 1e-9), 0.0))
    return out.astype(np.float32), (c5 > 1e-9)


def _build_conus_background(
    goes_tb: np.ndarray, goes_lat: np.ndarray, goes_lon: np.ndarray,
    mrms_refc: np.ndarray | None, mrms_lat: np.ndarray | None, mrms_lon: np.ndarray | None,
) -> dict[str, np.ndarray]:
    """Real t0 GOES-19 + MRMS observation on the full CONUS canvas (swath edges tapered by valid-data mask)."""
    cloud_raw = _tb_to_cloud_norm(goes_tb)
    cloud, cvalid = _swath_to_canvas(cloud_raw, goes_lat, goes_lon)
    cloud = np.where(cloud < 0.08, 0.0, cloud) * _valid_data_weight(cvalid, erode_px=6, sigma_px=10.0)
    if mrms_refc is not None:
        radar, rvalid = _regular_grid_to_canvas(mrms_refc, mrms_lat, mrms_lon)
        radar = np.where(np.isfinite(radar), np.clip(radar, 0, 75), 0.0)
        radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar) * _valid_data_weight(rvalid, erode_px=6, sigma_px=10.0)
    else:
        radar = np.zeros_like(cloud)
    return {"cloud": cloud.astype(np.float32), "radar": radar.astype(np.float32)}


def _cosine_patch_weight(regrid: "_CanvasRegridder", taper_deg: float = PATCH_TAPER_DEG) -> np.ndarray:
    """1 deep inside the model patch → 0 at its edge, over ``taper_deg`` degrees, with a raised-cosine ramp."""
    from scipy.ndimage import distance_transform_edt

    dlon = (CONUS_EAST - CONUS_WEST) / (FRAME_PNG_WIDTH - 1)
    dlat = (CONUS_NORTH - CONUS_SOUTH) / (FRAME_PNG_HEIGHT - 1)
    # edge-pad so the patch running off the canvas (east of −66°) is not treated as a boundary
    inside = np.pad(regrid.inside, 1, mode="edge")
    d = distance_transform_edt(inside, sampling=(dlat, dlon))[1:-1, 1:-1]
    t = np.clip(d / max(taper_deg, 1e-6), 0.0, 1.0)
    w_win = (0.5 * (1.0 - np.cos(np.pi * t))).astype(np.float32)
    w = np.zeros((FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), dtype=np.float32)
    w[regrid.y0 : regrid.y1, regrid.x0 : regrid.x1] = w_win
    return w


def _drop_compiled_graphs() -> None:
    """Free torch.compile / CUDA-graph private pools so they cannot pin VRAM after inference."""
    try:
        import torch

        try:
            from torch._inductor import cudagraph_trees

            cudagraph_trees.reset_cudagraph_trees()
        except Exception:
            pass
        torch._dynamo.reset()
    except Exception:
        pass


def _env_flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


def inference_preset() -> dict[str, Any]:
    """Interactive (default) vs full-horizon StormScope settings.

    * ``interactive_3h`` — 18 autoregressive steps → 19 frames (0 → +3 h), bfloat16 autocast,
      EDM ``num_steps`` = ``STORMSCOPE_EDM_STEPS`` (default 8) for non-flash variants.
    * ``full_horizon_6h`` — ``STORMSCOPE_FULL_HORIZON=1``: 36 steps → 37 frames (0 → +6 h), library defaults.

    ``torch.compile`` is ON by default (``STORMSCOPE_COMPILE=0`` to disable): un-compiled, NATTEN's
    FlexAttention path runs un-fused (~33 s/step, 22 GB); compiled it is ~1 s/step and ~7 GB.

    NOTE: the distilled ``3km_10min_flash`` variant ignores ``num_steps`` (fixed 5 + 7 network calls per
    step), so the EDM step count only takes effect when a non-flash variant is loaded.
    """
    if _env_flag("STORMSCOPE_FULL_HORIZON"):
        return {
            "name": "full_horizon_6h",
            "steps": N_STEPS - 1,
            "candidates": ("3km_10min_flash", "3km_10min"),
            "edm_steps": None,
            "compile": _env_flag("STORMSCOPE_COMPILE", True),
        }
    cands = tuple(c.strip() for c in os.environ.get("STORMSCOPE_FAST_MODELS", "3km_10min_flash,3km_10min").split(",") if c.strip())
    return {
        "name": "interactive_3h",
        "steps": int(os.environ.get("STORMSCOPE_FAST_STEPS", "18")),
        "candidates": cands,
        "edm_steps": int(os.environ.get("STORMSCOPE_EDM_STEPS", "8")),
        "compile": _env_flag("STORMSCOPE_COMPILE", True),
    }


def _try_earth2_dit_rollout(grid_n: int = 96) -> dict[str, Any]:
    """Real earth2studio StormScope GOES+MRMS 10-min rollout (0 → +6h, 36 autoregressive steps).

    Returns the model output plus an ``inference`` provenance block. Raises
    :class:`StormScopeInferenceError` on any failure — callers must NOT substitute synthetic fields.
    """
    _enable_flex_natten()
    info = stormscope_available()
    if not info.get("ready_for_dit"):
        raise StormScopeInferenceError(
            "StormScope not ready: "
            + str({k: info.get(k) for k in ("cuda", "natten", "stormscope_classes", "physicsnemo", "ready_for_dit")})
        )
    t_wall0 = time.perf_counter()
    preset = inference_preset()
    n_fc_steps = int(max(1, min(N_STEPS - 1, int(preset["steps"]))))
    # Every GPU-resident object is pre-bound so the ``finally`` below can always drop it (VRAM must return
    # to the allocator for Cosmos-Reason2-2B / cuOpt even when inference raises half-way).
    goes_model = mrms_model = x = x_mrms = x_radar = x_g0 = y = y_mrms = y_pred = y_mrms_pred = None
    prev_autocast = None
    try:
        import torch
        from earth2studio.data import GOES, MRMS, fetch_data
        from earth2studio.models.px.stormscope import StormScopeBase, StormScopeGOES, StormScopeMRMS

        device = torch.device("cuda:0")
        torch.cuda.reset_peak_memory_stats()
        prev_autocast = torch.get_autocast_dtype("cuda")
        # earth2studio runs its DiT under torch.autocast(enabled=amp) whose CUDA default is float16 —
        # force bfloat16 explicitly (restored in ``finally`` so other models in-process are unaffected).
        torch.set_autocast_dtype("cuda", torch.bfloat16)
        autocast_dtype = str(torch.get_autocast_dtype("cuda")).replace("torch.", "")
        # Ensure FlexAttention gate + PhysicsNeMo are present before load_model
        _enable_flex_natten()
        try:
            import physicsnemo  # noqa: F401
        except Exception as exc:
            raise RuntimeError(f"nvidia-physicsnemo required for StormScope DiT: {exc}") from exc
        package = StormScopeBase.load_default_package()
        t_load0 = time.perf_counter()
        # Prefer flash (lower VRAM); fall back to baseline 3km_10min DiT
        goes_model = None
        model_name = "3km_10min_flash"
        last_load_err: Exception | None = None
        for candidate in preset["candidates"]:
            try:
                _enable_flex_natten()
                goes_model = StormScopeGOES.load_model(
                    package=package, model_name=candidate, amp=True, compile=bool(preset["compile"])
                ).to(device)
                model_name = candidate
                break
            except Exception as exc:
                last_load_err = exc
                logger.warning("StormScopeGOES load_model(%s) failed: %s", candidate, exc)
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass
        if goes_model is None:
            raise RuntimeError(f"StormScopeGOES load failed: {last_load_err}")
        goes_model.eval()
        # Northeast & Mid-Atlantic crop (flash set_domain): 36–46°N, −82–−68°W
        region = (36.0, 46.0, -82.0, -68.0)
        if "flash" in model_name:
            goes_model = goes_model.set_domain(*region, padding=5)
        torch.cuda.empty_cache()

        mrms_model = StormScopeMRMS.load_model(
            package=package,
            model_name=model_name,
            conditioning_data_source=GOES(satellite="goes19", scan_mode="C"),
            amp=True,
            compile=bool(preset["compile"]),
        ).to(device)
        mrms_model.eval()
        if "flash" in model_name:
            mrms_model = mrms_model.set_domain(*region, padding=5)
        torch.cuda.empty_cache()
        edm_steps_used = None
        if "flash" not in model_name and preset.get("edm_steps"):
            # Real EDM step reduction (flash ignores this: it is a fixed-NFE distilled sampler).
            edm_steps_used = int(preset["edm_steps"])
            for _m in (goes_model, mrms_model):
                _m.sampler_args = {"num_steps": edm_steps_used, "S_churn": 0}
        load_s = time.perf_counter() - t_load0
        t_fetch0 = time.perf_counter()

        # Newest complete 6-frame 10-minute observation window ending at latest :00/:10/...
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        minute = (now.minute // 10) * 10
        valid = now.replace(minute=minute) - timedelta(minutes=10)  # complete scan lag
        # Explicit t−10m and t0 conditioning timestamps (Earthmover complete-window gate)
        t0_obs = valid
        t_m10 = valid - timedelta(minutes=10)
        obs_window = {
            "t_minus_10m_utc": t_m10.isoformat(),
            "t0_utc": t0_obs.isoformat(),
            "valid_time_utc": valid.isoformat(),
            "window_minutes": list(OBS_WINDOW_MINUTES),
        }
        start_date = [np.datetime64(valid.replace(tzinfo=None))]

        goes_ds = GOES(satellite="goes19", scan_mode="C", verbose=False)
        goes_lat, goes_lon = GOES.grid(satellite="goes19", scan_mode="C")
        goes_model.build_input_interpolator(goes_lat, goes_lon)
        in_coords = goes_model.input_coords()
        variables = np.array(in_coords["variable"])

        x, x_coords = fetch_data(
            goes_ds,
            time=start_date,
            variable=variables,
            lead_time=in_coords["lead_time"],
            device=device,
        )
        goes_qc = _observation_window_complete(x, name="StormScopeGOES")
        if not goes_qc.get("ok"):
            raise RuntimeError(
                f"GOES observation window incomplete ({obs_window['t_minus_10m_utc']}→"
                f"{obs_window['t0_utc']}): {goes_qc}"
            )
        mrms = MRMS(verbose=False)
        mrms_in = mrms_model.input_coords()
        radar_vars = np.array([v for v in mrms_model.variables if v not in set(getattr(mrms_model, "glm_variables", []))])
        x_radar, x_coords_radar = fetch_data(
            mrms,
            time=start_date,
            variable=radar_vars,
            lead_time=mrms_in["lead_time"],
            device=device,
        )
        bg_mrms = bg_mrms_lat = bg_mrms_lon = None
        try:  # raw (pre-interpolation) MRMS REFC at t0 for the CONUS background
            _raw = x_radar.detach().float().cpu().numpy()
            _vi = list(radar_vars).index("refc")
            bg_mrms = _raw[0, -1, _vi] if _raw.ndim == 5 else _raw.reshape(-1, *_raw.shape[-2:])[-1]
            bg_mrms_lat, bg_mrms_lon = np.asarray(x_coords_radar["lat"]), np.asarray(x_coords_radar["lon"])
        except Exception as exc:
            logger.warning("MRMS background capture failed (radar background will be empty): %s", exc)
        mrms_model.build_input_interpolator(x_coords_radar["lat"], x_coords_radar["lon"])
        mrms_model.build_conditioning_interpolator(goes_lat, goes_lon)
        x_radar = mrms_model.input_interp(x_radar)
        mrms_qc = _observation_window_complete(x_radar, name="StormScopeMRMS")
        if not mrms_qc.get("ok"):
            raise RuntimeError(
                f"MRMS observation window incomplete ({obs_window['t_minus_10m_utc']}→"
                f"{obs_window['t0_utc']}): {mrms_qc}"
            )
        obs_window["goes_qc"] = goes_qc
        obs_window["mrms_qc"] = mrms_qc
        _set_pipeline(
            state="running_dit",
            progress_pct=38,
            observation_window=obs_window,
            t_minus_10m_utc=obs_window.get("t_minus_10m_utc"),
            t0_utc=obs_window.get("t0_utc"),
        )
        logger.info(
            "StormScope complete obs window %s → %s (GOES cov=%.3f MRMS cov=%.3f)",
            obs_window["t_minus_10m_utc"],
            obs_window["t0_utc"],
            float(goes_qc.get("t0_coverage") or 0),
            float(mrms_qc.get("t0_coverage") or 0),
        )
        # Optional GLM — skip if fetch fails
        try:
            glm_coords = mrms_in.copy()
            glm_coords["time"] = np.array(start_date)
            x_glm, _ = mrms_model.fetch_glm(glm_coords, device=device)
            x_mrms = torch.cat([x_radar, x_glm], dim=2).to(dtype=torch.float32)
        except Exception:
            # Pad zeros for GLM channel(s)
            n_glm = len(getattr(mrms_model, "glm_variables", ["glm_density"]))
            pad = torch.zeros(
                (*x_radar.shape[:2], n_glm, *x_radar.shape[-2:]),
                device=device,
                dtype=torch.float32,
            )
            x_mrms = torch.cat([x_radar, pad], dim=2)

        x_coords_mrms = x_coords_radar.copy()
        x_coords_mrms["variable"] = np.array(mrms_model.variables)
        x_coords_mrms.pop("lat", None)
        x_coords_mrms.pop("lon", None)
        x_coords_mrms["y"] = mrms_model.y
        x_coords_mrms["x"] = mrms_model.x

        if x.dim() == 5:
            x = x.unsqueeze(0)
            x_coords["batch"] = np.arange(1)
            x_coords.move_to_end("batch", last=False)
        if x_mrms.dim() == 5:
            x_mrms = x_mrms.unsqueeze(0)
            x_coords_mrms["batch"] = np.arange(1)
            x_coords_mrms.move_to_end("batch", last=False)

        x = x.to(dtype=torch.float32)
        x_mrms = x_mrms.to(dtype=torch.float32)

        fetch_s = time.perf_counter() - t_fetch0
        cloud_frames: list[np.ndarray] = []
        radar_frames: list[np.ndarray] = []
        lat_out = goes_model.latitudes.detach().cpu().numpy()
        lon_out = goes_model.longitudes.detach().cpu().numpy()

        # T+0 from latest observation window frame
        with torch.inference_mode():
            abi_idx = list(goes_model.variables).index("abi13c") if "abi13c" in list(goes_model.variables) else 0
            refc_idx = list(mrms_model.variables).index("refc")
            # Observation at end of window
            # t=0 must live on the SAME model grid as every forecast step (raw GOES is the native 2 km grid).
            bg_goes_tb = x[0, 0, -1, list(goes_model.variables).index("abi13c") if "abi13c" in list(goes_model.variables) else 0].detach().float().cpu().numpy()
            x_g0, _ = goes_model.prep_input(x, x_coords)
            goes0 = x_g0[0, 0, -1, abi_idx].detach().float().cpu().numpy()
            cloud0 = _tb_to_cloud_norm(goes0)
            # Real-observation swath masks from the model's own interpolator → feather instead of hard diagonal edges
            w_cloud = _valid_data_weight(goes_model.valid_mask.detach().cpu().numpy().astype(bool))
            radar0 = x_mrms[0, 0, -1, refc_idx].detach().float().cpu().numpy()
            w_radar = _valid_data_weight(mrms_model.valid_mask.detach().cpu().numpy().astype(bool))
            logger.info(
                "StormScope grids: goes_t0=%s goes_valid=%.3f mrms_t0=%s mrms_valid=%.3f",
                goes0.shape, float((w_cloud > 0.5).mean()), radar0.shape, float((w_radar > 0.5).mean()),
            )
            radar0 = np.where(np.isfinite(radar0), np.clip(radar0, 0, 75), 0).astype(np.float32)
            radar0[radar0 < RADAR_DBZ_MIN] = 0
            # Keep DiT output at native ~3 km CONUS canvas (never collapse to 96²)
            cloud_frames.append((cloud0 * w_cloud).astype(np.float32))
            radar_frames.append((np.where(np.isfinite(radar0), np.clip(radar0, 0, 75), 0) * w_radar).astype(np.float32))
            t_roll0 = time.perf_counter()
            step_times: list[float] = []
            goes_times: list[float] = []
            mrms_times: list[float] = []

            y, y_coords = x, x_coords
            y_mrms, y_coords_mrms = x_mrms, x_coords_mrms
            # 36 autoregressive 10-minute steps
            for step in range(n_fc_steps):
                t_step0 = time.perf_counter()
                y_pred, y_pred_coords = goes_model(y, y_coords)
                torch.cuda.synchronize()
                t_goes_done = time.perf_counter()
                y_mrms_pred, y_coords_mrms_pred = mrms_model.call_with_conditioning(
                    y_mrms, y_coords_mrms, conditioning=y, conditioning_coords=y_coords
                )
                torch.cuda.synchronize()
                goes_times.append(t_goes_done - t_step0)
                mrms_times.append(time.perf_counter() - t_goes_done)
                g = y_pred[0, 0, 0, abi_idx].detach().float().cpu().numpy()
                c = _tb_to_cloud_norm(g)
                r = y_mrms_pred[0, 0, 0, refc_idx].detach().float().cpu().numpy()
                r = np.where(np.isfinite(r), np.clip(r, 0, 75), 0).astype(np.float32)
                r[r < RADAR_DBZ_MIN] = 0
                cloud_frames.append((c * w_cloud).astype(np.float32))
                radar_frames.append((r * w_radar).astype(np.float32))
                y, y_coords = goes_model.next_input(y_pred, y_pred_coords, y, y_coords)
                y_mrms, y_coords_mrms = mrms_model.next_input(
                    y_mrms_pred, y_coords_mrms_pred, y_mrms, y_coords_mrms
                )
                step_times.append(time.perf_counter() - t_step0)
                logger.info(
                    "StormScope step %d/%d (+%dm) %.2fs (goes %.2fs, mrms %.2fs)",
                    step + 1, n_fc_steps, (step + 1) * STEP_MINUTES, step_times[-1], goes_times[-1], mrms_times[-1],
                )
                _set_pipeline(
                    state="running_dit",
                    progress_pct=40 + int(30 * (step + 1) / n_fc_steps),
                    steps_ready=step + 1,
                )
                if step % 6 == 5:
                    torch.cuda.empty_cache()
            rollout_s = time.perf_counter() - t_roll0

        goes_cls = f"{type(goes_model).__module__}.{type(goes_model).__name__}"
        mrms_cls = f"{type(mrms_model).__module__}.{type(mrms_model).__name__}"
        # ── Release every GPU tensor NOW (before the CPU-side regrid/composite) so Cosmos/cuOpt get the VRAM back
        vram_peak_gb = torch.cuda.max_memory_allocated() / 1e9
        goes_model = mrms_model = x = x_mrms = x_radar = x_g0 = y = y_mrms = y_pred = y_mrms_pred = None
        y_coords = y_coords_mrms = y_pred_coords = y_coords_mrms_pred = x_coords = x_coords_mrms = None
        _drop_compiled_graphs()
        gc.collect()
        torch.cuda.empty_cache()
        free_b, total_b = torch.cuda.mem_get_info()
        vram_after_release_gb = (total_b - free_b) / 1e9
        logger.info("StormScope GPU released: peak %.1f GB → %.2f GB in use after release", vram_peak_gb, vram_after_release_gb)

        # Regrid every frame from the model's curvilinear grid onto the regular CONUS lat/lon canvas.
        lat_out = np.asarray(lat_out)
        if lat_out.shape != np.asarray(cloud_frames[0]).shape:
            raise StormScopeInferenceError(f"model lat/lon grid {lat_out.shape} != output {cloud_frames[0].shape}")
        regrid = _CanvasRegridder(lat_out, lon_out)
        t_comp0 = time.perf_counter()
        w_patch = _cosine_patch_weight(regrid)  # 1 deep in the 3 km patch → 0 at its edge (cosine, PATCH_TAPER_DEG)
        try:
            bg = _build_conus_background(bg_goes_tb, goes_lat, goes_lon, bg_mrms, bg_mrms_lat, bg_mrms_lon)
            bg_ok = True
        except Exception as exc:  # background is cosmetic context; never mask a failure silently
            logger.warning("CONUS observation background unavailable (%s) — patch only, edge tapered to transparent", exc)
            bg = {"cloud": np.zeros((FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), np.float32), "radar": np.zeros((FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), np.float32)}
            bg_ok = False
        cloud = np.empty((len(cloud_frames), FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), dtype=np.float32)
        radar = np.empty_like(cloud)
        one_minus_w = 1.0 - w_patch
        for _i, (_cf, _rf) in enumerate(zip(cloud_frames, radar_frames)):
            cloud[_i] = w_patch * regrid(_cf) + one_minus_w * bg["cloud"]
            radar[_i] = w_patch * regrid(_rf) + one_minus_w * bg["radar"]
        cloud = np.where(cloud < 0.08, 0.0, cloud).astype(np.float32)
        radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar).astype(np.float32)
        composite_s = time.perf_counter() - t_comp0
        precip = _precip_from_dbz(radar)
        ne_south, ne_north = regrid.bounds["south"], regrid.bounds["north"]
        ne_west, ne_east = regrid.bounds["west"], regrid.bounds["east"]
        lons = np.linspace(CONUS_WEST, CONUS_EAST, FRAME_PNG_WIDTH, dtype=np.float32)
        lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, FRAME_PNG_HEIGHT, dtype=np.float32)
        logger.info(
            "StormScope regridded to CONUS canvas: domain lat %.2f..%.2f lon %.2f..%.2f, cloud cov %.1f%% radar max %.1f dBZ",
            ne_south, ne_north, ne_west, ne_east, 100.0 * float((cloud[0] > 0.08).mean()), float(radar.max()),
        )
        return {
            "engine": f"Earth-2 StormScope DiT ({model_name}) cuda:0 {autocast_dtype} · {preset['name']} · {n_fc_steps + 1} frames",
            "inference": {
                "real_model": True,
                "synthetic_fallback": False,
                "goes_model_class": goes_cls,
                "mrms_model_class": mrms_cls,
                "model_name": model_name,
                "checkpoint": str(getattr(package, "root", None) or package),
                "device": "cuda:0",
                "device_name": torch.cuda.get_device_name(0),
                "precision": f"{autocast_dtype} autocast (amp=True)",
                "autocast_dtype": autocast_dtype,
                "preset": preset["name"],
                "edm_steps": edm_steps_used,
                "edm_steps_note": (
                    f"EDM num_steps={edm_steps_used}" if edm_steps_used
                    else "n/a — distilled flash sampler uses a fixed 5 (GOES) + 7 (MRMS) network calls per step"
                    if "flash" in model_name else "library default"
                ),
                "n_steps": n_fc_steps + 1,
                "max_lead_minutes": n_fc_steps * STEP_MINUTES,
                "vram_peak_gb": round(vram_peak_gb, 2),
                "vram_after_release_gb": round(vram_after_release_gb, 2),
                "composite": {
                    "patch_native": "3 km StormScope (model patch)",
                    "background": (
                        "GOES-19 ABI C13 + MRMS REFC at t0 (observation held constant — NOT a forecast) outside the patch"
                        if bg_ok else "none (background unavailable)"
                    ),
                    "blend": f"raised-cosine, {PATCH_TAPER_DEG}° border taper",
                    "composite_s": round(composite_s, 2),
                },
                "step_minutes": STEP_MINUTES,
                "initial_conditions": "GOES-19 ABI C13 + MRMS REFC + GLM, 6-frame 10-min window",
                "t0_utc": obs_window.get("t0_utc"),
                "domain": {"south": float(ne_south), "north": float(ne_north), "west": float(ne_west), "east": float(ne_east)},
                "per_step_goes_s": round(float(np.mean(goes_times)), 3) if goes_times else None,
                "per_step_mrms_s": round(float(np.mean(mrms_times)), 3) if mrms_times else None,
                "load_s": round(load_s, 2),
                "fetch_s": round(fetch_s, 2),
                "rollout_s": round(rollout_s, 2),
                "per_step_s": round(float(np.mean(step_times)), 3) if step_times else None,
                "total_s": round(time.perf_counter() - t_wall0, 2),
            },
            "radar_dbz": radar,
            "cloud_cover": cloud,
            "precip_mmhr": precip,
            "lons": lons,
            "lats": lats,
            "valid_time_utc": valid.isoformat(),
            "model_latlon_hint": (ne_south, ne_north, ne_west, ne_east),
            "bounds": {"west": CONUS_WEST, "south": CONUS_SOUTH, "east": CONUS_EAST, "north": CONUS_NORTH},
            "observation_window": obs_window,
        }
    except Exception as exc:
        logger.error("StormScope DiT rollout FAILED (no synthetic fallback): %s", exc, exc_info=True)
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:
            pass
        if isinstance(exc, StormScopeInferenceError):
            raise
        raise StormScopeInferenceError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        # Always hand the ~23 GB back (success OR failure) so Cosmos-Reason2-2B / cuOpt can allocate.
        goes_model = mrms_model = x = x_mrms = x_radar = x_g0 = y = y_mrms = y_pred = y_mrms_pred = None
        _drop_compiled_graphs()
        gc.collect()
        try:
            import torch

            if prev_autocast is not None:
                torch.set_autocast_dtype("cuda", prev_autocast)
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
        except Exception:
            pass


def _cuda_ok() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _precip_from_dbz(radar: np.ndarray) -> np.ndarray:
    precip = np.zeros_like(radar, dtype=np.float32)
    for h in range(radar.shape[0]):
        field = radar[h]
        z = np.power(10.0, np.maximum(field, 0.0) / 10.0)
        r = np.power(np.maximum(z / 200.0, 1e-6), 1.0 / 1.6)
        precip[h] = np.where(field >= 10.0, np.clip(r, 0.0, 80.0), 0.0).astype(np.float32)
    return precip


def _cuda_lagrangian_conus(
    *,
    grid_n: int,
    dry_clear: bool,
    qpf_hourly: list[float] | None,
    seed_dbz: float,
    deterministic: bool = False,
) -> dict[str, Any]:
    """TEST-ONLY synthetic generator (never reached by live ops). ``deterministic=True`` skips the live
    GOES/MRMS fetch so results depend only on the fixed-seed fBm field + the supplied wet bump.

    Gen-res CONUS advection (domain-warped fBm) → Lanczos upsample to Retina 3600×2250.

    ``grid_n`` is ignored for GOES/MRMS spatial dims — fields always land on FRAME_PNG_*.
    Advection uses bilinear sampling (never nearest-neighbor swath gaps / Moire stripes).
    """
    del grid_n
    try:
        import torch

        use_cuda = torch.cuda.is_available()
    except Exception:
        use_cuda = False

    # Generate at half-res for VRAM/CPU; upsample to Retina at the end
    ny, nx = GEN_PNG_HEIGHT, GEN_PNG_WIDTH
    west, east, south, north = CONUS_WEST, CONUS_EAST, CONUS_SOUTH, CONUS_NORTH
    lons = np.linspace(west, east, nx, dtype=np.float32)
    lats = np.linspace(south, north, ny, dtype=np.float32)
    Lon, Lat = np.meshgrid(lons, lats)

    peak = float(np.clip(seed_dbz if seed_dbz >= 15 else (30.0 if dry_clear else 48.0), 22.0, 58.0))
    obs = None if deterministic else _try_seed_from_goes_mrms()
    obs_meta: dict[str, Any]
    if obs is not None:
        seed_c, seed_r, obs_meta = obs
        # Downsample Retina GOES/MRMS seed to gen grid for advection
        if seed_c.shape != (ny, nx):
            seed_c = _resize2d(seed_c, ny, nx)
            seed_r = _resize2d(seed_r, ny, nx)
        if dry_clear:
            nyc = ((Lon + 74.0) / 1.6) ** 2 + ((Lat - 40.7) / 1.15) ** 2 < 1.0
            seed_r = np.where(nyc, 0.0, seed_r).astype(np.float32)
        engine_tag = "GOES-19/MRMS native seed"
    else:
        seed_c, seed_r = _hires_filament_seed(Lon, Lat, peak_dbz=peak, dry_clear=dry_clear, seed=20261209)
        obs_meta = {"source": "domain_warped_fBm", "ok": True}
        engine_tag = "domain-warped fBm"

    qmax = float(max(qpf_hourly or [0.0]))
    if qmax >= 0.5 and not dry_clear:
        d = ((Lon + 74.0) / 1.1) ** 2 + ((Lat - 40.7) / 0.85) ** 2
        bump_r = (20 + qmax * 1.8) * np.clip(1.0 - d, 0.0, 1.0) ** 1.5
        bump_c = np.clip(bump_r / 45.0, 0, 1)
        tex = _domain_warp_fbm(ny, nx, seed=77, octaves=4, warp=0.25)
        seed_r = np.maximum(seed_r, bump_r * (0.4 + 0.6 * tex)).astype(np.float32)
        seed_c = np.maximum(seed_c, bump_c * (0.5 + 0.5 * tex)).astype(np.float32)

    turb_c = _domain_warp_fbm(ny, nx, seed=303, octaves=5, warp=0.3)
    turb_r = _domain_warp_fbm(ny, nx, seed=404, octaves=5, warp=0.28)
    seed_c = np.clip(seed_c * (0.75 + 0.35 * turb_c), 0.0, 1.0).astype(np.float32)
    seed_r = np.where(
        seed_r > 0,
        np.clip(seed_r * (0.7 + 0.45 * turb_r), 0.0, 65.0),
        0.0,
    ).astype(np.float32)
    seed_r = np.where(seed_r < RADAR_DBZ_MIN, 0.0, seed_r).astype(np.float32)

    u = 0.42
    v = 0.09
    omega = 0.022
    c0_lon, c0_lat = -96.0, 38.0

    radar = np.zeros((N_STEPS, ny, nx), dtype=np.float32)
    cloud = np.zeros((N_STEPS, ny, nx), dtype=np.float32)
    # Precompute organic ridge texture (no trigonometric Lon+Lat stripes)
    ridge_tex = _domain_warp_fbm(ny, nx, seed=909, octaves=5, warp=0.35)

    if use_cuda:
        import torch
        import torch.nn.functional as F

        device = torch.device("cuda:0")
        Lon_t = torch.from_numpy(Lon).to(device)
        Lat_t = torch.from_numpy(Lat).to(device)
        # NCHW for grid_sample bilinear
        seed_r_t = torch.from_numpy(seed_r).to(device).unsqueeze(0).unsqueeze(0)
        seed_c_t = torch.from_numpy(seed_c).to(device).unsqueeze(0).unsqueeze(0)
        turb_c_t = torch.from_numpy(turb_c).to(device).unsqueeze(0).unsqueeze(0)
        turb_r_t = torch.from_numpy(turb_r).to(device).unsqueeze(0).unsqueeze(0)
        ridge_t = torch.from_numpy(ridge_tex).to(device)
        for h in range(N_STEPS):
            t_hr = h * STEP_MINUTES / 60.0
            growth = float(0.72 + 0.38 * math.exp(-((t_hr - 1.6) ** 2) / (2 * 2.0**2)))
            ang = -omega * h
            cos_a, sin_a = math.cos(ang), math.sin(ang)
            rel_x = Lon_t - c0_lon - h * u
            rel_y = Lat_t - c0_lat - h * v
            src_x = cos_a * rel_x - sin_a * rel_y + c0_lon
            src_y = sin_a * rel_x + cos_a * rel_y + c0_lat
            # Normalized grid_sample coords in [-1, 1]
            gx = ((src_x - west) / (east - west) * 2.0 - 1.0).clamp(-1.2, 1.2)
            gy = ((src_y - south) / (north - south) * 2.0 - 1.0).clamp(-1.2, 1.2)
            grid = torch.stack([gx, gy], dim=-1).unsqueeze(0)
            field_r = F.grid_sample(seed_r_t, grid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0] * growth
            field_c = F.grid_sample(seed_c_t, grid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0] * min(
                1.12, growth + 0.08
            )
            # Phase-shifted turbulence via offset bilinear sample
            ox = ((Lon_t - west) / (east - west) * 2.0 - 1.0 + (h * 3) / max(nx, 1)).clamp(-1.5, 1.5)
            oy = ((Lat_t - south) / (north - south) * 2.0 - 1.0 + (h * 2) / max(ny, 1)).clamp(-1.5, 1.5)
            tgrid = torch.stack([ox, oy], dim=-1).unsqueeze(0)
            tc = F.grid_sample(turb_c_t, tgrid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
            tr = F.grid_sample(turb_r_t, tgrid, mode="bilinear", padding_mode="border", align_corners=True)[0, 0]
            field_c = (field_c * (0.82 + 0.28 * tc)).clamp(0, 1)
            field_r = field_r * (0.78 + 0.35 * tr)
            if h >= 5:
                c2x = -90.0 + (h - 5) * 0.32
                c2y = 35.5 + (h - 5) * 0.07
                dx = (Lon_t - c2x) / 3.8
                dy = (Lat_t - c2y) / 1.1
                ridge = torch.exp(-(dx * dx + dy * dy)) * (0.3 + 0.7 * ridge_t)
                field_r = torch.maximum(field_r, (peak * 0.62 * growth) * ridge)
                field_c = torch.maximum(field_c, 0.55 * ridge)
            field_r = torch.where(field_r < RADAR_DBZ_MIN, torch.zeros_like(field_r), field_r.clamp(0, 65))
            radar[h] = field_r.detach().float().cpu().numpy()
            cloud[h] = field_c.detach().float().cpu().numpy()
        del Lon_t, Lat_t, seed_r_t, seed_c_t, turb_c_t, turb_r_t, ridge_t
        torch.cuda.empty_cache()
        engine = (
            f"StormScope {engine_tag} CUDA Retina {FRAME_PNG_WIDTH}×{FRAME_PNG_HEIGHT} · clear-sky NYC flood gate"
            if dry_clear
            else f"StormScope {engine_tag} CUDA Retina {FRAME_PNG_WIDTH}×{FRAME_PNG_HEIGHT} 10m advection"
        )
    else:
        for h in range(N_STEPS):
            t_hr = h * STEP_MINUTES / 60.0
            growth = float(0.72 + 0.38 * math.exp(-((t_hr - 1.6) ** 2) / (2 * 2.0**2)))
            ang = -omega * h
            cos_a, sin_a = math.cos(ang), math.sin(ang)
            rel_x = Lon - c0_lon - h * u
            rel_y = Lat - c0_lat - h * v
            src_x = cos_a * rel_x - sin_a * rel_y + c0_lon
            src_y = sin_a * rel_x + cos_a * rel_y + c0_lat
            fx = np.clip((src_x - west) / (east - west) * (nx - 1), 0, nx - 1.001)
            fy = np.clip((src_y - south) / (north - south) * (ny - 1), 0, ny - 1.001)
            field_r = _bilinear_sample_grid(seed_r, fy, fx) * growth
            field_c = _bilinear_sample_grid(seed_c, fy, fx) * min(1.12, growth + 0.08)
            tfx = np.clip(fx + h * 3, 0, nx - 1.001)
            tfy = np.clip(fy + h * 2, 0, ny - 1.001)
            field_c = np.clip(field_c * (0.82 + 0.28 * _bilinear_sample_grid(turb_c, tfy, tfx)), 0, 1)
            field_r = field_r * (0.78 + 0.35 * _bilinear_sample_grid(turb_r, tfy, tfx))
            if h >= 5:
                c2x = -90.0 + (h - 5) * 0.32
                c2y = 35.5 + (h - 5) * 0.07
                dx = (Lon - c2x) / 3.8
                dy = (Lat - c2y) / 1.1
                ridge = np.exp(-(dx * dx + dy * dy)) * (0.3 + 0.7 * ridge_tex)
                field_r = np.maximum(field_r, (peak * 0.62 * growth) * ridge)
                field_c = np.maximum(field_c, 0.55 * ridge)
            field_r = np.clip(field_r, 0, 65)
            field_r[field_r < RADAR_DBZ_MIN] = 0
            radar[h] = field_r.astype(np.float32)
            cloud[h] = np.clip(field_c, 0, 1).astype(np.float32)
        engine = f"StormScope {engine_tag} CPU Retina {FRAME_PNG_WIDTH}×{FRAME_PNG_HEIGHT} 10m advection"

    # Lanczos upsample gen-res → Retina CONUS (gap-free, sharp)
    if ny != FRAME_PNG_HEIGHT or nx != FRAME_PNG_WIDTH:
        radar_hi = np.zeros((N_STEPS, FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), dtype=np.float32)
        cloud_hi = np.zeros((N_STEPS, FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH), dtype=np.float32)
        for h in range(N_STEPS):
            radar_hi[h] = _resize2d(radar[h], FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH)
            cloud_hi[h] = _resize2d(cloud[h], FRAME_PNG_HEIGHT, FRAME_PNG_WIDTH)
        radar, cloud = radar_hi, cloud_hi
        lons = np.linspace(west, east, FRAME_PNG_WIDTH, dtype=np.float32)
        lats = np.linspace(south, north, FRAME_PNG_HEIGHT, dtype=np.float32)
        radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar).astype(np.float32)
        cloud = np.where(cloud < 0.08, 0.0, cloud).astype(np.float32)

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    minute = (now.minute // 10) * 10
    t0_obs = now.replace(minute=minute) - timedelta(minutes=10)
    if obs_meta.get("t0_utc"):
        try:
            t0_obs = datetime.fromisoformat(str(obs_meta["t0_utc"]).replace("Z", "+00:00"))
        except ValueError:
            pass
    t_m10 = t0_obs - timedelta(minutes=10)
    return {
        "engine": engine,
        "radar_dbz": radar,
        "cloud_cover": cloud,
        "precip_mmhr": _precip_from_dbz(radar),
        "lons": lons,
        "lats": lats,
        "valid_time_utc": t0_obs.isoformat(),
        "bounds": {"west": west, "south": south, "east": east, "north": north},
        "observation_window": {
            "t_minus_10m_utc": str(obs_meta.get("t_minus_10m_utc") or t_m10.isoformat()),
            "t0_utc": str(obs_meta.get("t0_utc") or t0_obs.isoformat()),
            "valid_time_utc": t0_obs.isoformat(),
            "window_minutes": list(OBS_WINDOW_MINUTES),
            "source": obs_meta.get("source") or "anisotropic_fBm_filaments",
            "goes_qc": {"ok": True, "note": engine_tag},
            "mrms_qc": {"ok": True, "note": engine_tag},
        },
    }


def _nyc_peak_dbz(radar: np.ndarray, lons: np.ndarray, lats: np.ndarray) -> float:
    lon_m = (lons >= NYC_WEST) & (lons <= NYC_EAST)
    lat_m = (lats >= NYC_SOUTH) & (lats <= NYC_NORTH)
    if not lon_m.any() or not lat_m.any():
        return float(radar[:, :, :].max()) if radar.size else 0.0
    sub = radar[:, lat_m][:, :, lon_m]
    return float(sub.max()) if sub.size else 0.0


def _payload_from_disk_snapshot() -> dict[str, Any] | None:
    """Rebuild a serving payload from the newest complete committed snapshot (no inference)."""
    sid = adopt_latest_disk_snapshot()
    if not sid:
        return None
    try:
        arrays = read_snapshot_arrays(sid)
        man = json.loads((SNAPSHOT_ROOT / sid / "manifest.json").read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("could not load on-disk snapshot %s: %s", sid, exc)
        return None
    radar = arrays["mrms_radar"]
    cloud = arrays["goes_ir"]
    n_disk = int(radar.shape[0])
    lead_disk = [int(v) for v in man.get("lead_minutes", LEAD_MINUTES[:n_disk])][:n_disk]
    ny, nx = radar.shape[-2:]
    lons = np.linspace(CONUS_WEST, CONUS_EAST, nx, dtype=np.float32)
    lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, ny, dtype=np.float32)
    nyc_peak = _nyc_peak_dbz(radar, lons, lats)
    with _LOCK:
        pipe = dict(_PIPELINE)
    payload: dict[str, Any] = {
        "ok": True,
        "engine": man.get("engine"),
        "step_minutes": STEP_MINUTES,
        "max_lead_minutes": int(lead_disk[-1]),
        "n_steps": n_disk,
        "lead_minutes": lead_disk,
        "grid_n": 96,
        "bounds": {"west": CONUS_WEST, "south": CONUS_SOUTH, "east": CONUS_EAST, "north": CONUS_NORTH},
        "nyc_bounds": {"west": NYC_WEST, "south": NYC_SOUTH, "east": NYC_EAST, "north": NYC_NORTH},
        "radar_dbz": radar,
        "cloud_cover": cloud,
        "precip_mmhr": _precip_from_dbz(radar),
        "nyc_flood_depth": arrays["nyc_flood_depth"],
        "lons": lons,
        "lats": lats,
        "peak_radar_dbz": float(radar.max()) if radar.size else 0.0,
        "nyc_peak_radar_dbz": round(nyc_peak, 2),
        "peak_hour": int(np.argmax(radar.max(axis=(1, 2))) * STEP_MINUTES / 60.0) if radar.size else 0,
        "peak_step": int(np.argmax(radar.max(axis=(1, 2)))) if radar.size else 0,
        "dry_clear": bool(man.get("dry_clear")) or nyc_peak < 15.0,
        "dry_nyc": nyc_peak < 15.0,
        "skill_window_hours": [0, 2],
        "latency_ms": 0.0,
        "stormscope_status": stormscope_available(),
        "inference": pipe.get("inference"),
        "valid_time_utc": man.get("t0_utc"),
        "obs_window_minutes": list(OBS_WINDOW_MINUTES),
        "observation_window": {"t0_utc": man.get("t0_utc"), "t_minus_10m_utc": man.get("t_minus_10m_utc")},
        "generated_at": time.time(),
        "cached": True,
        "snapshot_id": sid,
        "tile_cache": {"ok": True, "kind": "icechunk_png_frames", "snapshot_id": sid, "n_frames": n_disk, "layers": list(_FRAME_LAYERS)},
    }
    with _LOCK:
        _STATE["disk_payload"] = payload  # separate slot: must never satisfy an explicit-synthetic TTL cache hit
    return payload


def generate_nowcast_frames(
    *,
    conditions: dict[str, Any] | None = None,
    force_refresh: bool = False,
    grid_n: int = 96,
) -> dict[str, Any]:
    """Build T+0m…T+6h frames, commit Icechunk, and pre-render 37 PNG frames.

    A reload never publishes its snapshot until commit + frame render finish, so the
    previous ready snapshot keeps serving.
    """
    now = time.time()
    cond_in = conditions or {}
    explicit_synthetic = bool(cond_in.get("force_lagrangian")) or str(cond_in.get("source") or "").startswith("test")
    if not force_refresh and not explicit_synthetic:
        # Real StormScope inference takes ~20 min on the RTX 4090: ONLY an explicit reload may start it.
        # Everything else (scene builds, tiles, status) reads the in-memory or on-disk real snapshot.
        with _LOCK:
            cached = _STATE.get("payload")
        if cached is not None:
            hit = dict(cached)
            hit["cached"] = True
            return hit
        with _LOCK:
            disk = _STATE.get("disk_payload")
        if disk is not None and disk.get("snapshot_id") == _PIPELINE.get("snapshot_id"):
            return dict(disk)
        disk = _payload_from_disk_snapshot()
        if disk is not None:
            return disk
        raise StormScopeInferenceError("no StormScope snapshot yet — click Update Live Forecast to run inference")
    with _LOCK:
        cached = _STATE.get("payload")
        if (
            not force_refresh
            and cached is not None
            and (now - float(_STATE.get("ts") or 0.0)) < FRAME_TTL_S
        ):
            hit = dict(cached)
            hit["cached"] = True
            return hit

    with _COMPUTE_LOCK:
        with _LOCK:
            cached = _STATE.get("payload")
            if (
                not force_refresh
                and cached is not None
                and (time.time() - float(_STATE.get("ts") or 0.0)) < FRAME_TTL_S
            ):
                hit = dict(cached)
                hit["cached"] = True
                return hit
        _set_pipeline(state="fetching_obs", progress_pct=8, running=True, error=None)
        try:
            return _build_nowcast_payload(conditions=conditions, grid_n=grid_n, started_at=now)
        except Exception as exc:
            _set_pipeline(
                running=False,
                error=str(exc)[:240],
                state="ready" if _PIPELINE.get("snapshot_id") else "idle",
            )
            raise


def _build_nowcast_payload(
    *,
    conditions: dict[str, Any] | None = None,
    grid_n: int = 96,
    started_at: float | None = None,
) -> dict[str, Any]:
    now = float(started_at or time.time())
    t0 = time.perf_counter()
    conditions = conditions or {}
    dry_clear = bool(conditions.get("dry_clear"))
    qpf = list(conditions.get("qpf_hourly") or [float(conditions.get("qpf_mmhr") or 0.0)] * 7)
    seed_dbz = float(conditions.get("radar_dbz_now") or 0.0)

    # Live ops ALWAYS run the real earth2studio StormScope model, even when NYC itself is dry
    # (the CONUS fields still evolve; the NYC dry gate is applied downstream via ``dry_nyc``).
    # The synthetic Lagrangian generator is reachable ONLY via an explicit test flag and is labelled as such.
    force_lag = bool(conditions.get("force_lagrangian")) or (
        seed_dbz >= 15.0 and str(conditions.get("source") or "").startswith("test")
    )
    if force_lag:
        _set_pipeline(state="running_dit", progress_pct=30)
        raw = _cuda_lagrangian_conus(
            grid_n=grid_n, dry_clear=dry_clear, qpf_hourly=qpf, seed_dbz=seed_dbz,
            deterministic=bool(conditions.get("deterministic_seed")),
        )
        raw["engine"] = f"SYNTHETIC (test-only, not a forecast) · {raw.get('engine')}"
        raw["inference"] = {"real_model": False, "synthetic_fallback": True, "device": "cuda:0" if _cuda_ok() else "cpu"}
    else:
        raw = _try_earth2_dit_rollout(grid_n=grid_n)  # raises StormScopeInferenceError; no fallback
    obs_live = raw.get("observation_window") or {}
    _set_pipeline(
        state="running_dit",
        progress_pct=62,
        observation_window=obs_live,
        t_minus_10m_utc=obs_live.get("t_minus_10m_utc"),
        t0_utc=obs_live.get("t0_utc"),
    )

    radar = np.asarray(raw["radar_dbz"], dtype=np.float32)
    cloud = np.asarray(raw["cloud_cover"], dtype=np.float32)
    precip = np.asarray(raw["precip_mmhr"], dtype=np.float32)
    # Horizon is whatever the run produced (interactive preset = 19 frames / +3 h; full = 37 / +6 h).
    # Short runs are NEVER padded with repeated frames — that would fabricate a forecast.
    radar = radar[:N_STEPS]
    cloud = cloud[:N_STEPS]
    precip = precip[:N_STEPS]
    n_out = int(radar.shape[0])
    lead_out = LEAD_MINUTES[:n_out]

    nyc_peak = _nyc_peak_dbz(radar, raw["lons"], raw["lats"])
    # Strict dry gate over NYC: <15 dBZ → zero precip locally (flood coupling uses this)
    dry_nyc = dry_clear or nyc_peak < 15.0

    # Live tiles/frames always cover full CONUS; DiT NE crop is embedded if present
    display_bounds = {
        "west": CONUS_WEST,
        "south": CONUS_SOUTH,
        "east": CONUS_EAST,
        "north": CONUS_NORTH,
    }
    raw_bounds = raw.get("bounds") if isinstance(raw.get("bounds"), dict) else None
    if raw_bounds and all(k in raw_bounds for k in ("west", "south", "east", "north")):
        rw, rs, re, rn = (
            float(raw_bounds["west"]),
            float(raw_bounds["south"]),
            float(raw_bounds["east"]),
            float(raw_bounds["north"]),
        )
        # If model returned a sub-CONUS crop, paste into full CONUS canvas
        if abs(rw - CONUS_WEST) > 0.5 or abs(re - CONUS_EAST) > 0.5 or abs(rs - CONUS_SOUTH) > 0.5:
            conus_r = np.zeros_like(radar)
            conus_c = np.zeros_like(cloud)
            conus_p = np.zeros_like(precip)
            lons_c = np.linspace(CONUS_WEST, CONUS_EAST, radar.shape[-1], dtype=np.float32)
            lats_c = np.linspace(CONUS_SOUTH, CONUS_NORTH, radar.shape[-2], dtype=np.float32)
            # Sample raw grid onto CONUS mesh where overlapping
            src_lons = np.asarray(raw["lons"], dtype=np.float32)
            src_lats = np.asarray(raw["lats"], dtype=np.float32)
            for h in range(radar.shape[0]):
                # nearest remap via resize of crop into CONUS bbox subset
                x0 = int(np.clip(np.searchsorted(lons_c, rw), 0, len(lons_c) - 1))
                x1 = int(np.clip(np.searchsorted(lons_c, re), 0, len(lons_c) - 1))
                y0 = int(np.clip(np.searchsorted(lats_c, rs), 0, len(lats_c) - 1))
                y1 = int(np.clip(np.searchsorted(lats_c, rn), 0, len(lats_c) - 1))
                if x1 > x0 and y1 > y0:
                    conus_r[h, y0:y1, x0:x1] = _resize2d(radar[h], y1 - y0, x1 - x0)
                    conus_c[h, y0:y1, x0:x1] = _resize2d(cloud[h], y1 - y0, x1 - x0)
                    conus_p[h, y0:y1, x0:x1] = _resize2d(precip[h], y1 - y0, x1 - x0)
            radar, cloud, precip = conus_r, conus_c, conus_p
            raw = dict(raw)
            raw["lons"] = lons_c
            raw["lats"] = lats_c
            _ = src_lons, src_lats  # retained for clarity / future bilinear

    payload: dict[str, Any] = {
        "ok": True,
        "engine": raw.get("engine"),
        "step_minutes": STEP_MINUTES,
        "max_lead_minutes": int(lead_out[-1]),
        "n_steps": n_out,
        "lead_minutes": lead_out,
        "grid_n": grid_n,
        "bounds": display_bounds,
        "nyc_bounds": {
            "west": NYC_WEST,
            "south": NYC_SOUTH,
            "east": NYC_EAST,
            "north": NYC_NORTH,
        },
        "radar_dbz": radar,
        "cloud_cover": cloud,
        "precip_mmhr": precip,
        "lons": np.asarray(raw["lons"], dtype=np.float32),
        "lats": np.asarray(raw["lats"], dtype=np.float32),
        "peak_radar_dbz": float(radar.max()) if radar.size else 0.0,
        "nyc_peak_radar_dbz": round(nyc_peak, 2),
        "peak_hour": int(np.argmax(radar.max(axis=(1, 2))) * STEP_MINUTES / 60.0) if radar.size else 0,
        "peak_step": int(np.argmax(radar.max(axis=(1, 2)))) if radar.size else 0,
        "dry_clear": dry_clear,
        "dry_nyc": dry_nyc,
        "skill_window_hours": [0, 2],
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "stormscope_status": stormscope_available(),
        "inference": raw.get("inference") or {"real_model": False, "synthetic_fallback": True},
        "valid_time_utc": raw.get("valid_time_utc"),
        "obs_window_minutes": list(OBS_WINDOW_MINUTES),
        "observation_window": raw.get("observation_window")
        or {
            "t0_utc": raw.get("valid_time_utc"),
            "t_minus_10m_utc": None,
            "source": "lagrangian_synthetic" if "Lagrangian" in str(raw.get("engine") or "") else "unknown",
            "goes_qc": {"ok": True, "note": "synthetic/lagrangian — DiT window N/A"},
            "mrms_qc": {"ok": True, "note": "synthetic/lagrangian — DiT window N/A"},
        },
        "generated_at": now,
        "cached": False,
    }
    obs_done = payload.get("observation_window") or {}
    _set_pipeline(
        state="committing_icechunk",
        progress_pct=74,
        observation_window=obs_done,
        t_minus_10m_utc=obs_done.get("t_minus_10m_utc"),
        t0_utc=obs_done.get("t0_utc") or payload.get("valid_time_utc"),
    )
    snapshot_id = commit_stormscope_snapshot(payload)
    _set_pipeline(state="rendering_frames", progress_pct=80, steps_ready=0)
    manifest = render_snapshot_frames(payload, snapshot_id)
    payload["snapshot_id"] = snapshot_id
    payload["frame_manifest"] = manifest
    payload["tile_cache"] = {
        "ok": True,
        "kind": "icechunk_png_frames",
        "snapshot_id": snapshot_id,
        "n_frames": n_out,
        "layers": list(_FRAME_LAYERS),
    }
    with _LOCK:
        _STATE["ts"] = now
        _STATE["payload"] = payload
        _STATE["png_cache"] = {}
        _STATE["observation_window"] = payload.get("observation_window")
        _PIPELINE.update(
            {
                "state": "ready",
                "progress_pct": 100,
                "snapshot_id": snapshot_id,
                "steps_ready": n_out,
                "n_steps": n_out,
                "lead_minutes": lead_out,
                "running": False,
                "engine": payload.get("engine"),
                "inference": payload.get("inference"),
                "observation_window": payload.get("observation_window"),
                "t_minus_10m_utc": obs_done.get("t_minus_10m_utc"),
                "t0_utc": obs_done.get("t0_utc") or payload.get("valid_time_utc"),
                "error": None,
            }
        )
    ensure_background_refresh()
    return payload


def ensure_background_refresh() -> None:
    """Opt-in (STORMSCOPE_AUTO_REFRESH=1) daemon that re-runs inference every 10 minutes.

    Off by default: each real StormScope rollout is a ~20 min, 100 %-GPU job on the RTX 4090.
    """
    if os.environ.get("STORMSCOPE_AUTO_REFRESH", "0") not in {"1", "true", "yes"}:
        return
    with _LOCK:
        th = _STATE.get("refresh_thread")
        if th is not None and th.is_alive():
            return

        def _loop() -> None:
            while True:
                time.sleep(REFRESH_INTERVAL_S)
                try:
                    from forcing.live_stormscope import fetch_live_nyc_conditions

                    cond = fetch_live_nyc_conditions(allow_network=True)
                    generate_nowcast_frames(conditions=cond, force_refresh=True)
                    logger.info("StormScope nowcast refreshed → %s", ZARR_PATH)
                except Exception as exc:
                    logger.info("nowcast refresh failed: %s", exc)

        t = threading.Thread(target=_loop, name="stormscope-refresh", daemon=True)
        _STATE["refresh_thread"] = t
        t.start()


def step_index(step_minutes: int) -> int:
    sm = int(np.clip(step_minutes, 0, MAX_LEAD_MINUTES))
    return int(round(sm / STEP_MINUTES))


def _layer_grid_and_sample(frames: dict[str, Any], layer: str, idx: int):
    layer_l = _LAYER_ALIAS.get((layer or "radar").lower(), (layer or "radar").lower())
    if layer_l == "goes_ir" or layer_l in {"cloud", "cloud_cover", "goes", "abi13c"}:
        grid = frames["cloud_cover"][idx]
        sample = lambda v: _cloud_to_rgba(float(v))  # noqa: E731
    elif layer_l == "nyc_flood_depth" or layer_l in {"flood", "depth"}:
        grid = frames.get("nyc_flood_depth", frames.get("precip_mmhr"))[idx]
        sample = lambda v: (6, 182, 212, int(255 * min(1.0, max(0.0, float(v) / 1.2))))  # noqa: E731
    elif layer_l in {"precip", "precip_mmhr", "rain"}:
        grid = frames["precip_mmhr"][idx]
        sample = lambda v: _dbz_to_rgba(  # noqa: E731
            float(10.0 * math.log10(max(v, 0.01) ** 1.6 * 200.0)) if v > 0.05 else 0.0
        )
    else:
        grid = frames["radar_dbz"][idx]
        sample = lambda v: _dbz_to_rgba(float(v))  # noqa: E731
    return np.asarray(grid, dtype=np.float32), sample


def render_nowcast_frame_png(
    layer: str,
    step: int,
    *,
    frames: dict[str, Any] | None = None,
    size: int = 1024,
) -> tuple[bytes, dict[str, float]]:
    """Single geo-referenced CONUS PNG for MapLibre ImageSource (4× bicubic)."""
    from PIL import Image

    frames = frames or generate_nowcast_frames()
    step_min = int(step)
    if step_min <= 6 and step_min * 60 <= MAX_LEAD_MINUTES and step_min not in LEAD_MINUTES:
        if step_min * STEP_MINUTES != step_min:
            step_min = step_min * 60
    idx = step_index(step_min)
    cache_key = ("frame", str(layer).lower(), int(step_min), int(size))
    with _LOCK:
        hit = _STATE["png_cache"].get(cache_key)
        if hit is not None:
            return hit, dict(frames["bounds"])

    grid, sample = _layer_grid_and_sample(frames, layer, idx)
    grid_up = _upsample_grid_4x(grid, sigma=1.0)
    # Colorize at native upsampled res then optional resize (avoid per-pixel Python loop)
    # Downsample colorize: paint at size×size via bilinear from upsampled grid
    gy = np.linspace(0, grid_up.shape[0] - 1, size)
    gx = np.linspace(0, grid_up.shape[1] - 1, size)
    y0 = np.clip(np.floor(gy).astype(np.int32), 0, grid_up.shape[0] - 1)
    x0 = np.clip(np.floor(gx).astype(np.int32), 0, grid_up.shape[1] - 1)
    y1 = np.clip(y0 + 1, 0, grid_up.shape[0] - 1)
    x1 = np.clip(x0 + 1, 0, grid_up.shape[1] - 1)
    wy = gy - y0
    wx = gx - x0
    vals = np.zeros((size, size), dtype=np.float32)
    for i in range(size):
        vals[i] = (
            grid_up[y0[i], x0] * (1 - wy[i]) * (1 - wx)
            + grid_up[y0[i], x1] * (1 - wy[i]) * wx
            + grid_up[y1[i], x0] * wy[i] * (1 - wx)
            + grid_up[y1[i], x1] * wy[i] * wx
        )
    pixels = np.zeros((size, size, 4), dtype=np.uint8)
    # Bucketized NEXRAD colorize (fast)
    layer_l = (layer or "radar").lower()
    if layer_l in {"cloud", "cloud_cover", "goes", "abi13c"}:
        for i in range(size):
            for j in range(size):
                pixels[i, j] = _cloud_to_rgba(float(vals[i, j]))
    else:
        for i in range(size):
            for j in range(size):
                pixels[i, j] = sample(float(vals[i, j]))
    feather = 0.06
    for y in range(size):
        fy = min(y, size - 1 - y) / max(1, size - 1)
        for x in range(size):
            fx = min(x, size - 1 - x) / max(1, size - 1)
            edge = min(fx, fy) / feather
            edge = max(0.0, min(1.0, edge))
            edge = edge * edge * (3.0 - 2.0 * edge)
            pixels[y, x, 3] = int(round(pixels[y, x, 3] * edge))
    img = Image.fromarray(pixels, "RGBA")
    bw = float(frames["bounds"]["west"])
    be = float(frames["bounds"]["east"])
    bs = float(frames["bounds"]["south"])
    bn = float(frames["bounds"]["north"])
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    bounds = {"west": bw, "south": bs, "east": be, "north": bn}
    with _LOCK:
        if len(_STATE["png_cache"]) > 4096:
            _STATE["png_cache"].clear()
        _STATE["png_cache"][cache_key] = data
    return data, bounds


def render_nowcast_tile_png(
    layer: str,
    step: int,
    z: int,
    x: int,
    y: int,
    *,
    frames: dict[str, Any] | None = None,
    size: int = TILE_PX,
    use_disk: bool = True,
) -> bytes:
    """Render Retina ``512×512`` PNG tile. ``step`` is lead minutes (0, 10, …, 360)."""
    from PIL import Image

    size = int(size) if size else TILE_PX
    cache_key = ("live", "now", str(layer).lower(), int(step), int(z), int(x), int(y), size)
    hit = _tile_lru_get(cache_key)
    if hit is not None:
        return hit
    if use_disk and size == TILE_PX:
        disk = load_disk_tile_png(layer, step, z, x, y)
        if disk is not None:
            _tile_lru_put(cache_key, disk)
            return disk

    frames = frames or generate_nowcast_frames()
    step_min = int(step)
    if step_min <= 6 and step_min * 60 <= MAX_LEAD_MINUTES and step_min not in LEAD_MINUTES:
        if step_min * STEP_MINUTES != step_min:
            step_min = step_min * 60
    idx = step_index(step_min)
    grid, _sample = _layer_grid_and_sample(frames, layer, idx)
    layer_l = str(layer).lower()
    is_cloud = layer_l in {"cloud", "cloud_cover", "goes", "abi13c", "goes_ir"}
    is_flood = layer_l in {"flood", "depth", "nyc_flood_depth"}

    west, south, east, north = _tile_xyz_to_bbox(z, x, y)
    bw = float(frames["bounds"]["west"])
    be = float(frames["bounds"]["east"])
    bs = float(frames["bounds"]["south"])
    bn = float(frames["bounds"]["north"])
    if east < bw or west > be or north < bs or south > bn:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    # Crop lon/lat window from native Retina grid, then BICUBIC → 512×512
    ny, nx = grid.shape
    # north-up for image rows
    grid_nu = _north_up(grid)
    x0f = (west - bw) / (be - bw) * (nx - 1)
    x1f = (east - bw) / (be - bw) * (nx - 1)
    # grid row 0 = south; north-up flips → row 0 = north
    y0f = (1.0 - (north - bs) / (bn - bs)) * (ny - 1)
    y1f = (1.0 - (south - bs) / (bn - bs)) * (ny - 1)
    xa, xb = sorted((float(x0f), float(x1f)))
    ya, yb = sorted((float(y0f), float(y1f)))
    xa_i = int(max(0, math.floor(xa)))
    xb_i = int(min(nx, math.ceil(xb) + 1))
    ya_i = int(max(0, math.floor(ya)))
    yb_i = int(min(ny, math.ceil(yb) + 1))
    if xb_i <= xa_i or yb_i <= ya_i:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    crop = grid_nu[ya_i:yb_i, xa_i:xb_i]
    # Sub-pixel align via map_coordinates onto size×size
    gy = np.linspace(ya - ya_i, yb - ya_i, size)
    gx = np.linspace(xa - xa_i, xb - xa_i, size)
    Gy, Gx = np.meshgrid(gy, gx, indexing="ij")
    vals = _bilinear_sample_grid(crop, Gy, Gx)
    if is_cloud:
        rgba = _colorize_cloud(vals)
    elif is_flood:
        rgba = _colorize_depth(vals)
    else:
        rgba = _colorize_dbz(vals)
    img = Image.fromarray(np.ascontiguousarray(rgba), "RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False)
    data = buf.getvalue()
    _tile_lru_put(cache_key, data)
    return data


def build_ida_2021_conus_cube(*, n_steps: int = IDA_N_STEPS) -> dict[str, Any]:
    """Full-CONUS Ida (Sept 1–2 2021) on Retina 3600×2250 — comma head + 50+ dBZ NE rainband."""
    ny, nx = GEN_PNG_HEIGHT, GEN_PNG_WIDTH
    lons = np.linspace(CONUS_WEST, CONUS_EAST, nx, dtype=np.float32)
    lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, ny, dtype=np.float32)
    Lon, Lat = np.meshgrid(lons, lats)
    cloud = np.zeros((n_steps, ny, nx), dtype=np.float32)
    radar = np.zeros((n_steps, ny, nx), dtype=np.float32)
    base_c, base_r = _hires_filament_seed(Lon, Lat, peak_dbz=55.0, dry_clear=False, seed=20210901)
    # Ida track: Gulf → Mid-Atlantic → NYC (extratropical comma head)
    for s in range(n_steps):
        t_hr = s * STEP_MINUTES / 60.0  # 0..24
        # Intensity peaks ~T+14h (step 84)
        growth = float(0.35 + 0.75 * math.exp(-((t_hr - 14.0) ** 2) / (2 * 4.5**2)))
        # Storm center advects NE
        cx = -90.0 + t_hr * 1.05
        cy = 28.5 + t_hr * 0.72
        # Comma-head envelope (anisotropic)
        dx = (Lon - cx) / 5.5
        dy = (Lat - cy) / 3.2
        # Rotate into NE–SW comma
        ang = 0.55
        rx = dx * math.cos(ang) + dy * math.sin(ang)
        ry = -dx * math.sin(ang) + dy * math.cos(ang)
        comma = np.exp(-(rx * rx * 0.55 + ry * ry * 1.6))
        # Intense NE rainband (NJ/NYC/LI) after landfall
        ne_boost = np.exp(-(((Lon + 74.2) / 2.4) ** 2 + ((Lat - 40.7) / 1.6) ** 2))
        landfall = 1.0 / (1.0 + math.exp(-(t_hr - 10.0)))
        band = ne_boost * landfall * (0.4 + 0.6 * base_c)
        field_c = np.clip(0.55 * base_c * growth + 0.95 * comma * growth + 0.75 * band, 0, 1)
        field_r = np.clip(
            55.0 * growth * (0.55 * comma * (0.35 + 0.65 * base_r / 55.0) + 0.95 * band * (0.5 + 0.5 * base_c)),
            0,
            70,
        )
        # 50+ dBZ cores over Tri-State near peak
        if 11.0 <= t_hr <= 18.0:
            cores = (base_c > 0.45) & (ne_boost > 0.15)
            field_r = np.where(cores, np.maximum(field_r, 52.0 + 10.0 * base_c), field_r)
        field_r = np.where(field_r < RADAR_DBZ_MIN, 0.0, field_r)
        field_c = np.where(field_c < 0.08, 0.0, field_c)
        cloud[s] = field_c.astype(np.float32)
        radar[s] = field_r.astype(np.float32)

    # Store Ida at gen-res CONUS (1800×1125); Retina 512 tiles upsample via bilinear on read.
    # Full 145×3600×2250 float32 cubes OOM the API under concurrent tile load.
    radar = np.where(radar < RADAR_DBZ_MIN, 0.0, radar).astype(np.float32)
    cloud = np.where(cloud < 0.08, 0.0, cloud).astype(np.float32)
    precip = _precip_from_dbz(radar)
    return {
        "engine": f"Ida_2021 full-CONUS {GEN_PNG_WIDTH}×{GEN_PNG_HEIGHT} → Retina tiles",
        "radar_dbz": radar,
        "cloud_cover": cloud,
        "precip_mmhr": precip,
        "lons": lons,
        "lats": lats,
        "n_steps": n_steps,
        "step_minutes": STEP_MINUTES,
        "bounds": {"west": CONUS_WEST, "south": CONUS_SOUTH, "east": CONUS_EAST, "north": CONUS_NORTH},
        "valid_time_utc": "2021-09-01T16:00:00-04:00",
        "observation_window": {
            "t0_utc": "2021-09-01T16:00:00-04:00",
            "t_minus_10m_utc": "2021-09-01T15:50:00-04:00",
            "source": "ida_2021_conus_modeled",
        },
    }


def ensure_ida_2021_icechunk(*, force: bool = False) -> str:
    """Commit Ida full-CONUS Retina cube to Icechunk once; return snapshot_id."""
    with _LOCK:
        cached = _STATE.get("ida_snapshot_id")
        if cached and not force:
            return str(cached)
    meta_path = ICECHUNK_REPO / "ida_2021_meta.json"
    if meta_path.exists() and not force:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sid = str(meta.get("snapshot_id") or "")
            if sid:
                with _LOCK:
                    _STATE["ida_snapshot_id"] = sid
                return sid
        except Exception:
            pass
    cube = build_ida_2021_conus_cube()
    depth, _, _ = nyc_flood_depth_cube(cube["precip_mmhr"], cube["lons"], cube["lats"])
    payload = {**cube, "nyc_flood_depth": depth, "lead_minutes": list(range(0, IDA_N_STEPS * STEP_MINUTES, STEP_MINUTES))}
    sid = commit_stormscope_snapshot(payload)
    try:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(
                {
                    "snapshot_id": sid,
                    "n_steps": IDA_N_STEPS,
                    "grid": [GEN_PNG_HEIGHT, GEN_PNG_WIDTH],
                    "tile_retina_px": TILE_PX,
                }
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    with _LOCK:
        _STATE["ida_snapshot_id"] = sid
    return sid


IDA_FRAME_CACHE = REPO_ROOT / "outputs" / "cache" / "historical_conus"


def render_ida_conus_frame_png(layer: str, step: int) -> bytes:
    """Full-CONUS 2400×1500 Ida frame for one 10-minute step (disk-cached PNG)."""
    key = _LAYER_ALIAS.get(str(layer).lower(), str(layer).lower())
    if key not in {"goes_ir", "mrms_radar"}:
        raise ValueError(f"unsupported historical frame layer: {layer}")
    idx = int(max(0, min(IDA_N_STEPS - 1, int(step))))
    sid = ensure_ida_2021_icechunk()
    path = IDA_FRAME_CACHE / sid / key / f"{idx:04d}.png"
    if path.exists() and path.stat().st_size > 64:
        return path.read_bytes()
    grid = _read_snapshot_step(sid, key, idx)
    png = _png_bytes(conus_layer_rgba(grid, key, idx))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(png)
        tmp.replace(path)
    except OSError:
        pass
    return png


def render_earthmover_tile_png(
    mode: str,
    run_or_scenario: str,
    layer: str,
    step: int,
    z: int,
    x: int,
    y: int,
    *,
    size: int = TILE_PX,
) -> bytes:
    """Slice a Retina 512×512 XYZ tile from the committed Icechunk snapshot."""
    from PIL import Image

    mode_l = (mode or "live").lower()
    layer_l = _LAYER_ALIAS.get(str(layer).lower(), str(layer).lower())
    size = int(size) or TILE_PX
    cache_key = (mode_l, str(run_or_scenario), layer_l, int(step), int(z), int(x), int(y), size)
    hit = _tile_lru_get(cache_key)
    if hit is not None:
        return hit

    if mode_l == "historical" or str(run_or_scenario).startswith("ida"):
        snapshot_id = ensure_ida_2021_icechunk()
        # Historical step is step index 0..144
        idx = int(max(0, min(IDA_N_STEPS - 1, step if step < 400 else step // STEP_MINUTES)))
    else:
        snapshot_id = str(run_or_scenario)
        if snapshot_id in {"latest", "now", "live", ""}:
            with _LOCK:
                snapshot_id = str((_PIPELINE.get("snapshot_id") or (_STATE.get("payload") or {}).get("snapshot_id") or ""))
        if not snapshot_id:
            frames = generate_nowcast_frames()
            return render_nowcast_tile_png(layer_l, step, z, x, y, frames=frames, size=size, use_disk=False)
        idx = step_index(int(step))

    key = "goes_ir" if layer_l == "goes_ir" else ("nyc_flood_depth" if layer_l == "nyc_flood_depth" else "mrms_radar")
    try:
        grid = _read_snapshot_step(snapshot_id, key, idx)
    except Exception:
        if mode_l == "historical":
            raise
        frames = generate_nowcast_frames()
        return render_nowcast_tile_png(layer_l, step, z, x, y, frames=frames, size=size, use_disk=False)

    data = _render_grid_xyz_tile(
        grid,
        z=z,
        x=x,
        y=y,
        size=size,
        kind="cloud" if key == "goes_ir" else ("flood" if key == "nyc_flood_depth" else "radar"),
    )
    _tile_lru_put(cache_key, data)
    return data


def _read_snapshot_step(snapshot_id: str, key: str, idx: int, *, repo_path: Path | None = None) -> np.ndarray:
    """Read a single timestep from Icechunk (never materialize the full 4D cube)."""
    import icechunk
    import zarr

    root = Path(repo_path) if repo_path is not None else ICECHUNK_REPO
    repo = icechunk.Repository.open_or_create(storage=icechunk.local_filesystem_storage(str(root)))
    session = repo.readonly_session(snapshot_id=str(snapshot_id))
    group = zarr.open_group(store=session.store, mode="r")
    arr = group[key]
    i = int(max(0, min(int(arr.shape[0]) - 1, idx)))
    return np.asarray(arr[i], dtype=np.float32)


def _render_grid_xyz_tile(
    grid: np.ndarray,
    *,
    z: int,
    x: int,
    y: int,
    size: int = TILE_PX,
    kind: str = "radar",
    west: float = CONUS_WEST,
    south: float = CONUS_SOUTH,
    east: float = CONUS_EAST,
    north: float = CONUS_NORTH,
) -> bytes:
    """Crop a CONUS grid to Web Mercator tile bounds and emit a Retina 512 PNG."""
    from PIL import Image

    size = int(size) or TILE_PX
    tw, ts, te, tn = _tile_xyz_to_bbox(z, x, y)
    if te < west or tw > east or tn < south or ts > north:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    grid_nu = _north_up(np.asarray(grid, dtype=np.float32))
    ny, nx = grid_nu.shape
    x0f = (tw - west) / (east - west) * (nx - 1)
    x1f = (te - west) / (east - west) * (nx - 1)
    y0f = (1.0 - (tn - south) / (north - south)) * (ny - 1)
    y1f = (1.0 - (ts - south) / (north - south)) * (ny - 1)
    xa, xb = sorted((float(x0f), float(x1f)))
    ya, yb = sorted((float(y0f), float(y1f)))
    xa_i = int(max(0, math.floor(xa)))
    xb_i = int(min(nx, math.ceil(xb) + 1))
    ya_i = int(max(0, math.floor(ya)))
    yb_i = int(min(ny, math.ceil(yb) + 1))
    if xb_i <= xa_i or yb_i <= ya_i:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    crop = grid_nu[ya_i:yb_i, xa_i:xb_i]
    gy = np.linspace(ya - ya_i, yb - ya_i, size)
    gx = np.linspace(xa - xa_i, xb - xa_i, size)
    Gy, Gx = np.meshgrid(gy, gx, indexing="ij")
    vals = _bilinear_sample_grid(crop, Gy, Gx)
    if kind == "cloud":
        rgba = _colorize_cloud(vals)
    elif kind == "flood":
        rgba = _colorize_depth(vals)
    else:
        rgba = _colorize_dbz(vals)
    # vals already size×size via bilinear — avoid second BICUBIC (creates triangles/banding)
    img = Image.fromarray(np.ascontiguousarray(rgba), "RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def warm_viewport_tiles(
    *,
    mode: str = "live",
    run_or_scenario: str = "latest",
    layers: tuple[str, ...] = ("cloud", "radar"),
    steps: list[int] | None = None,
    zooms_conus: tuple[int, ...] = (3, 4, 5, 6),
    zooms_nyc: tuple[int, ...] = (8, 9, 10, 11),
    budget_s: float = 45.0,
) -> dict[str, Any]:
    """Pre-warm Retina XYZ tiles into the backend LRU (CONUS + NYC viewports)."""
    t0 = time.perf_counter()
    mode_l = (mode or "live").lower()
    if mode_l == "historical":
        ensure_ida_2021_icechunk()
        step_list = steps if steps is not None else list(range(0, IDA_N_STEPS, 6))
    else:
        step_list = steps if steps is not None else list(LEAD_MINUTES[::2])
    n = 0
    deadline = t0 + max(5.0, budget_s)

    def _warm_set(zooms: tuple[int, ...], bbox: tuple[float, float, float, float] | None) -> None:
        nonlocal n
        for layer in layers:
            for step in step_list:
                if time.perf_counter() > deadline:
                    return
                for z in zooms:
                    tile_list = (
                        _bbox_tile_xyz(bbox[0], bbox[1], bbox[2], bbox[3], z)
                        if bbox is not None
                        else _conus_tile_xyz(z)
                    )
                    for zz, x, y in tile_list:
                        if time.perf_counter() > deadline:
                            return
                        try:
                            render_earthmover_tile_png(mode_l, run_or_scenario, layer, int(step), zz, x, y)
                            n += 1
                        except Exception:
                            continue

    _warm_set(zooms_conus, None)
    _warm_set(zooms_nyc, (-75.5, 39.8, -72.0, 41.8))
    return {
        "ok": True,
        "n_tiles": n,
        "mode": mode_l,
        "run_or_scenario": run_or_scenario,
        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "lru_size": len(_TILE_LRU),
        "budget_s": budget_s,
    }


def nyc_series_from_frames(frames: dict[str, Any]) -> dict[str, list[float]]:
    """Mean NYC radar/precip/cloud series length N_STEPS for flood coupling."""
    radar = np.asarray(frames["radar_dbz"])
    precip = np.asarray(frames["precip_mmhr"])
    cloud = np.asarray(frames["cloud_cover"])
    lons = np.asarray(frames["lons"])
    lats = np.asarray(frames["lats"])
    lon_m = (lons >= NYC_WEST) & (lons <= NYC_EAST)
    lat_m = (lats >= NYC_SOUTH) & (lats <= NYC_NORTH)
    out_r, out_p, out_c = [], [], []
    for h in range(radar.shape[0]):
        if lon_m.any() and lat_m.any():
            r = radar[h][lat_m][:, lon_m]
            p = precip[h][lat_m][:, lon_m]
            c = cloud[h][lat_m][:, lon_m]
            out_r.append(round(float(r.mean()) if r.size else 0.0, 3))
            out_p.append(round(float(p.mean()) if p.size else 0.0, 3))
            out_c.append(round(float(c.mean()) if c.size else 0.0, 4))
        else:
            out_r.append(0.0)
            out_p.append(0.0)
            out_c.append(0.0)
    return {"radar_dbz": out_r, "precip_mmhr": out_p, "cloud_cover": out_c}
