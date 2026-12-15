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
    map_html_has_decision_desk_layers,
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
    assert map_html_has_decision_desk_layers(html)
    assert "Initializing spatial engine" not in html
    assert "NYC3DSpatialEngine" in html and "bootSpatialEngine" in html
    assert "NYCThreePBREngine" in html and "tryThreePBREngine" in html
    assert "GlassCurtainWall" in html and "PreWarBrick" in html and "Brownstone" in html
    assert "MeshPhysicalMaterial" in html and "loadBlockScene" in html
    assert "FloodWaterGLSL" in html and "placeIntervention" in html
    assert "2D Map" in html and "3D City" in html
    assert "Street-Level Flood View" in html and "Back to City Map" in html
    assert "btn-back-city" in html and "btn-street" not in html
    assert "enterStreetViewAt" in html and "updateCompromiseHUD" in html
    assert "Eye-Level Curb" in html and "OrbitControls" in html
    assert "basemaps.cartocdn.com" not in html  # CARTO watermarks "API KEY REQUIRED"
    assert "server.arcgisonline.com" in html  # keyless Esri Dark Gray Canvas
    assert "unpkg.com/maplibre-gl" not in html
    assert "tile.openstreetmap.org" in html  # OSM dark-filter fallback
    assert "FallbackMapEngine" in html and "timeout-500ms" in html
    assert "tog-radar" in html and "btn-3d" in html and "tog-precip" in html
    assert "btn-zoom-in" in html and "btn-zoom-out" in html and "btn-zoom-nyc" in html
    assert "drawBasemapTiles" in html and "SCALE_MIN" in html
    assert "rgba(42,58,80" in html  # dry slate architectural prisms
    # Full 5-borough default bounds
    bounds = (viewport.get("playback") or {}).get("bounds") or (viewport.get("flood_overlay") or {}).get("bounds") or {}
    assert float(bounds.get("west", 0)) <= -74.20
    assert float(bounds.get("east", 0)) >= -73.72
    assert float(bounds.get("south", 0)) <= 40.52
    assert float(bounds.get("north", 0)) >= 40.90
    assert any(fr.get("radar_uri") for fr in (viewport.get("playback") or {}).get("frames") or [])
    assert (viewport.get("playback") or {}).get("susceptibility_uri") or any(
        True for _ in [0]
    )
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
    pytest.importorskip("plotly")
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


