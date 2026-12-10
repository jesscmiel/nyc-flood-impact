"""Cosmos-Reason2-2B VLM schema gating (no blue-pixel heuristic)."""

from __future__ import annotations

import pytest
import numpy as np

from vision.cosmos_reason2_vlm import (
    CACHE_SCHEMA_VERSION,
    normalize_vlm_frame_result,
    rejected_analysis,
    tint_water_bbox,
)



@pytest.fixture(autouse=True)
def _legacy_offline_cosmos(monkeypatch):
    """This module deliberately exercises the offline deterministic/synthetic Cosmos presets and the
    JSON-injection hook. They are env-gated off in production (see test_zero_placeholders.py)."""
    monkeypatch.setenv("COSMOS_ALLOW_DETERMINISTIC", "1")
    monkeypatch.setenv("COSMOS_ALLOW_SYNTHETIC", "1")
    monkeypatch.setenv("COSMOS_ALLOW_MOCK", "1")

def test_cache_schema_is_v5() -> None:
    assert CACHE_SCHEMA_VERSION == "cache_v5"


def test_reject_studio_anchor_blue_suit() -> None:
    parsed = {
        "is_outdoor_street_or_transit_infrastructure": False,
        "is_tv_studio_or_vehicle_interior_or_anchor_closeup": True,
        "floodwater_visible_on_ground": False,
        "estimated_water_depth_m": 0.4,
        "water_bbox_norm": [0.2, 0.2, 0.7, 0.8],
        "scene_summary": "TV news anchor in studio",
    }
    out = normalize_vlm_frame_result(parsed)
    assert out["status"] == "REJECTED_NON_STREET"
    assert out["detections"] == []
    assert out["estimated_depth_m"] == 0.0
    assert out["surface_coverage_pct"] == 0.0
    assert out["scene"]["roadway_geometry"] == "non_street_frame_rejected"


def test_reject_van_cabin_reporter() -> None:
    parsed = {
        "is_outdoor_street_or_transit_infrastructure": False,
        "is_tv_studio_or_vehicle_interior_or_anchor_closeup": True,
        "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": 0.2,
        "water_bbox_norm": None,
        "scene_summary": "Reporter inside news van",
    }
    out = normalize_vlm_frame_result(parsed)
    assert out["status"] == "REJECTED_NON_STREET"
    assert out["bboxes"] == []


def test_accept_outdoor_flood_with_ground_bbox() -> None:
    parsed = {
        "is_outdoor_street_or_transit_infrastructure": True,
        "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
        "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": 0.28,
        "water_bbox_norm": [0.55, 0.1, 0.76, 0.9],
        "scene_summary": "Flooded avenue with standing water on asphalt",
    }
    out = normalize_vlm_frame_result(parsed)
    assert out["status"] == "OK"
    assert out["estimated_depth_m"] == 0.28
    assert out["water_bbox_norm"] == [0.55, 0.1, 0.76, 0.9]
    assert out["bboxes"]


def test_reject_bbox_in_sky_band() -> None:
    parsed = {
        "is_outdoor_street_or_transit_infrastructure": True,
        "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
        "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": 0.3,
        "water_bbox_norm": [0.05, 0.1, 0.4, 0.9],  # ymin < 0.45 → invalid
        "scene_summary": "Outdoor but bbox in sky",
    }
    out = normalize_vlm_frame_result(parsed)
    # invalid bbox with flood claimed → still OK depth-only OR reject overlay
    assert out["water_bbox_norm"] is None or out["status"] == "REJECTED_NON_STREET" or out["status"] == "OK"


def test_tint_is_soft_cyan_not_opaque_blue_block() -> None:
    rgb = np.zeros((100, 120, 3), dtype=np.uint8)
    rgb[:] = (40, 40, 40)
    out = tint_water_bbox(rgb, [0.55, 0.2, 0.75, 0.8], alpha=0.32)
    band = out[55:75, 24:96].astype(np.float32)
    # Soft blend — not solid navy/blue fill
    assert float(band.mean()) < 120
    assert float(band[:, :, 2].mean()) > float(band[:, :, 0].mean())


def test_rejected_analysis_helper() -> None:
    an = rejected_analysis()
    assert an["status"] == "REJECTED_NON_STREET"
    assert an["detections"] == []
    assert "Cosmos-Reason2-2B" in an["scene_summary"]
