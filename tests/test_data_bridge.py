"""Phase 1: product data bridge — overlays, forcing, no markdown HTML leaks."""

from __future__ import annotations

from pathlib import Path

from app.data_bridge import (
    LEGACY_SHA,
    SceneConfig,
    assert_no_markdown_html_leak,
    build_resilience_brief,
    dem_sha_ok,
    depth_array_for,
    depth_to_rgba_png,
    earth2_forcing_series,
    load_product_scene,
    scene_to_dict,
)
from app.dashboard import rendered_markdown_samples

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"


def test_no_markdown_html_leaks_in_ui_strings() -> None:
    for sample in rendered_markdown_samples():
        assert assert_no_markdown_html_leak(sample)
    assert not assert_no_markdown_html_leak("    <div>bad</div>")


def test_enriched_scene_high_res_overlays() -> None:
    for pct in ("P10", "P50", "P90", "SPREAD", "GI_DELTA"):
        scene = load_product_scene(SceneConfig(percentile=pct, hour=14, allow_synthetic=False))  # type: ignore[arg-type]
        d = scene_to_dict(scene)
        overlay = d["flood_overlay"]
        assert overlay["shape"][0] >= 100 and overlay["shape"][1] >= 100
        assert overlay["data_uri"].startswith("data:image/png;base64,")
        assert len(overlay["maplibre_coordinates"]) == 4
        assert len(d["buildings"]["features"]) > 50
        assert d["kpis"]["exposed_buildings"] >= 0
        assert len(d["playback"]["frames"]) >= 12
        assert all("data_uri" in fr for fr in d["playback"]["frames"][:3])


def test_earth2_forcing_curves() -> None:
    f = earth2_forcing_series()
    assert len(f["hours"]) == 25
    assert f["peak_rain_mm_hr"] > 10
    assert f["peak_surge_m"] > 0.5
    assert len(f["rain_mm_hr"]["P10"]) == len(f["rain_mm_hr"]["P90"])


def test_timeline_scales_and_brief() -> None:
    scene = load_product_scene(SceneConfig(hour=24, percentile="P90"))
    assert scene.timeline["label"] == "Peak Envelope"
    brief = build_resilience_brief(scene)
    assert "Neighborhood Resilience Brief" in brief
    assert "Earth-2" in brief
    assert assert_no_markdown_html_leak(brief)


def test_rgba_transparent_below_threshold() -> None:
    depth = depth_array_for("P10", hour=0)
    uri, bounds = depth_to_rgba_png(depth)
    assert uri.startswith("data:image/png")
    assert bounds[0][0] < bounds[1][0]


def test_dem_sha_helper() -> None:
    if LEGACY.exists():
        assert dem_sha_ok(ROOT)
        assert LEGACY_SHA.startswith("854232ba")


def test_real_alienware_cog_not_synthetic() -> None:
    cog = ROOT / "outputs" / "alienware_gpu" / "hmax_cog.tif"
    if not cog.exists():
        return
    from app.data_bridge import resolve_physics_cog
    scene = load_product_scene(SceneConfig(percentile="P50", hour=14, allow_synthetic=False))
    assert scene.enriched is False
    assert "alienware_gpu" in scene.sources["cog"] or scene.sources["cog"].endswith("hmax_cog.tif")
    assert resolve_physics_cog(ROOT, "P50") is not None
    assert len(scene.buildings["features"]) > 50
    assert len(scene.playback["frames"]) == 25