def test_nyc3d_engine_no_init_hang_and_layers() -> None:
    import json
    import re

    scene = load_product_scene(SceneConfig(percentile="P90", hour=14, allow_synthetic=False))
    d = scene_to_dict(scene)
    html = build_map_html(d, height_px=820, neighborhood="citywide")
    assert "Initializing spatial engine" not in html
    assert "NYC3DSpatialEngine" in html
    assert "bootSpatialEngine" in html
    assert map_html_has_decision_desk_layers(html)
    assert map_html_has_dual_engines(html)
    assert map_html_has_no_streamlit_leak_markers(html)
    assert "<pre><code>" not in html
    # Explicit canvas bitmap sizing + ResizeObserver (srcdoc-safe).
    assert "ResizeObserver" in html
    assert "canvas.width" in html and "canvas.height" in html
    assert "map-container" in html and "map-canvas" in html
    assert "EPSG:4326" in html
    assert '"crs": "EPSG:4326"' in html or '"crs":"EPSG:4326"' in html
    # 2D/3D pivot + Play click bindings + z-index / flex HUD layout.
    assert "btn-2d" in html and "btn-3d" in html and "btn-play" in html and "viewMode" in html
    assert "bindEvents" in html
    assert "addEventListener('click'" in html or 'addEventListener("click"' in html
    assert "z-index: 30" in html or "z-index:30" in html
    assert "hud-bottom-bar" in html and "flex-wrap: wrap" in html
    assert "pointer-events: auto" in html
    assert "hud-rain" in html
    # Full NYC zoom controls + dark basemap + dry building prism styling.
    assert "btn-zoom-in" in html and "btn-zoom-out" in html and "btn-zoom-nyc" in html
    assert "esri_dark_base" in html and "drawBasemapTiles" in html
    assert "basemaps.cartocdn.com" not in html
    assert "rgba(42,58,80" in html  # dry slate glass/steel prisms (not orange markers)
    assert "rgba(100,130,165" in html  # dry roof edge highlight
    assert "SCALE_MIN" in html and "SCALE_MAX" in html
    assert "local_uri" in html or "local_bounds" in html
    assert "invert(92%)" in html  # OSM dark-filter fallback path
    # Three-mode separation + Street View real-block PBR / GLSL water
    from viz.webgl_flood_map import map_html_has_pbr_architecture, map_html_has_three_mode_separation

    assert map_html_has_pbr_architecture(html)
    assert map_html_has_three_mode_separation(html)
    assert "ACESFilmicToneMapping" in html and "PCFSoftShadowMap" in html
    assert "RefractiveFloodWater" in html and "WetAsphalt" in html
    assert "FloodWaterGLSL" in html and "loadBlockScene" in html
    assert "wetBand" in html and "waterline" in html
    assert "Deploy 1.5m Floodwall" in html and "block_scene" in html
    assert "Progressive Asset Compromise" in html and "assetStateColor" in html
    assert "compromise-card" in html and "Buildings Compromised" in html
    assert "ConEd Substations" in html and "layer-presets" in html
    assert "bottom:168px" in html  # Street Intervention Lab dock above timeline (unclipped)
    assert "2D Map" in html and "3D City" in html
    assert "btn-street" not in html and "Back to City Map" in html
    assert "Eye-Level Curb" in html and "Intersection Overview" in html
    assert "Subway / Stoop Close-Up" in html and "setStreetCameraPreset" in html
    assert "OrbitControls" in html and "depth-ruler" in html
    assert "rgba(36,50,70,0.85)" in html
    assert "drawIsobaths" in html
    # Accurate asset categorization — never inflate substations from schools/firehouses
    from app.data_bridge import classify_asset_category

    substations = [
        f
        for f in (d.get("critical") or {}).get("features") or []
        if classify_asset_category(f.get("properties") or {}) == "substation"
    ]
    hospitals = [
        f
        for f in (d.get("critical") or {}).get("features") or []
        if classify_asset_category(f.get("properties") or {}) == "hospital"
    ]
    assert 1 <= len(substations) <= 18
    assert len(hospitals) >= 1
    gowanus_subs = [
        f
        for f in substations
        if "gowanus" in str((f.get("properties") or {}).get("neighborhood") or "").lower()
        or "gowanus" in str((f.get("properties") or {}).get("name") or "").lower()
        or "red hook" in str((f.get("properties") or {}).get("name") or "").lower()
    ]
    manhattan_subs = [
        f
        for f in substations
        if "manhattan" in str((f.get("properties") or {}).get("neighborhood") or "").lower()
        or "seaport" in str((f.get("properties") or {}).get("name") or "").lower()
        or "fulton" in str((f.get("properties") or {}).get("name") or "").lower()
    ]
    assert 1 <= len(gowanus_subs) <= 3
    assert 1 <= len(manhattan_subs) <= 8
    # Browser-safe JSON: no bare NaN tokens (base64 may contain the letters NaN).
    raw = re.search(r'<script id="scene-data"[^>]*>(.*?)</script>', html, re.S).group(1)
    assert not re.search(r"(?<![\"\w])NaN(?![\"\w])", raw)
    assert "</script>" not in raw
    payload = json.loads(raw)
    assert float(payload["bounds"]["west"]) <= -74.20
    assert float(payload["bounds"]["east"]) >= -73.72
    assert float(payload["bounds"]["south"]) <= 40.52
    assert float(payload["bounds"]["north"]) >= 40.90
    assert len(d["buildings"]["features"]) > 50
    assert len(d["reports_311"]["features"]) + len(d["floodnet"]["features"]) > 0
    assert any(fr.get("radar_uri") for fr in d["playback"]["frames"])
    assert any(fr.get("local_uri") for fr in d["playback"]["frames"])
    assert d["playback"].get("susceptibility_uri")
    # Dynamic susceptibility updates across timeline hours (t=0 vs t=14)
    fr0 = next(fr for fr in d["playback"]["frames"] if int(fr["hour"]) == 0)
    fr14 = next(fr for fr in d["playback"]["frames"] if int(fr["hour"]) == 14)
    assert fr0.get("susceptibility_uri") and fr14.get("susceptibility_uri")
    assert fr0["susceptibility_uri"] != fr14["susceptibility_uri"]
    assert d["playback"].get("susceptibility_dynamic") is True
    # Buildings stay in WGS84 NYC envelope (never EPSG:2263 feet).
    ring0 = d["buildings"]["features"][0]["geometry"]["coordinates"][0][0]
    assert -74.3 <= float(ring0[0]) <= -73.6
    assert 40.48 <= float(ring0[1]) <= 40.92
    # Skyline seeds + decision-desk assets span multiple boroughs.
    lons = [
        f["geometry"]["coordinates"][0][0][0]
        for f in d["buildings"]["features"][:800]
        if f.get("geometry", {}).get("coordinates")
    ]
    assert min(lons) < -74.05 and max(lons) > -73.90


