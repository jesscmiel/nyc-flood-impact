"""Smoke tests for the executive dashboard product surface."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.dashboard import (
    STORY_PRESETS,
    apply_story_preset,
    build_asset_triage_table,
    build_blindspot_figure,
    build_earth2_figure,
    build_floodnet_scatter,
    build_gi_roi_figure,
    build_progressive_compromise_figure,
    build_pydeck_viewport,
    progressive_compromise_series,
    provenance_badge_html,
    rendered_markdown_samples,
)
from app.data_bridge import (
    LEGACY_SHA,
    assert_no_markdown_html_leak,
    classify_asset_category,
    dem_sha_ok,
    load_product_scene,
    scene_to_dict,
)
from viz.webgl_flood_map import (
    build_map_html,
    ensure_maplibre_assets,
    map_html_has_decision_desk_layers,
    map_html_has_dual_engines,
    map_html_has_no_streamlit_leak_markers,
    map_html_has_playback_controls,
    map_html_has_pbr_architecture,
    map_html_has_three_mode_separation,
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
    assert map_html_has_decision_desk_layers(html)
    assert map_html_has_three_mode_separation(html)
    assert map_html_has_pbr_architecture(html)
    assert "Initializing spatial engine" not in html
    assert "NYC3DSpatialEngine" in html
    assert "bootSpatialEngine" in html
    assert "btn-3d" in html and "tog-radar" in html
    assert "unpkg.com/maplibre-gl" not in html
    assert "hud-transport" in html
    assert "FallbackMapEngine" in html
    assert "Progressive Asset Compromise" in html
    assert "compromise-card" in html and "layer-presets" in html
    assert "bottom:168px" in html
    assert "street-lab" in html
    assert len(scene["buildings"]["features"]) > 0
    assert any(fr.get("radar_uri") for fr in (scene.get("playback") or {}).get("frames") or [])
    assert len((scene.get("playback") or {}).get("frames") or []) >= 12
    # First paint defaults to a visible flooded hour (not dry T+00)
    assert (scene.get("config") or {}).get("hour", 14) >= 12 or "default_start_hour" in html
    substations = [
        f
        for f in (scene.get("critical") or {}).get("features") or []
        if classify_asset_category(f.get("properties") or {}) == "substation"
    ]
    assert 1 <= len(substations) <= 18


def test_plotly_panels_build() -> None:
    pytest.importorskip("plotly")
    scene = load_product_scene()
    d = scene_to_dict(scene)
    fig1 = build_earth2_figure(scene.earth2_forcing, active_hour=12)
    fig2 = build_gi_roi_figure(14)
    fig3 = build_blindspot_figure(scene.tracts)
    fig4 = build_floodnet_scatter(d)
    fig5 = build_progressive_compromise_figure(d, active_hour=14)
    assert fig1.data and fig2.data and fig3.data
    assert fig4 is not None and fig5.data
    title = str(fig4.layout.title.text if fig4.layout.title else "")
    assert "nan" not in title.lower()
    assert "RMSE" in title or "N/A" in title
    # Legend sits below the Earth-2 chart (no title/legend collision).
    assert fig1.layout.legend.y is not None and float(fig1.layout.legend.y) < 0
    triage = build_asset_triage_table(scene)
    assert len(triage) > 10
    assert sum(1 for r in triage if r["asset_class"] == "substation") <= 18
    series = progressive_compromise_series(d)
    assert series["n_substations_total"] <= 18
    assert "provenance-badge" in provenance_badge_html(d)
    assert dem_sha_ok()
    assert LEGACY_SHA.startswith("854232ba") and LEGACY_SHA.endswith("f48c")


def test_executive_four_tabs_present_in_dashboard_source() -> None:
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "app" / "dashboard.py").read_text(encoding="utf-8")
    for label in (
        "1 · Storm & Asset Triage",
        "2 · Physical Intervention & OpenUSD Lab",
        "3 · Live Telemetry & NVIDIA Cosmos Transit Vision",
        "4 · Empirical Validation & Model Provenance",
    ):
        assert label in src
    assert "tab1, tab2, tab3, tab4 = st.tabs" in src


def test_map_json_is_browser_safe_and_handlers_present() -> None:
    import json
    import re
    import subprocess

    scene = scene_to_dict(load_product_scene())
    html = build_map_html(scene, height_px=820)
    raw = re.search(r'<script id="scene-data"[^>]*>(.*?)</script>', html, re.S).group(1)
    assert not re.search(r"(?<![\"\w])NaN(?![\"\w])", raw)
    payload = json.loads(raw)
    assert payload.get("frames")
    # Browser JSON.parse must succeed (this was the dead-JS root cause).
    node = subprocess.run(
        ["node", "-e", "JSON.parse(require('fs').readFileSync(0,'utf8'));"],
        input=raw,
        capture_output=True,
        text=True,
        check=False,
    )
    assert node.returncode == 0, node.stderr
    assert "btn-2d" in html and "btn-play" in html and "bindEvents" in html
    assert "hud-rain" in html


def test_all_story_presets_smoke() -> None:
    assert len(STORY_PRESETS) == 4
    for sid in STORY_PRESETS:
        out = apply_story_preset(sid)
        assert out["brief"].startswith("# NYC Neighborhood Resilience Brief")
        assert out["scene"]["earth2_forcing"]["peak_cum_mm"] > 0
        assert out["map_html"].startswith("<!DOCTYPE html>")


def test_viewport_payload_has_overlay_and_cards() -> None:
    cog = (
        Path(__file__).resolve().parents[1]
        / "outputs"
        / "sfincs_gpu_ensemble"
        / "cogs"
        / "hmax_p90_cog.tif"
    )
    alt = cog.with_name("hmax_p90.tif")
    if not cog.exists() and not alt.exists():
        pytest.skip("optional SFINCS ensemble COGs missing (outputs/sfincs_gpu_ensemble/cogs)")
    vp = build_pydeck_viewport("P90")
    assert vp["flood_overlay"]["data_uri"].startswith("data:image/png")
    assert any("Exposed" in c["title"] or "Flooded" in c["title"] for c in vp["cards"])
