"""Real-block urban geometry builder tests."""

from __future__ import annotations

import time
from pathlib import Path

from digital_twin.block_scene_builder import (
    BLOCK_PRESETS,
    build_block_scene,
    build_block_scene_from_preset,
    classify_typology,
    infer_street_axis,
    list_block_presets,
    load_cached_block,
    lonlat_to_local_m,
    progressive_asset_compromise,
)
from app.data_bridge import LEGACY_SHA, SceneConfig, dem_sha_ok, load_product_scene, scene_to_dict

ROOT = Path(__file__).resolve().parents[1]


def test_typology_classification() -> None:
    assert classify_typology(height_m=60, frontage_m=20, area_m2=800, construction_year=2010) == "modern_glass_tower"
    assert classify_typology(height_m=22, frontage_m=12, area_m2=400, construction_year=1920) == "prewar_brick"
    assert classify_typology(height_m=12, frontage_m=6.5, area_m2=90, construction_year=1890) == "brownstone_rowhouse"
    assert classify_typology(height_m=20, frontage_m=30, area_m2=1500, construction_year=1950) == "industrial_loft"
    assert classify_typology(height_m=28, frontage_m=15, area_m2=500, construction_year=1985) == "midrise_masonry"


def test_local_meter_projection_and_street_axis() -> None:
    origin = BLOCK_PRESETS["gowanus_carroll_3rd"]
    dx, dz = lonlat_to_local_m(
        origin["lon"] + 0.001,
        origin["lat"],
        origin_lon=origin["lon"],
        origin_lat=origin["lat"],
    )
    assert dx > 50  # ~85m east
    assert abs(dz) < 5
    scene = build_block_scene_from_preset("gowanus_carroll_3rd", root=ROOT, allow_socrata=False)
    assert scene["n_buildings"] >= 6
    for b in scene["buildings"]:
        assert "footprint_local_m" in b and len(b["footprint_local_m"]) >= 3
        assert b["typology"] in {
            "modern_glass_tower",
            "prewar_brick",
            "brownstone_rowhouse",
            "industrial_loft",
            "midrise_masonry",
        }
        # Local meters relative to click origin stay within ~180m envelope
        xs = [p[0] for p in b["footprint_local_m"]]
        zs = [p[1] for p in b["footprint_local_m"]]
        assert max(abs(min(xs)), abs(max(xs)), abs(min(zs)), abs(max(zs))) < 220
    street = infer_street_axis(
        [
            type("B", (), {"footprint_local_m": b["footprint_local_m"]})()  # type: ignore[misc]
            for b in scene["buildings"][:12]
        ]
    )
    assert "bearing_deg" in street and street["road_width_m"] >= 8
    assert street["curb_height_m"] == 0.15


def test_block_cache_offline_fallback() -> None:
    preset = "manhattan_fulton_water"
    t0 = time.perf_counter()
    first = build_block_scene_from_preset(preset, root=ROOT, allow_socrata=False, use_cache=False)
    assert first["cache_hit"] is False
    assert first["n_buildings"] >= 6
    path_cached = load_cached_block(first["origin"]["lon"], first["origin"]["lat"])
    assert path_cached is not None
    t1 = time.perf_counter()
    second = build_block_scene_from_preset(preset, root=ROOT, allow_socrata=False, use_cache=True)
    elapsed_ms = (time.perf_counter() - t1) * 1000
    assert second["cache_hit"] is True
    assert elapsed_ms < 50  # warm cache should be near-instant
    assert second["n_buildings"] == first["n_buildings"]
    assert (time.perf_counter() - t0) < 30


def test_all_presets_and_progressive_compromise() -> None:
    presets = list_block_presets()
    assert len(presets) == 4
    for p in presets:
        block = build_block_scene(p["lon"], p["lat"], root=ROOT, allow_socrata=False, neighborhood=p["neighborhood"])
        assert block["origin"]["lon"] == p["lon"]
        assert "depth_hourly_m" in block and len(block["depth_hourly_m"]) >= 24
        assert "Deploy_1_5m_Floodwall" in block["interventions_available"]
    assets = [
        {"id": "b1", "kind": "building", "peak_hmax_m": 0.8},
        {"id": "s1", "kind": "subway", "peak_hmax_m": 0.6},
        {"id": "p1", "kind": "substation", "peak_hmax_m": 0.2},
        {"id": "b2", "kind": "building", "peak_hmax_m": 0.05},
    ]
    comp = progressive_asset_compromise(assets, hour=14, hour_scales=[0.2] * 10 + [1.0] * 15)
    assert comp["counts"]["buildings"] >= 1
    assert comp["counts"]["subways"] >= 1
    assert dem_sha_ok()
    assert LEGACY_SHA.startswith("854232ba") and LEGACY_SHA.endswith("f48c")
    assert "data/source" in (ROOT / ".gitignore").read_text()


def test_block_scene_wires_into_product_scene() -> None:
    from app.data_bridge import attach_block_scene

    scene = scene_to_dict(load_product_scene(SceneConfig(hour=14, allow_synthetic=False)))
    out = attach_block_scene(scene, preset_id="gowanus_carroll_3rd", root=ROOT)
    assert out["block_scene"]["n_buildings"] >= 6
    assert out["block_presets"]
    assert "asset_compromise" in out


def test_distinct_block_scenes_across_coordinates() -> None:
    """Two different clicks must never share identical synthetic footprints."""
    a = build_block_scene(-73.989, 40.674, root=ROOT, allow_socrata=False, use_cache=False)
    b = build_block_scene(-74.0055, 40.7070, root=ROOT, allow_socrata=False, use_cache=False)
    c = build_block_scene(-73.7620, 40.7105, root=ROOT, allow_socrata=False, use_cache=False)
    assert a["n_buildings"] >= 6 and b["n_buildings"] >= 6 and c["n_buildings"] >= 6
    assert a["neighborhood"] != b["neighborhood"] or a["buildings"][0]["bin"] != b["buildings"][0]["bin"]
    assert a["buildings"][0]["footprint_local_m"] != b["buildings"][0]["footprint_local_m"]
    assert b["buildings"][0]["footprint_local_m"] != c["buildings"][0]["footprint_local_m"]
    for scene in (a, b, c):
        b0 = scene["buildings"][0]
        assert b0.get("facade_style") in {
            "red_brick",
            "brownstone",
            "limestone",
            "cast_iron",
            "glass_curtain",
        }
        assert b0.get("roof_style") in {"flat_parapet", "pitched", "setback_tower"}
        assert "height_m" in b0
        assert len(scene.get("h_hourly") or scene.get("depth_hourly_m") or []) >= 24
        assert scene.get("street_bearing_deg") is not None or scene["street"].get("street_bearing_deg") is not None
        assert scene.get("road_width_m") or scene["street"].get("road_width_m")
        assert scene.get("neighborhood_typology")
    # Cache path uses lat_lon naming
    from digital_twin.block_scene_builder import _cache_path

    path = _cache_path(-73.989, 40.674)
    assert "40.6740_-73.9890.json" in str(path)
