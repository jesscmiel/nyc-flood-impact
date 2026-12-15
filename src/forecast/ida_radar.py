"""Historical Hurricane Ida (T0 = 2021-09-01 12:00 UTC, 145 × 10 min) radar + cloud fields on the 3 km CONUS canvas.

Radar ("Radar & Precip", ``mrms_radar``)
  * REAL structure: the archived NOAA MRMS MultiSensor QPE 1 h files in ``data/raw/rainfall/mrms_qpe_01h``
    (2021-09-01 12Z … 2021-09-02 23Z) are resampled to the 3 km canvas (same grid as StormScope) and advected between
    hours along the observed ENE storm motion (displacement interpolation, not cross-fading).
  * MODELED sub-hourly detail: advected log-normal convective-cell texture (3–30 km) so cells look like 3 km StormScope
    reflectivity rather than hourly-accumulation blobs.
  * MODELED filler: when MRMS has no rain over NYC but the Earth-2 scene does (the scene's drizzle / wrap-around rain), a
    local asymmetric spiral-band / stratiform field with a dry slot (centred on an approximate Ida remnant-low track) is
    added near NYC only.
  * PINNED NYC rain: a smooth, wide gain field makes the mean rain of the NYC box equal the scene's Earth-2 P50 hourly
    series (linearly interpolated to 10 min, exact at the hourly samples) — so the telemetry pill, flood cells and radar
    always agree.

Cloud ("goes_ir"): rain shield + NE-sheared anvil + fibrous texture, a spiral comma head with a SW dry slot centred on
the same track, over an eastward-drifting synoptic background. No GOES archive is cached, so this layer is modeled.
"""

from __future__ import annotations

import gzip
import logging
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
MRMS_DIR = REPO_ROOT / "data" / "raw" / "rainfall" / "mrms_qpe_01h"
CANVAS_CACHE = REPO_ROOT / "outputs" / "cache" / "ida_mrms_canvas_v1.npz"
T0_TAG = "20210901-120000"  # first usable file; its accumulation window is 11Z–12Z
N_FILES = 36

NYC_CENTER = (-73.98, 40.70)
NYC_BOX = (-74.28, -73.68, 40.48, 40.92)  # west, east, south, north

# Observed Ida-remnant band motion (ENE ≈ 40 kt) in degrees / hour
MOTION_DLON_PER_H = 0.55
MOTION_DLAT_PER_H = 0.40

# Approximate remnant-low track (hours since T0 → lon, lat). Modeled geometry for the filler + comma cloud only.
TRACK = [(0.0, -84.0, 37.5), (6.0, -79.5, 39.5), (14.0, -74.2, 41.2), (24.0, -68.0, 45.0)]

DBZ_MAX = 62.0

# Northeast filler region (south, north, west, east) and its raised-cosine edge taper (°). The spiral + stratiform
# filler only exists inside this box; the 2° cosine ramp means its border is never a visible rectangle.
FILLER_BOX = (33.0, 48.5, -84.0, -63.5)
FILLER_TAPER_DEG = 2.0


