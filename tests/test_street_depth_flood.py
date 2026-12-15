"""Street depth flood: NYC DOT cams + ground-plane mask (no cartoon fallback)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from vision.street_depth_flood import (
    CAMERA_CACHE,
    _composite_flood,
    _ground_plane_mask,
    _title_is_outdoor_street,
    fetch_nearest_nyctmc_street_photo,
    fetch_nearest_street_photo,
)


def test_ground_plane_mask_excludes_sky_and_upper_facades() -> None:
    h, w = 120, 160
    depth = np.linspace(0.1, 0.95, h, dtype=np.float32)[:, None]
    depth = np.broadcast_to(depth, (h, w)).copy()
    # Flat lower roadway (low gradient) + noisy upper façades
    depth[: int(h * 0.4)] += np.random.default_rng(0).normal(0, 0.08, (int(h * 0.4), w)).astype(np.float32)
    mask = _ground_plane_mask(depth, horizon_y=0.52)
    assert mask[: int(h * 0.48)].mean() < 0.15
    assert mask[int(h * 0.75) :].mean() > 0.35


def test_composite_never_paints_top_sky_band_blue() -> None:
    h, w = 180, 240
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[:80] = (140, 180, 220)  # sky
    rgb[80:] = (50, 50, 55)  # asphalt
    depth = np.linspace(0.05, 0.9, h, dtype=np.float32)[:, None]
    depth = np.broadcast_to(depth, (h, w)).copy()
    out = _composite_flood(rgb, depth, water_depth_m=0.55, curb_height_m=0.15)
    # Top band must remain sky-colored (not flooded blue)
    top = out[: int(h * 0.35)].astype(np.float32)
    assert float(top[:, :, 2].mean() - top[:, :, 0].mean()) < 90.0
    # Lower roadway should pick up flood cyan/blue
    bot = out[int(h * 0.7) :].astype(np.float32)
    assert float(bot[:, :, 2].mean()) > float(bot[:, :, 0].mean())


def test_rejects_indoor_subway_wikimedia_titles() -> None:
    assert not _title_is_outdoor_street("File:Subway platform snowstorm.jpg")
    assert not _title_is_outdoor_street("File:Indoor lobby Manhattan.jpg")
    assert _title_is_outdoor_street("File:Broadway and Canal Street intersection.jpg")


def test_nyctmc_cache_present_and_ranked(tmp_path: Path, monkeypatch) -> None:
    if not CAMERA_CACHE.exists():
        pytest.skip("optional NYCTMC camera cache missing (outputs/cache/nyctmc_cameras.json)")
    data = json.loads(CAMERA_CACHE.read_text(encoding="utf-8"))
    cams = data.get("cameras") if isinstance(data, dict) else data
    assert isinstance(cams, list) and len(cams) > 100

    # Offline: monkeypatch image fetch to return a tiny JPEG SOI payload
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 1200

    def fake_bytes(url: str, *, timeout: float = 8.0):
        if "image" in url or "cameras/" in url:
            return jpeg
        return None

    monkeypatch.setattr("vision.street_depth_flood._http_bytes", fake_bytes)
    hit = fetch_nearest_nyctmc_street_photo(-73.9875, 40.6786)
    assert hit.get("ok") is True
    assert hit.get("source") == "nyctmc_dot_traffic_camera"
    assert hit.get("image_bytes")


def test_fetch_nearest_never_returns_procedural_cartoon(monkeypatch) -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 1200
    monkeypatch.setattr(
        "vision.street_depth_flood.fetch_nearest_nyctmc_street_photo",
        lambda lon, lat: {
            "ok": True,
            "source": "nyctmc_dot_traffic_camera",
            "title": "Test Cam",
            "image_bytes": jpeg,
            "url": "https://example.invalid/cam.jpg",
        },
    )
    photo = fetch_nearest_street_photo(-74.0, 40.71)
    assert photo["ok"] is True
    assert photo["source"] != "procedural_street_still"
    assert "svg" not in str(photo.get("source", "")).lower()
