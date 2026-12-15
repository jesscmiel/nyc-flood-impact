"""Historical Ida radar (mrms_radar) + cloud (goes_ir) fields: real MRMS structure, NYC rain pinned to the scene,
benchmark flood depths untouched, no bullseye."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
from scipy import ndimage as ndi

import forecast.stormscope_nowcast as N
from forecast import ida_radar as I

_REPO = Path(__file__).resolve().parents[1]
_MRMS_SAMPLE = (
    _REPO
    / "data"
    / "raw"
    / "rainfall"
    / "mrms_qpe_01h"
    / "MRMS_MultiSensor_QPE_01H_Pass1_00.00_20210901-120000.grib2.gz"
)
_GOES_MANIFEST = _REPO / "data" / "raw" / "goes16" / "ida_2021_c13" / "manifest.json"
_ICECHUNK_META = _REPO / "outputs" / "nowcast" / "icechunk_repo" / "ida_2021_meta.json"
_HAS_MRMS = _MRMS_SAMPLE.is_file()
_HAS_IDA_RADAR_ARCHIVES = _HAS_MRMS and _GOES_MANIFEST.is_file() and _ICECHUNK_META.is_file()


@pytest.fixture(scope="module")
def sid() -> str:
    if not _HAS_IDA_RADAR_ARCHIVES:
        pytest.skip(
            "optional Ida MRMS/GOES/icechunk archives missing "
            "(fetch_ida_historical_archives + local nowcast icechunk)"
        )
    return N.ensure_ida_2021_icechunk()


@pytest.fixture(scope="module")
def axes():
    lons = np.linspace(N.CONUS_WEST, N.CONUS_EAST, N.GEN_PNG_WIDTH, dtype=np.float32)
    lats = np.linspace(N.CONUS_SOUTH, N.CONUS_NORTH, N.GEN_PNG_HEIGHT, dtype=np.float32)
    return lons, lats


@pytest.fixture(scope="module")
def scene_rain_p50() -> list[float]:
    from api.server import _load_raw_product_scene

    return [float(v) for v in _load_raw_product_scene(event_id="ida_2021", scenario="S01", quantile="P50")["earth2_forcing"]["rain_mm_hr"]["P50"]]


def _ne_window(lons, lats):
    return (
        slice(int(np.searchsorted(lats, 37.0)), int(np.searchsorted(lats, 45.0))),
        slice(int(np.searchsorted(lons, -80.0)), int(np.searchsorted(lons, -68.0))),
    )


def test_rate_dbz_roundtrip_and_threshold() -> None:
    r = np.array([0.5, 2.0, 10.0, 40.0], dtype=np.float32)
    assert np.allclose(I.dbz_to_rate(I.rate_to_dbz(r)), r, rtol=1e-3)
    assert float(I.displayed_rate(np.array([0.05], dtype=np.float32))[0]) == 0.0  # below the 15 dBZ display floor


@pytest.mark.skipif(not _HAS_MRMS, reason="optional archived MRMS QPE missing (data/raw/rainfall/mrms_qpe_01h)")
def test_archived_mrms_is_decoded_and_peaks_at_the_real_ida_hour(axes) -> None:
    lons, lats = axes
    rates = I.load_mrms_canvas_rates(lons, lats)
    assert rates.shape == (I.N_FILES, len(lats), len(lons)) and np.isfinite(rates).all() and rates.min() >= 0.0
    box = I.mrms_nyc_box_mean(rates, lons, lats)
    # file k = 12Z+k h ; the real NYC peak (Central Park 3.15 in/hr) is the 02Z Sept 2 file = T+14 h (the scene's peak hour)
    assert int(np.argmax(box)) == 14
    assert float(box[14]) > 20.0 and float(box[:3].max()) < 3.0


def test_nyc_rain_is_pinned_to_the_scene_series_in_mm_and_in_per_hr(sid, axes, scene_rain_p50) -> None:
    lons, lats = axes
    ix, iy = I._box_slices(lons, lats)
    tgt = np.interp(np.arange(145) / 6.0, np.arange(len(scene_rain_p50)), scene_rain_p50)
    for s in (0, 12, 30, 44, 48, 60, 72, 85, 100, 114, 144):  # incl. T+0, T+7h20m, Peak T+14h10m, MRMS-dry hours
        box = float(I.dbz_to_rate(N._read_snapshot_step(sid, "mrms_radar", s)[iy, ix]).mean())
        assert abs(box - tgt[s]) <= max(0.03 * tgt[s], 0.08), (s, box, tgt[s])
    peak = float(I.dbz_to_rate(N._read_snapshot_step(sid, "mrms_radar", 85)[iy, ix]).mean())
    assert peak / 25.4 == pytest.approx(tgt[85] / 25.4, rel=0.05)  # in/hr pill value


def test_radar_is_cellular_not_a_bullseye(sid, axes) -> None:
    lons, lats = axes
    win = _ne_window(lons, lats)
    Lon, Lat = np.meshgrid(lons, lats)
    base_c, base_r = N._hires_filament_seed(Lon, Lat, peak_dbz=55.0, dry_clear=False, seed=20210901)
    for s in (44, 85):
        new = N._read_snapshot_step(sid, "mrms_radar", s)[win]
        legacy = N._ida_legacy_step_fields(Lon[win], Lat[win], base_c[win], base_r[win], s)[1]
        n_new, n_old = ndi.label(new >= 35)[1], ndi.label(legacy >= 35)[1]
        assert n_new >= 8 and n_new > 5 * max(n_old, 1), (s, n_new, n_old)
        wet = new > 0
        grad_new = float(np.hypot(*np.gradient(new))[wet].mean())
        grad_old = float(np.hypot(*np.gradient(legacy))[legacy > 0].mean()) if (legacy > 0).any() else 0.0
        assert grad_new > 1.5 * grad_old, (s, grad_new, grad_old)
    assert float(N._read_snapshot_step(sid, "mrms_radar", 85)[win].max()) >= 45.0


def test_frames_are_temporally_coherent(sid, axes) -> None:
    lons, lats = axes
    win = _ne_window(lons, lats)
    frames = [N._read_snapshot_step(sid, "mrms_radar", s)[win] for s in range(80, 86)]
    for a, b in zip(frames, frames[1:]):
        assert float(np.corrcoef(a.ravel(), b.ravel())[0, 1]) > 0.85, "cells must advect smoothly, not flicker"


def test_cloud_is_the_real_goes16_c13_scan_not_a_modeled_field(sid, axes) -> None:
    """The served Ida cloud layer must equal the archived GOES-16 C13 scan for that step (no modeled texture)."""
    from forecast import goes_archive as G

    lons, lats = axes
    for s in (0, 44, 85, 144):
        stored = N._read_snapshot_step(sid, "goes_ir", s)
        man = json.loads((G.GOES_DIR / "manifest.json").read_text())["steps"][s]
        f = G.GOES_DIR / man["file"]
        expect = N._tb_to_cloud_norm(G.GeosCanvasMap(f, lons, lats).tb(f))
        expect = np.where(expect < 0.08, 0.0, expect)
        assert np.allclose(stored, expect, atol=1e-3), s
    cloud = N._read_snapshot_step(sid, "goes_ir", 85)
    assert 0.0 <= float(cloud.min()) and float(cloud.max()) <= 1.0
    edge = (cloud > 0.08) & ~ndi.binary_erosion(cloud > 0.08, iterations=2)
    assert float(edge.sum()) > 0.02 * float((cloud > 0.08).sum()), "real cloud edges are ragged, not smooth blobs"


def test_flood_depth_raster_is_unchanged_by_the_radar_rewrite(sid, axes) -> None:
    """Committed ``nyc_flood_depth`` must equal the legacy-field → shared-physics path (benchmark depths do not move)."""
    lons, lats = axes
    Lon, Lat = np.meshgrid(lons, lats)
    base_c, base_r = N._hires_filament_seed(Lon, Lat, peak_dbz=55.0, dry_clear=False, seed=20210901)
    xs = np.where((lons >= N.NYC_WEST - 0.3) & (lons <= N.NYC_EAST + 0.3))[0]
    ys = np.where((lats >= N.NYC_SOUTH - 0.3) & (lats <= N.NYC_NORTH + 0.3))[0]
    w = (slice(int(ys[0]), int(ys[-1]) + 1), slice(int(xs[0]), int(xs[-1]) + 1))
    legacy = np.stack([N._ida_legacy_step_fields(Lon[w], Lat[w], base_c[w], base_r[w], s)[1] for s in range(145)]).astype(np.float32)
    ref, _, _ = N.nyc_flood_depth_cube(N._precip_from_dbz(legacy), lons[w[1]], lats[w[0]])
    stored = np.stack([N._read_snapshot_step(sid, "nyc_flood_depth", s) for s in range(145)])
    assert np.allclose(stored, ref, atol=1e-5)


def test_historical_frame_endpoint_serves_crisp_pngs_with_cache_bust(sid) -> None:
    import io

    from fastapi.testclient import TestClient
    from PIL import Image

    from api.server import create_app

    c = TestClient(create_app())
    for layer in ("mrms_radar", "goes_ir"):
        r = c.get(f"/api/historical/ida_2021/conus/{layer}/85.png", params={"v": "mrms-qpe-v3"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        im = np.asarray(Image.open(io.BytesIO(r.content)).convert("RGBA"))
        assert im.shape[:2] == (N.FRAME_OUT_HEIGHT, N.FRAME_OUT_WIDTH)
        assert (im[..., 3] > 0).mean() > 0.01


def test_ne_filler_box_is_a_smooth_raised_cosine_feather() -> None:
    """The NE spiral/stratiform filler weight has no hard rectangular border (2° raised-cosine taper)."""
    lons = np.linspace(-125, -66, 1800, dtype=np.float32)
    lats = np.linspace(24, 50, 1125, dtype=np.float32)
    w = I.raised_cosine_box(lons, lats)
    s, n, west, east = I.FILLER_BOX
    assert w.shape == (1125, 1800) and float(w.min()) == 0.0 and float(w.max()) == pytest.approx(1.0)
    iy = lambda la: int(np.argmin(abs(lats - la)))  # noqa: E731
    ix = lambda lo: int(np.argmin(abs(lons - lo)))  # noqa: E731
    assert w[iy(40.7), ix(-74.0)] == pytest.approx(1.0)  # NYC untouched → NYC pin unchanged
    assert w[iy(s - 0.5), ix(-74.0)] == 0.0 and w[iy(40.7), ix(west - 0.5)] == 0.0  # zero outside the box
    assert 0.0 < w[iy(s + 1.0), ix(-74.0)] < 1.0  # inside the taper band
    # max step between neighbouring pixels ≤ analytic raised-cosine slope (π/2 per taper) × pixel size (+ slack)
    dlat, dlon = float(lats[1] - lats[0]), float(lons[1] - lons[0])
    lim = (math.pi / 2.0) / I.FILLER_TAPER_DEG
    assert float(np.abs(np.diff(w, axis=0)).max()) <= lim * dlat * 1.05
    assert float(np.abs(np.diff(w, axis=1)).max()) <= lim * dlon * 1.05
