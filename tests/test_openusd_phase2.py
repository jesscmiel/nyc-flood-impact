"""Phase 2: GPU surrogate + exact SFINCS intervention staging."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from digital_twin.intervention_solver import (
    delta_overlay_data_uri,
    run_exact_sfincs_intervention,
    run_surrogate_diversion,
    scorecard_from_result,
)
from digital_twin.openusd_twin import preset_interventions

ROOT = Path(__file__).resolve().parents[1]


def test_surrogate_latency_and_diversion_signs() -> None:
    ivs = preset_interventions("gowanus_floodwall")
    result = run_surrogate_diversion(ivs, root=ROOT, shape=(64, 96), rain_peak=55.0, surge_peak=1.4)
    assert result.mode == "surrogate"
    assert result.latency_ms < 5000  # generous on CPU CI; RTX target << 50ms
    assert result.hmax_after.shape == result.hmax_before.shape
    assert np.isfinite(result.delta_h).all()
    # Floodwall: protection somewhere + adverse diversion somewhere
    assert float(result.delta_h.min()) < -0.02
    assert float(result.delta_h.max()) > 0.02
    card = scorecard_from_result(result)
    assert "avoided_loss_m" in card and "benefit_cost_ratio" in card
    uri = delta_overlay_data_uri(result.delta_h)
    assert uri.startswith("data:image/png;base64,")


def test_exact_sfincs_stages_artifacts(tmp_path: Path) -> None:
    # Use repo outputs path via root override by monkeypatching through run dir
    ivs = preset_interventions("manhattan_coamings")
    result = run_exact_sfincs_intervention(ivs, root=ROOT, strict_gpu=False, shape=(64, 96))
    assert result.mode == "exact_sfincs"
    art = result.artifacts
    assert Path(art["hmax_intervention_cog"]).exists()
    assert Path(art["dem_modified"]).exists()
    assert Path(art["cn_modified"]).exists()
    meta = Path(art["hmax_intervention_cog"]).parent / "intervention_meta.json"
    assert meta.exists()
    usd = Path(art["hmax_intervention_cog"]).parent / "nyc_flood_twin_intervention.usda"
    assert usd.exists() and "MitigationDesign" in usd.read_text(encoding="utf-8")
    assert result.scorecard["protected_buildings"] >= 0