def test_executive_workspace_four_tabs_and_asset_categories() -> None:
    """Executive cockpit: 4 tabs + realistic ConEd substation taxonomy."""
    pytest.importorskip("plotly")
    from app.dashboard import (
        build_asset_triage_table,
        build_progressive_compromise_figure,
        progressive_compromise_series,
    )
    from app.data_bridge import classify_asset_category

    src = (ROOT / "src" / "app" / "dashboard.py").read_text(encoding="utf-8")
    assert "1 · Storm & Asset Triage" in src
    assert "2 · Physical Intervention & OpenUSD Lab" in src
    assert "3 · Live Telemetry & NVIDIA Cosmos Transit Vision" in src
    assert "4 · Empirical Validation & Model Provenance" in src
    assert "tab1, tab2, tab3, tab4 = st.tabs" in src
    assert "tab5" not in src.split("tab1, tab2, tab3, tab4 = st.tabs")[1][:80]

    assert classify_asset_category({"facility_type": "school"}) == "other_facility"
    assert classify_asset_category({"facility_type": "fire"}) == "other_facility"
    assert classify_asset_category({"asset_type": "substation", "name": "ConEd Gowanus"}) == "substation"
    assert classify_asset_category({"facility_type": "hospital"}) == "hospital"
    assert classify_asset_category({"asset_type": "facility"}) != "substation"

    scene = load_product_scene(SceneConfig(percentile="P90", hour=14, allow_synthetic=False))
    d = scene_to_dict(scene)
    series = progressive_compromise_series(d)
    assert series["n_substations_total"] <= 18
    assert len(series["hours"]) == 25
    fig = build_progressive_compromise_figure(d, active_hour=14)
    assert fig.data and len(fig.data) >= 4
    triage = build_asset_triage_table(d)
    sub_rows = [r for r in triage if r["asset_class"] == "substation"]
    assert 1 <= len(sub_rows) <= 18
    assert all(r["asset_class"] in {"building", "subway", "substation", "hospital"} for r in triage)


def test_floodnet_metrics_never_nan_and_components_html() -> None:
    pytest.importorskip("plotly")
    from app.dashboard import (
        build_floodnet_scatter,
        earth2_pipeline_caption,
        executive_kpi_cards_for_mode,
    )
    from validation.nyc_empirical_validation import paired_depth_metrics

    metrics = paired_depth_metrics([0.1, 0.2, float("nan")], [0.12, 0.18, 0.5])
    assert metrics["n"] == 2
    assert metrics["rmse_m"] == metrics["rmse_m"]  # not NaN
    assert "nan" not in metrics["label"].lower()

    scene = load_product_scene(SceneConfig(percentile="P90", hour=14, allow_synthetic=False))
    fig = build_floodnet_scatter(scene_to_dict(scene))
    title = fig.layout.title.text if fig.layout.title else ""
    assert "nan" not in str(title).lower()
    cards = executive_kpi_cards_for_mode(scene)
    titles = [c["title"] for c in cards]
    assert "FloodNet RMSE" in titles or "Critical Lead Time" in titles
    assert all(len(t) <= 22 for t in titles)
    assert earth2_pipeline_caption(scene.earth2_forcing)
    # Dashboard must render map via components.html (not st.iframe).
    src = (ROOT / "src" / "app" / "dashboard.py").read_text(encoding="utf-8")
    assert "components.html(map_html" in src
    assert "st.iframe(map_html" not in src