def raised_cosine_box(lons: np.ndarray, lats: np.ndarray, box=FILLER_BOX, taper: float = FILLER_TAPER_DEG) -> np.ndarray:
    """(ny, nx) weight: 1 deep inside ``box``, 0 outside, smooth 0.5·(1−cos) ramp over ``taper``° inside each edge."""
    s, n, w, e = box

    def ramp(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
        a = np.clip((x - lo) / taper, 0.0, 1.0)
        b = np.clip((hi - x) / taper, 0.0, 1.0)
        return (0.5 * (1.0 - np.cos(np.pi * a))) * (0.5 * (1.0 - np.cos(np.pi * b)))

    return (ramp(np.asarray(lats, np.float64), s, n)[:, None] * ramp(np.asarray(lons, np.float64), w, e)[None, :]).astype(np.float32)


def track_center(t_h: float) -> tuple[float, float]:
    ts = [p[0] for p in TRACK]
    return float(np.interp(t_h, ts, [p[1] for p in TRACK])), float(np.interp(t_h, ts, [p[2] for p in TRACK]))


# ───────────────────────────── real MRMS → canvas ─────────────────────────────
def _decode_mrms_gz(path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    import pygrib

    with tempfile.NamedTemporaryFile(suffix=".grib2", delete=False) as tmp:
        tmp.write(gzip.open(path).read())
        tmp_path = tmp.name
    try:
        msg = pygrib.open(tmp_path)[1]
        vals = np.ma.filled(msg.values, 0.0).astype(np.float32)
        lats, lons = msg.latlons()
    finally:
        os.unlink(tmp_path)
    lons = np.where(lons > 180, lons - 360, lons)
    return np.where(vals < 0, 0.0, vals), lats[:, 0].astype(np.float64), lons[0, :].astype(np.float64)


def load_mrms_canvas_rates(lons: np.ndarray, lats: np.ndarray, *, use_cache: bool = True) -> np.ndarray:
    """(36, ny, nx) hourly-mean rain rate in mm/hr on the canvas (rows south→north). File k = accumulation ending 12Z+k h."""
    from scipy import ndimage as ndi

    key = np.array([len(lons), len(lats), lons[0], lons[-1], lats[0], lats[-1]], dtype=np.float64)
    if use_cache and CANVAS_CACHE.exists():
        try:
            z = np.load(CANVAS_CACHE)
            if np.allclose(z["key"], key):
                return z["rates"]
        except Exception:
            pass
    files = [MRMS_DIR / f"MRMS_MultiSensor_QPE_01H_Pass1_00.00_{_tag(k)}.grib2.gz" for k in range(N_FILES)]
    missing = [f.name for f in files if not f.exists()]
    if missing:
        raise FileNotFoundError(f"archived MRMS QPE missing for Ida: {missing[:3]}… ({len(missing)} files)")
    LON, LAT = np.meshgrid(lons.astype(np.float64), lats.astype(np.float64))
    rates = np.zeros((N_FILES, len(lats), len(lons)), dtype=np.float32)
    for k, f in enumerate(files):
        vals, lat_axis, lon_axis = _decode_mrms_gz(f)
        dlat = float(lat_axis[1] - lat_axis[0])  # negative when rows run north→south
        dlon = float(lon_axis[1] - lon_axis[0])
        # ~3 km box average (canvas px ≈ 0.023° × 0.033°; MRMS 0.01°) before bilinear sampling
        vals = ndi.uniform_filter(vals, size=(2, 3), mode="nearest")
        rows = (LAT - lat_axis[0]) / dlat
        cols = (LON - lon_axis[0]) / dlon
        rates[k] = ndi.map_coordinates(vals, [rows, cols], order=1, mode="nearest").astype(np.float32)
    try:
        CANVAS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        np.savez(CANVAS_CACHE, key=key, rates=rates)
    except OSError:
        pass
    return rates


def _tag(k: int) -> str:
    h = 12 + k
    day = 1 + h // 24
    return f"202109{day:02d}-{h % 24:02d}0000"


def mrms_nyc_box_mean(rates: np.ndarray, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    ix, iy = _box_slices(lons, lats)
    return rates[:, iy, ix].reshape(rates.shape[0], -1).mean(axis=1)


def _box_slices(lons: np.ndarray, lats: np.ndarray) -> tuple[slice, slice]:
    w, e, s, n = NYC_BOX
    xi = np.where((lons >= w) & (lons <= e))[0]
    yi = np.where((lats >= s) & (lats <= n))[0]
    return slice(int(xi[0]), int(xi[-1]) + 1), slice(int(yi[0]), int(yi[-1]) + 1)


# ───────────────────────────── physics helpers ─────────────────────────────
def rate_to_dbz(rate: np.ndarray) -> np.ndarray:
    """Z = 200 R^1.6 (same relation the StormScope chain inverts)."""
    return (10.0 * math.log10(200.0) + 16.0 * np.log10(np.maximum(rate, 1e-6))).astype(np.float32)


def dbz_to_rate(dbz: np.ndarray, *, dbz_min: float = 15.0, cap: float = 80.0) -> np.ndarray:
    r = np.power(np.power(10.0, np.maximum(dbz, 0.0) / 10.0) / 200.0, 1.0 / 1.6)
    return np.where(dbz >= dbz_min, np.clip(r, 0.0, cap), 0.0).astype(np.float32)


def displayed_rate(rate: np.ndarray, *, dbz_min: float = 15.0) -> np.ndarray:
    """Rate that the committed radar/precip cubes will actually contain for a raw rate field."""
    dbz = np.minimum(rate_to_dbz(rate), DBZ_MAX)
    dbz = np.where(dbz < dbz_min, 0.0, dbz)
    return dbz_to_rate(dbz, dbz_min=dbz_min)


def _std(f: np.ndarray) -> np.ndarray:
    return ((f - float(f.mean())) / max(float(f.std()), 1e-6)).astype(np.float32)


def _tileable(f: np.ndarray) -> np.ndarray:
    """Make a noise field periodic in both axes (sin²/cos² cross-fade with a half-period roll) so advecting it with
    ``mode="wrap"`` never produces seams or mirrored copies. Re-standardised afterwards."""
    ny, nx = f.shape
    wx = np.sin(np.pi * np.arange(nx) / nx) ** 2
    f = f * wx[None, :] + np.roll(f, nx // 2, axis=1) * (1.0 - wx)[None, :]
    wy = np.sin(np.pi * np.arange(ny) / ny) ** 2
    f = f * wy[:, None] + np.roll(f, ny // 2, axis=0) * (1.0 - wy)[:, None]
    return f.astype(np.float32)


def _advect(field: np.ndarray, dy_px: float, dx_px: float, *, mode: str = "constant") -> np.ndarray:
    from scipy import ndimage as ndi

    if abs(dy_px) < 1e-3 and abs(dx_px) < 1e-3:
        return field
    return ndi.shift(field, (dy_px, dx_px), order=1, mode=mode, prefilter=False)


# ───────────────────────────── spiral-band filler ─────────────────────────────
def _angdiff(a: np.ndarray, b: float) -> np.ndarray:
    return np.abs((a - b + math.pi) % (2 * math.pi) - math.pi)


def _spiral_geometry(Lon: np.ndarray, Lat: np.ndarray, center: tuple[float, float]):
    dx = (Lon - center[0]) * 111.0 * np.cos(np.radians(Lat))
    dy = (Lat - center[1]) * 111.0
    return np.hypot(dx, dy), np.arctan2(dy, dx)


def spiral_rain_unit(Lon: np.ndarray, Lat: np.ndarray, t_h: float, warp: np.ndarray, cell: np.ndarray, patch: np.ndarray) -> np.ndarray:
    """Unit-scale (≈0–1) asymmetric spiral-band rain around the remnant low (no smooth domes).

    Two narrow log-spiral arms (sheared by the low-frequency ``warp`` noise), heavier NW of centre, SW dry slot,
    embedded convective ``cell`` texture, and a *patchy* stratiform shield (``patch`` ≥ 0 gates it into ragged
    cells so the 15 dBZ edge is irregular, like real reflectivity). Tapered towards NYC.
    """
    center = track_center(t_h)
    r, th = _spiral_geometry(Lon, Lat, center)
    phase = 2.0 * (th + 0.85 * np.log(np.maximum(r, 25.0) / 120.0)) + 2.6 * (warp - 0.5)
    arm = np.clip(0.5 * (1.0 + np.cos(phase)), 0.0, 1.0) ** 4.0
    env = np.exp(-((r / 480.0) ** 2))
    asym = 0.5 * (1.0 + np.cos(th - math.radians(135.0)))  # heavier NW of the low
    dry = 1.0 - 0.95 * np.exp(-((_angdiff(th, math.radians(-100.0)) / math.radians(38.0)) ** 2)) * np.clip(r / 90.0, 0.0, 1.0) * (r < 650.0)
    core = np.exp(-((r / 60.0) ** 2))
    strat = 0.22 * env * (0.4 + 0.6 * asym) * patch
    bands = 1.0 * arm * env * (0.3 + 0.7 * asym) * (0.25 + 0.75 * patch)
    dnyc = np.hypot((Lon - NYC_CENTER[0]) * math.cos(math.radians(NYC_CENTER[1])), Lat - NYC_CENTER[1])
    floor = 0.06 * np.exp(-((dnyc / 3.0) ** 2)) * patch
    taper = np.exp(-((dnyc / 5.5) ** 2))
    return (((strat + bands + 0.3 * core) * dry + floor) * cell * taper).astype(np.float32)


# ───────────────────────────── main builder ─────────────────────────────
def build_ida_fields(
    lons: np.ndarray,
    lats: np.ndarray,
    *,
    n_steps: int,
    step_minutes: int,
    target_nyc_mmhr_hourly: list[float] | None,
    base_cloud: np.ndarray,
    radar_dbz_min: float = 15.0,
    seed: int = 20210901,
    progress: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Return ``radar`` (dBZ), ``cloud`` (0..1), ``precip`` (mm/hr) cubes + diagnostics. Rows run south→north."""
    from scipy import ndimage as ndi

    from forecast.stormscope_nowcast import _domain_warp_fbm, _fbm2d, _precip_from_dbz

    ny, nx = len(lats), len(lons)
    dlon = float(lons[1] - lons[0])
    dlat = float(lats[1] - lats[0])
    Lon, Lat = np.meshgrid(lons.astype(np.float32), lats.astype(np.float32))
    ix, iy = _box_slices(lons, lats)
    rates = load_mrms_canvas_rates(lons, lats)
    m_box = mrms_nyc_box_mean(rates, lons, lats)

    # target NYC series on the 10-min axis (exact at the hourly samples)
    hours_t = np.arange(n_steps) * step_minutes / 60.0
    if target_nyc_mmhr_hourly is not None and len(target_nyc_mmhr_hourly) >= 2:
        tgt_h = np.asarray(target_nyc_mmhr_hourly, dtype=np.float64)
        target = np.interp(hours_t, np.arange(len(tgt_h)), tgt_h)
        target_src = "earth2_scene_P50"
    else:
        target = None
        target_src = "none (real MRMS NYC rain)"

    # persistent convective-cell textures (two fields cross-fade slowly; both advect with the storm)
    tex_a = _std(_tileable(_domain_warp_fbm(ny, nx, seed=seed + 3, octaves=6, warp=0.25)))
    tex_b = _std(_tileable(_domain_warp_fbm(ny, nx, seed=seed + 5, octaves=6, warp=0.25)))
    fib_a = _std(_tileable(_fbm2d(ny, nx, seed=seed + 9, octaves=5, aniso_x=2.4, aniso_y=0.45)))
    ctex_a = _std(_tileable(_domain_warp_fbm(ny, nx, seed=seed + 51, octaves=6, warp=0.35)))
    ctex_b = _std(_tileable(_domain_warp_fbm(ny, nx, seed=seed + 53, octaves=6, warp=0.35)))
    bg_patch = np.clip((_tileable(_domain_warp_fbm(ny, nx, seed=seed + 61, octaves=6, warp=0.4)) - 0.58) / 0.3, 0.0, 1.0).astype(np.float32)
    patch_a = _std(_tileable(_fbm2d(ny, nx, seed=seed + 21, octaves=6, aniso_x=1.5, aniso_y=0.8)))
    hi_a = _std(_tileable(_fbm2d(ny, nx, seed=seed + 33, octaves=7, persistence=0.62, aniso_x=1.0, aniso_y=1.0)))
    # fine convective-cell field: ~3–15 km features (finest scales of the 3 km canvas), advected + slowly evolving
    fine_a = _std(_tileable(_fbm2d(ny, nx, seed=seed + 41, octaves=6, persistence=0.62, base=60, aniso_x=1.0, aniso_y=1.0)))
    fine_b = _std(_tileable(_fbm2d(ny, nx, seed=seed + 43, octaves=6, persistence=0.62, base=60, aniso_x=1.0, aniso_y=1.0)))
    warp_f = _domain_warp_fbm(ny, nx, seed=seed + 13, octaves=3, warp=0.2)
    # spiral filler lives in the NE box only (cheap), feathered by a 2-D raised cosine → no rectangular border
    fs, fn, fw, fe = FILLER_BOX
    wy0, wy1 = int(np.searchsorted(lats, fs)), int(np.searchsorted(lats, fn, side="right"))
    wx0, wx1 = int(np.searchsorted(lons, fw)), int(np.searchsorted(lons, fe, side="right"))
    win = (slice(wy0, min(wy1, ny)), slice(wx0, min(wx1, nx)))
    feather = raised_cosine_box(lons, lats)
    dnyc2 = (((Lon - NYC_CENTER[0]) * math.cos(math.radians(NYC_CENTER[1]))) ** 2 + (Lat - NYC_CENTER[1]) ** 2)
    gain_w = np.exp(-dnyc2 / (10.0**2)).astype(np.float32)  # wide taper → no hole/bullseye around NYC
    gain_w_box = gain_w[iy, ix]

    radar = np.zeros((n_steps, ny, nx), dtype=np.float32)
    cloud = np.zeros((n_steps, ny, nx), dtype=np.float32)
    nyc_mean = np.zeros(n_steps, dtype=np.float64)
    gains = np.zeros(n_steps, dtype=np.float64)
    ds = 3  # cloud shield works at ≈ 0.07°×0.1°
    sig1 = (0.8 / (dlat * ds), 0.8 / (dlon * ds))
    sig2 = (2.6 / (dlat * ds), 2.6 / (dlon * ds))

    for s in range(n_steps):
        t_h = hours_t[s]
        # ── real MRMS, displacement-interpolated between the two bracketing hourly files ──
        kk = int(math.floor(t_h + 0.5))
        a = t_h + 0.5 - kk  # 0 at the centre of the window ending at file kk (centre = kk − 0.5 h)
        kk = min(max(kk, 0), N_FILES - 2)
        sx, sy = MOTION_DLON_PER_H / dlon, MOTION_DLAT_PER_H / dlat
        m0 = _advect(rates[kk], a * sy, a * sx)
        m1 = _advect(rates[kk + 1], -(1 - a) * sy, -(1 - a) * sx)
        M = (1 - a) * m0 + a * m1
        # ── sub-hourly convective cells, advected with the storm ──
        mix = 0.5 * (1.0 - math.cos(2 * math.pi * t_h / 3.0))
        tx, ty = t_h * sx, t_h * sy
        tex = _advect((1 - mix) * tex_a + mix * tex_b, ty, tx, mode="wrap")
        hi = _advect(hi_a, ty, tx, mode="wrap")  # fine (3–10 km) cell cores
        sigma = 0.62
        fmix = 0.5 * (1.0 - math.cos(2 * math.pi * t_h / 0.9))  # cells grow/decay on ~1 h scale
        fine = _advect((1 - fmix) * fine_a + fmix * fine_b, ty, tx, mode="wrap")
        conv = np.clip(M / 4.0, 0.0, 1.0)  # embedded cells strengthen with rain rate
        cell = np.exp(
            sigma * tex + (0.35 + 0.45 * conv) * fine + 0.45 * np.clip(hi, 0.0, None) * np.clip(M / 6.0, 0.0, 1.0) - 0.5 * sigma * sigma - 0.1
        )
        M = M * cell
        # ── pin the NYC-box mean to the scene series ──
        # real MRMS over-delivers  → scale the (real) field down with a wide smooth gain (keeps structure, no hole)
        # real MRMS under-delivers → keep it physical and add a LOCAL spiral-band + stratiform filler scaled to make up
        #                            the shortfall (never inflating the real rain around it)
        R = M
        G = 1.0
        if target is not None:
            tgt = float(target[s])
            box_m = M[iy, ix]
            m0 = float(displayed_rate(box_m).mean())
            if tgt <= 0.0:
                R, G = np.zeros_like(M), 0.0
            elif m0 >= tgt:
                def _m(gv: float) -> float:
                    return float(displayed_rate(box_m * (1.0 + (gv - 1.0) * gain_w_box)).mean())

                lo, hi = 1e-3, 1.0
                for _ in range(40):  # monotone in G → bisect in log-space
                    mid = math.sqrt(lo * hi)
                    if _m(mid) < tgt:
                        lo = mid
                    else:
                        hi = mid
                G = math.sqrt(lo * hi)
                R = M * (1.0 + (G - 1.0) * gain_w)
            else:
                Sw = np.zeros_like(M)
                patch = np.clip(0.55 + 0.9 * _advect(patch_a, ty * 0.7, tx * 0.7, mode="wrap")[win], 0.0, 1.6) ** 2
                Sw[win] = spiral_rain_unit(Lon[win], Lat[win], t_h, warp_f[win], np.exp(0.9 * tex[win] - 0.4), patch)
                # textured stratiform floor (cell-modulated → ragged 15 dBZ edge, never a dome) so the scene's drizzle /
                # wrap-around rain is always representable even when the spiral arms miss the city
                F = (Sw + 0.35 * np.exp(-dnyc2 / 12.0) * np.exp(1.1 * tex + 0.7 * fine - 0.9)) * feather
                F_box = F[iy, ix]

                def _mf(gv: float) -> float:
                    return float(displayed_rate(box_m + gv * F_box).mean())

                lo, hi = 0.0, 5000.0
                if _mf(hi) <= tgt:
                    G = hi
                else:
                    for _ in range(50):
                        mid = 0.5 * (lo + hi)
                        if _mf(mid) < tgt:
                            lo = mid
                        else:
                            hi = mid
                    G = 0.5 * (lo + hi)
                R = M + G * F
            gains[s] = G
            fin = float(displayed_rate(R[iy, ix]).mean())
            if abs(fin - tgt) > max(0.03 * tgt, 0.08):
                logger.warning("Ida radar NYC pin residual %.3f mm/hr at step %d (target %.3f)", fin - tgt, s, tgt)
        dbz = np.minimum(rate_to_dbz(R), DBZ_MAX)
        dbz = np.where(dbz < radar_dbz_min, 0.0, dbz).astype(np.float32)
        radar[s] = dbz
        nyc_mean[s] = float(dbz_to_rate(dbz[iy, ix]).mean())

        # ── cloud: rain shield + anvil + spiral comma + dry slot + fibrous texture ──
        foot = (R[::ds, ::ds] > 0.4).astype(np.float32)
        s1 = ndi.gaussian_filter(foot, sig1)
        s2 = ndi.gaussian_filter(foot, sig2)
        anvil = _advect(s2, 2.2 / (dlat * ds), 2.6 / (dlon * ds))
        shield_ds = np.clip(1.25 * s1 + 0.75 * s2 + 0.55 * anvil, 0.0, 1.0)
        shield = ndi.zoom(shield_ds, (ny / shield_ds.shape[0], nx / shield_ds.shape[1]), order=1)[:ny, :nx]
        center = track_center(t_h)
        r, th = _spiral_geometry(Lon, Lat, center)  # full canvas: no window seams
        flow_tex = _advect(0.6 * ctex_a + 0.4 * ctex_b, ty * 0.8, tx * 0.8, mode="wrap")
        grain = _advect(fine_a, ty, tx, mode="wrap")
        phase = 2.0 * (th + 0.7 * np.log(np.maximum(r, 40.0) / 200.0)) + 1.8 * (warp_f - 0.5) + 0.9 * flow_tex
        arms = np.clip(0.5 * (1.0 + np.cos(phase)), 0.0, 1.0) ** 2.0
        comma_env = np.exp(-((r / 1100.0) ** 1.6)) * (0.40 + 0.60 * 0.5 * (1 + np.cos(th - math.radians(120.0))))
        # smooth SW dry slot (no hard radius cut): wedge × radial band
        dry_c = 1.0 - 0.94 * np.exp(-((_angdiff(th, math.radians(-105.0)) / math.radians(40.0)) ** 2)) * (1.0 - np.exp(-((r / 140.0) ** 2))) * np.exp(-((r / 800.0) ** 4))
        ramp = 0.55 + 0.45 * min(1.0, t_h / 4.0)
        comma = comma_env * (0.12 + 0.88 * arms) * dry_c * ramp
        fibre = np.clip(0.62 + 0.30 * flow_tex + 0.16 * grain, 0.12, 1.25)
        storm_c = np.clip(np.maximum(shield * (0.40 + 0.60 * fibre) * (0.70 + 0.30 * arms), comma * 1.05 * fibre), 0.0, 1.0)
        bg = _advect(bg_patch, 0.0, 0.5 * t_h / dlon, mode="wrap")  # patchy synoptic cloud drifts east
        c = np.maximum(0.45 * bg * (1.0 - 0.85 * storm_c), storm_c)
        cloud[s] = np.where(c < 0.08, 0.0, c).astype(np.float32)
        if progress and s % 12 == 0:
            progress(s)

    precip = _precip_from_dbz(radar)
    return {
        "radar": radar,
        "cloud": cloud,
        "precip": precip,
        "nyc_box_mean_mmhr": nyc_mean,
        "nyc_target_mmhr": None if target is None else target,
        "nyc_target_source": target_src,
        "gain": gains,
        "mrms_nyc_box_mean_mmhr": m_box,
    }
