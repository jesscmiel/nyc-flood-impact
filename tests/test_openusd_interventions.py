"""Phase 4 comprehensive OpenUSD intervention sandbox tests."""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np

from app.dashboard import STORY_PRESETS, build_floodnet_scatter, executive_kpi_cards_for_mode
from app.data_bridge import LEGACY_SHA, SceneConfig, dem_sha_ok, load_product_scene, scene_to_dict
from digital_twin.intervention_solver import (
    delta_overlay_data_uri,
    resolve_lab_interventions,
    run_exact_sfincs_intervention,
    run_surrogate_diversion,
)
from digital_twin.openusd_twin import (
    compile_interventions_to_sfincs,
    export_openusd_stage,
    preset_interventions,
)
from viz.webgl_flood_map import (
    build_map_html,
    map_html_has_decision_desk_layers,
    map_html_has_dual_engines,
    map_html_has_pbr_architecture,
    map_html_has_three_mode_separation,
)

ROOT = Path(__file__).resolve().parents[1]


def test_openusd_stage_variant_sets(tmp_path: Path) -> None:
    ivs = preset_interventions("gowanus_floodwall")
    scene = scene_to_dict(load_product_scene(SceneConfig(hour=14, allow_synthetic=False)))
    meta = export_openusd_stage(tmp_path / "twin.usda", interventions=ivs, scene=scene, variant_selection="active")
    text = (tmp_path / "twin.usda").read_text(encoding="utf-8")
    assert meta["has_world"] and meta["has_interventions"] and meta["has_mitigation_variant"]
    assert "MitigationDesign" in text
    assert "Deployable_Floodwall" in text
    assert "/World/BuiltEnvironment" in text or "BuiltEnvironment" in text
    assert meta["dem_sha"] == LEGACY_SHA
    # OmniPBR / UsdPreviewSurface architectural material bindings for RTX path tracing
    assert meta.get("has_usd_preview_surface")
    assert meta.get("has_omnipbr_materials")
    assert "UsdPreviewSurface" in text
    assert "GlassCurtainWall_Mat" in text
    assert "PreWarBrick_Mat" in text
    assert "Brownstone_Mat" in text
    assert "WetAsphalt_Mat" in text
    assert "RefractiveFloodWater_Mat" in text
    assert "inputs:ior = 1.333" in text or "ior = 1.333" in text
    assert "material:binding" in text


def test_mass_conserving_floodwall_diversion() -> None:
    ivs = preset_interventions("gowanus_floodwall")
    compiled = compile_interventions_to_sfincs(ivs, root=ROOT, shape=(64, 96))
    delta = compiled["delta_h_compiled"]
    assert float(delta[compiled["protected_mask"]].mean()) < 0.0
    unprotected = ~compiled["protected_mask"] & ~compiled["wall_mask"]
    assert float(delta[unprotected].max()) > 0.02
    result = run_surrogate_diversion(ivs, root=ROOT, shape=(64, 96))
    assert result.latency_ms < 5000
    assert float(result.delta_h.min()) < -0.02
    assert float(result.delta_h.max()) > 0.02


def test_exact_sfincs_and_dashboard_wiring() -> None:
    import pytest

    pytest.importorskip("plotly")
    ivs = resolve_lab_interventions("manhattan_coamings")
    result = run_exact_sfincs_intervention(ivs, root=ROOT, strict_gpu=False, shape=(48, 64))
    cog = Path(result.artifacts.get("hmax_intervention_cog") or "")
    if not cog.exists():
        pytest.skip("optional SFINCS intervention COG not produced in this environment")
    uri = delta_overlay_data_uri(result.delta_h)
    scene = scene_to_dict(load_product_scene(SceneConfig(hour=14, allow_synthetic=False)))
    scene["diversion_uri"] = uri
    scene["diversion_scorecard"] = result.scorecard
    html = build_map_html(scene, height_px=820, show={"diversion": True})
    assert "tog-diversion" in html and "drawDiversion" in html
    assert "diversion_uri" in html
    assert map_html_has_decision_desk_layers(html)
    assert map_html_has_dual_engines(html)
    assert map_html_has_pbr_architecture(html)
    assert map_html_has_three_mode_separation(html)
    # Core cockpit regressions
    assert "Initializing spatial engine" not in html
    assert "bindEvents" in html and "btn-2d" in html and "btn-play" in html
    assert "NYCThreePBREngine" in html and "GlassCurtainWall" in html
    assert "Street-Level Flood View" in html and "loadBlockScene" in html
    assert "Back to City Map" in html and "Eye-Level Curb" in html
    assert "FloodWaterGLSL" in html and "enterStreetViewAt" in html
    raw = re.search(r'<script id="scene-data"[^>]*>(.*?)</script>', html, re.S).group(1)
    assert not re.search(r"(?<![\"\w])NaN(?![\"\w])", raw)
    fig = build_floodnet_scatter(scene)
    title = str(fig.layout.title.text if fig.layout.title else "")
    assert "nan" not in title.lower()
    cards = executive_kpi_cards_for_mode(load_product_scene(SceneConfig(hour=14)))
    assert all(len(c["title"]) <= 22 for c in cards)
    assert dem_sha_ok()
    assert LEGACY_SHA.startswith("854232ba") and LEGACY_SHA.endswith("f48c")
    assert "data/source" in (ROOT / ".gitignore").read_text()
    assert len(STORY_PRESETS) == 4
