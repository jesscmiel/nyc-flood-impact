"""Smoke tests for the executive dashboard product surface."""

from __future__ import annotations

from app.dashboard import (
    STORY_PRESETS,
    apply_story_preset,
    build_asset_triage_table,
    build_blindspot_figure,
    build_earth2_figure,
    build_floodnet_scatter,
    build_gi_roi_figure,
    build_pydeck_viewport,
    provenance_badge_html,
    rendered_markdown_samples,
)
from app.data_bridge import assert_no_markdown_html_leak, load_product_scene, scene_to_dict
from viz.webgl_flood_map import (
    build_map_html,
    ensure_maplibre_assets,
    map_html_has_dual_engines,
    map_html_has_no_streamlit_leak_markers,
    map_html_has_playback_controls,
    map_html_uses_keyless_basemap,
)


def test_markdown_surface_has_zero_html_leaks() -> None:
    for s in rendered_markdown_samples():
        assert assert_no_markdown_html_leak(s)
        assert "<pre><code>" not in s.replace(" ", "").lower().replace("\n", "")


def test_map_html_component_is_self_contained() -> None:
    assert ensure_maplibre_assets()["ok"] is True
    scene = scene_to_dict(load_product_scene())
    html = build_map_html(scene, height_px=780)
    assert map_html_has_no_streamlit_leak_markers(html)
    assert map_html_uses_keyless_basemap(html)
    assert map_html_has_playback_controls(html)
    assert map_html_has_dual_engines(html)
    assert "unpkg.com/maplibre-gl" not in html
    assert "fill-extrusion" in html
    assert "Flood Surface" in html
    assert "hud-transport" in html
    assert "FallbackMapEngine" in html
    assert len(scene["buildings"]["features"]) > 100
    assert len((scene.get("playback") or {}).get("frames") or []) >= 12
    # First paint defaults to a visible flooded hour (not dry T+00)
    assert (scene.get("config") or {}).get("hour", 14) >= 12 or "default_start_hour" in html


def test_plotly_panels_build() -> None:
    scene = load_product_scene()
    fig1 = build_earth2_figure(scene.earth2_forcing, active_hour=12)
    fig2 = build_gi_roi_figure(14)
    fig3 = build_blindspot_figure(scene.tracts)
    fig4 = build_floodnet_scatter(scene_to_dict(scene))
    assert fig1.data and fig2.data and fig3.data
    assert fig4 is not None
    assert len(build_asset_triage_table(scene)) > 10
    assert "provenance-badge" in provenance_badge_html(scene_to_dict(scene))


def test_all_story_presets_smoke() -> None:
    assert len(STORY_PRESETS) == 4
    for sid in STORY_PRESETS:
        out = apply_story_preset(sid)
        assert out["brief"].startswith("# NYC Neighborhood Resilience Brief")
        assert out["scene"]["earth2_forcing"]["peak_cum_mm"] > 0
        assert out["map_html"].startswith("<!DOCTYPE html>")


def test_viewport_payload_has_overlay_and_cards() -> None:
    vp = build_pydeck_viewport("P90")
    assert vp["flood_overlay"]["data_uri"].startswith("data:image/png")
    assert any("Exposed" in c["title"] or "Flooded" in c["title"] for c in vp["cards"])
