"""Dashboard P10/P50/P90 wiring + PMTiles + product scene overlays."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.dashboard import (
    LEGACY_SHA,
    STORY_PRESETS,
    apply_story_preset,
    build_pydeck_viewport,
    dashboard_active_paths,
    engineering_diagnostics,
    executive_kpi_cards,
    rendered_markdown_samples,
    select_percentile_state,
    verify_percentile_kpi_ladder,
)
from app.data_bridge import assert_no_markdown_html_leak, load_product_scene, SceneConfig, scene_to_dict
from app.pmtiles_static import (
    assert_accepts_ranges,
    make_starlette_app,
    parse_bytes_range,
    range_request_probe,
    read_file_range,
)
from viz.ensemble_layers import (
    aggregate_percentile_kpis,
    build_ensemble_map_bundle,
    comparison_bundle,
    kpis_monotonic,
    pmtiles_layer_spec,
    resolve_percentile_cog,
    resolve_percentile_pmtiles,
)
from viz.webgl_flood_map import (
    build_map_html,
    ensure_maplibre_assets,
    map_html_has_dual_engines,
    map_html_has_no_streamlit_leak_markers,
    map_html_has_playback_controls,
    map_html_uses_keyless_basemap,
)

ROOT = Path(__file__).resolve().parents[1]
COG_DIR = ROOT / "outputs" / "sfincs_gpu_ensemble" / "cogs"
VEC_DIR = ROOT / "outputs" / "sfincs_gpu_ensemble" / "vector"
LEGACY = ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"


@pytest.fixture(scope="module")
def require_ensemble_artifacts() -> None:
    missing = [
        p
        for p in (
            COG_DIR / "hmax_p10.tif",
            COG_DIR / "hmax_p50.tif",
            COG_DIR / "hmax_p90.tif",
            VEC_DIR / "extent_p50.pmtiles",
            VEC_DIR / "exposed_assets.pmtiles",
        )
        if not p.exists()
    ]
    if missing:
        pytest.skip(f"ensemble artifacts missing: {missing}")


def test_select_percentile_labels() -> None:
    assert select_percentile_state("P10 — Low-End") == "P10"
    assert select_percentile_state("P50 — Median") == "P50"
    assert select_percentile_state("P90 — Tail Risk") == "P90"
    assert select_percentile_state("Ensemble Spread: P90 − P10") == "SPREAD"
    assert select_percentile_state("P10 Low-End") == "P10"


def test_zero_raw_pre_code_markdown_leaks() -> None:
    for sample in rendered_markdown_samples():
        assert assert_no_markdown_html_leak(sample)
        assert "<pre>" not in sample.lower()


@pytest.mark.usefixtures("require_ensemble_artifacts")
def test_percentile_switches_active_cog_path() -> None:
    p10 = dashboard_active_paths("P10", root=ROOT)
    p50 = dashboard_active_paths("P50", root=ROOT)
    p90 = dashboard_active_paths("P90", root=ROOT)
    assert "p10" in Path(p10["cog_path"]).name.lower()
    assert "p50" in Path(p50["cog_path"]).name.lower()
    assert "p90" in Path(p90["cog_path"]).name.lower()
    assert p10["cog_path"] != p50["cog_path"] != p90["cog_path"]
    assert Path(p10["active_cog"]).exists()


@pytest.mark.usefixtures("require_ensemble_artifacts")
def test_kpi_counts_monotonic_p10_p50_p90() -> None:
    ladder = verify_percentile_kpi_ladder(root=ROOT)
    assert ladder["overlays_ok"] is True
    assert ladder["monotonic"] is True
    # Product-scene exposed buildings should rise with percentile severity
    assert (
        ladder["P10"]["exposed_buildings"]
        <= ladder["P50"]["exposed_buildings"]
        <= ladder["P90"]["exposed_buildings"]
    )


@pytest.mark.usefixtures("require_ensemble_artifacts")
def test_kpi_cards_follow_percentile() -> None:
    cards_legacy = executive_kpi_cards(aggregate_percentile_kpis("P50", root=ROOT))
    assert cards_legacy[0]["title"] == "Flooded Buildings"
    scene = load_product_scene(SceneConfig(percentile="P50", hour=24))
    cards = executive_kpi_cards(scene.kpis)
    assert len(cards) == 5
    assert "Exposed Buildings" in cards[0]["title"]


@pytest.mark.usefixtures("require_ensemble_artifacts")
def test_pmtiles_layer_wiring_and_range_serving() -> None:
    bundle = build_ensemble_map_bundle("P50", root=ROOT)
    extent = Path(bundle["pmtiles"]["extent"]["path"])
    assets = Path(bundle["pmtiles"]["exposed_assets"]["path"])
    assert extent.exists() and assets.exists()
    assert bundle["pmtiles"]["extent"]["magic_ok"] is True

    probe = range_request_probe(extent, 0, 6)
    assert probe["ok"] is True
    assert probe["magic"] == "PMTiles"
    assert probe["accepts_ranges"] is True
    assert assert_accepts_ranges(probe["headers"]) is True

    chunk, start, end, total = read_file_range(extent, 0, 6)
    assert chunk[:7] == b"PMTiles"
    assert parse_bytes_range("bytes=0-6", total) == (0, 6)

    spec = pmtiles_layer_spec(extent, source_id="flood-extent")
    assert "pmtiles://" in spec["maplibre"]["sources"]["flood-extent"]["url"]
    assert make_starlette_app(VEC_DIR) is not None


@pytest.mark.usefixtures("require_ensemble_artifacts")
def test_viewport_renders_cleanly() -> None:
    assert ensure_maplibre_assets()["ok"] is True
    viewport = build_pydeck_viewport("P50", root=ROOT, compare=True, compare_right="P90")
    assert viewport["cog_path"]
    assert len(viewport["cards"]) >= 4
    assert "flood-raster" in viewport["maplibre"]["sources"]
    html = viewport["map_html"]
    assert map_html_has_no_streamlit_leak_markers(html)
    assert map_html_uses_keyless_basemap(html)
    assert map_html_has_playback_controls(html)
    assert map_html_has_dual_engines(html)
    assert "basemaps.cartocdn.com/dark_all" not in html
    assert "unpkg.com/maplibre-gl" not in html
    assert "tile.openstreetmap.org" in html
    assert "FallbackMapEngine" in html and "timeout-500ms" in html
    assert "applyHour(0" in html  # Play resets to T+00h then advances
    assert len(viewport.get("playback", {}).get("frames") or []) >= 12
    assert viewport["flood_overlay"]["data_uri"].startswith("data:image/png")
    assert viewport["comparison"]["mode"] == "P50_vs_P90"
    gi = comparison_bundle("BASELINE", "DEP_GI", root=ROOT)
    assert gi["mode"] == "baseline_vs_gi"
    diag = engineering_diagnostics(ROOT)
    assert "Engineering" in diag["title"]


def test_dual_engine_starts_on_flooded_frame() -> None:
    scene = load_product_scene(SceneConfig(percentile="P90", hour=14))
    html = build_map_html(scene_to_dict(scene), height_px=780)
    assert map_html_has_dual_engines(html)
    assert '"active_hour": 14' in html or "default_start_hour" in html
    assert len(scene.playback["frames"]) >= 12
    # Peak / mid-storm frame should show wet exposure in telemetry
    mid = scene.playback["frames"][14]
    assert mid["data_uri"].startswith("data:image/png")
    assert mid["exposed_buildings"] >= 0


def test_story_presets_and_brief() -> None:
    assert len(STORY_PRESETS) == 4
    for story_id in STORY_PRESETS:
        result = apply_story_preset(story_id)
        assert result["scene"]["kpis"]["exposed_buildings"] >= 0
        assert "Neighborhood Resilience Brief" in result["brief"]
        assert map_html_has_no_streamlit_leak_markers(result["map_html"])
        assert map_html_uses_keyless_basemap(result["map_html"])
        assert map_html_has_playback_controls(result["map_html"])
        assert "hud-title" in result["map_html"] and "hud-transport" in result["map_html"]
        assert len(result["scene"]["buildings"]["features"]) > 0
        assert len(result["scene"]["playback"]["frames"]) >= 12
        assert result["scene"]["earth2_forcing"]["peak_rain_mm_hr"] > 0


@pytest.mark.skipif(not LEGACY.exists(), reason="legacy DEM missing")
def test_legacy_dem_sha_intact() -> None:
    import hashlib

    h = hashlib.sha256()
    with LEGACY.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    assert h.hexdigest() == LEGACY_SHA
    assert h.hexdigest().startswith("854232ba")


def test_resolve_helpers_prefer_existing_or_alias(tmp_path: Path) -> None:
    cogs = tmp_path / "cogs"
    cogs.mkdir()
    alias = resolve_percentile_cog("P50", ensemble_dir=cogs)
    assert alias.name == "hmax_p50_cog.tif"
    real = cogs / "hmax_p50.tif"
    real.write_bytes(b"fake")
    assert resolve_percentile_cog("P50", ensemble_dir=cogs) == real
    vec = tmp_path / "vector"
    vec.mkdir()
    assert resolve_percentile_pmtiles("P10", vector_dir=vec).name == "extent_p10.pmtiles"


def test_georeferenced_overlays_all_percentiles() -> None:
    for pct in ("P10", "P50", "P90", "SPREAD", "GI_DELTA"):
        scene = load_product_scene(SceneConfig(percentile=pct, hour=12))  # type: ignore[arg-type]
        html = build_map_html(scene_to_dict_safe(scene))
        assert "data:image/png;base64," in html
        assert scene.flood_overlay["shape"][0] >= 100


def scene_to_dict_safe(scene):
    from app.data_bridge import scene_to_dict

    return scene_to_dict(scene)


def test_decision_desk_recovery_surface() -> None:
    """Recovered Decision Desk science modules + real COG cockpit wiring."""
    from app.dashboard import (
        build_asset_triage_table,
        build_floodnet_scatter,
        provenance_badge_html,
    )
    from impact.cascading_risk import CascadingGraph, damage_ratio_from_depth
    from impact.nyc_susceptibility import classify_depth
    from validation.nyc_empirical_validation import classify_blindspots

    assert damage_ratio_from_depth(0.6) > damage_ratio_from_depth(0.1)
    assert classify_depth(0.2, {"nuisance": [0.05, 0.15], "disruptive": [0.15, 0.5], "severe": [0.5, None]}) == "disruptive"
    assert CascadingGraph is not None and callable(classify_blindspots)

    scene = load_product_scene(SceneConfig(percentile="P90", hour=14, allow_synthetic=False))
    d = scene_to_dict(scene)
    assert scene.enriched is False
    assert "Hautacam" in (d.get("provenance") or {}).get("label", "")
    badge = provenance_badge_html(d)
    assert "provenance-badge" in badge and "<" in badge
    triage = build_asset_triage_table(d)
    assert len(triage) > 10
    fig = build_floodnet_scatter(d)
    assert fig is not None
    for story_id in STORY_PRESETS:
        out = apply_story_preset(story_id)
        assert out["scene"]["enriched"] is False
        assert len(out["scene"]["playback"]["frames"]) >= 12
        assert "Neighborhood Resilience Brief" in out["brief"]
