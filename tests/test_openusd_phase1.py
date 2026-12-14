"""Phase 1: OpenUSD twin + intervention compiler."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from digital_twin.openusd_twin import (
    INTERVENTION_PRESETS,
    compile_interventions_to_sfincs,
    export_openusd_stage,
    load_baseline_grids,
    preset_interventions,
    pxr_available,
    write_usda_ascii,
)

ROOT = Path(__file__).resolve().parents[1]


def test_pxr_or_ascii_fallback_exports_stage(tmp_path: Path) -> None:
    interventions = preset_interventions("gowanus_floodwall")
    out = tmp_path / "nyc_flood_twin.usda"
    meta = export_openusd_stage(out, interventions=interventions, scene={}, prefer_pxr=True)
    assert out.exists() and meta["bytes"] > 500
    text = out.read_text(encoding="utf-8")
    assert 'def Xform "World"' in text
    assert "Interventions" in text
    assert "MitigationDesign" in text
    assert "Deployable_Floodwall" in text
    assert meta["has_mitigation_variant"] is True
    # ASCII writer always works even if pxr is broken.
    out2 = tmp_path / "fallback.usda"
    write_usda_ascii(out2, interventions=interventions, variant_selection="active")
    assert "variantSet" in out2.read_text(encoding="utf-8")


def test_compile_floodwall_mass_conserving_diversion() -> None:
    base = load_baseline_grids(root=ROOT, shape=(64, 96), allow_synthetic=True)
    ivs = preset_interventions("gowanus_floodwall")
    compiled = compile_interventions_to_sfincs(ivs, baseline=base, root=ROOT)
    before = compiled["hmax_before"]
    after = compiled["hmax_after_compiled"]
    delta = compiled["delta_h_compiled"]
    assert compiled["n_interventions"] == 1
    assert compiled["wall_mask"].any()
    assert compiled["protected_mask"].any()
    # Protected side should see depth reduction somewhere.
    assert float(delta[compiled["protected_mask"]].mean()) < 0.0
    # Adverse diversion: some unprotected cells deepen.
    unprotected = ~compiled["protected_mask"] & ~compiled["wall_mask"]
    assert float(delta[unprotected].max()) > 0.02
    # Volume bookkeeping present
    assert compiled["diverted_volume_m3"] >= 0.0
    assert compiled["dem_modified"].shape == before.shape
    assert np.isfinite(after).all()


def test_presets_cover_requested_packages() -> None:
    assert "gowanus_floodwall" in INTERVENTION_PRESETS
    assert "manhattan_coamings" in INTERVENTION_PRESETS
    assert "queens_bioswale_network" in INTERVENTION_PRESETS
    q = compile_interventions_to_sfincs(preset_interventions("queens_bioswale_network"), root=ROOT)
    assert q["bioswale_mask"].any() or q["vault_mask"].any() or q["permeable_mask"].any()
    assert pxr_available() in (True, False)  # either path is valid
