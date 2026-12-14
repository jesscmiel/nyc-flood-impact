"""OpenUSD street-level digital twin + physical intervention sandbox."""

from __future__ import annotations

from digital_twin.block_scene_builder import (
    BLOCK_PRESETS,
    build_block_scene,
    build_block_scene_from_preset,
    classify_typology,
    infer_street_axis,
    list_block_presets,
    lonlat_to_local_m,
    progressive_asset_compromise,
)
from digital_twin.openusd_twin import (
    INTERVENTION_PRESETS,
    InterventionSpec,
    compile_interventions_to_sfincs,
    export_openusd_stage,
    list_intervention_types,
)
from digital_twin.intervention_solver import (
    InterventionResult,
    run_exact_sfincs_intervention,
    run_surrogate_diversion,
    scorecard_from_result,
)

__all__ = [
    "BLOCK_PRESETS",
    "INTERVENTION_PRESETS",
    "InterventionResult",
    "InterventionSpec",
    "build_block_scene",
    "build_block_scene_from_preset",
    "classify_typology",
    "compile_interventions_to_sfincs",
    "export_openusd_stage",
    "infer_street_axis",
    "list_block_presets",
    "list_intervention_types",
    "lonlat_to_local_m",
    "progressive_asset_compromise",
    "run_exact_sfincs_intervention",
    "run_surrogate_diversion",
    "scorecard_from_result",
]
