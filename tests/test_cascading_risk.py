"""Phase 2: Cascading infrastructure graph + EAD + GI counterfactual tests."""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import yaml
from shapely.geometry import Point, box

from impact.cascading_risk import (
    CascadingGraph,
    annual_exceedance_prob,
    build_cascading_graph,
    compute_ead_for_scenarios,
    compute_scenario_damage,
    damage_ratio_from_depth,
    gi_counterfactual_benefit,
    list_ead_scenarios,
    prepare_scenario_exposure,
    run_cascading_analysis,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / "nyc_scenarios.yaml"
FIXTURES = ROOT / "tests" / "fixtures"
VEC = FIXTURES / "vectors"
HMAX = ROOT / "outputs" / "cpu_baseline" / "hmax_cog.tif"


@pytest.fixture(scope="module")
def cfg() -> dict:
    return yaml.safe_load(CONFIG.read_text())


@pytest.fixture(scope="module")
def hmax_cog(tmp_path_factory) -> Path:
    """Ensure an hmax COG exists (export if needed)."""
    if HMAX.exists():
        return HMAX
    out = tmp_path_factory.mktemp("export") / "hmax"
    from export.cloud_native_export import export_cloud_native

    export_cloud_native(
        FIXTURES / "cpu_baseline" / "sfincs_map.nc",
        FIXTURES / "subgrid_dem.tif",
        out,
        scenario="cascading_test",
    )
    return out / "hmax_cog.tif"


def test_damage_ratio_bounds():
    assert damage_ratio_from_depth(0.0) == 0.0
    assert damage_ratio_from_depth(-1.0) == 0.0
    assert 0.0 < damage_ratio_from_depth(0.15) < 0.2
    assert 0.2 <= damage_ratio_from_depth(0.5) <= 0.4
    assert damage_ratio_from_depth(10.0) <= 1.0


def test_annual_exceedance_prob_from_config(cfg):
    scenarios = {s["id"]: s for s in cfg["scenarios"]}
    assert scenarios["S01_nuisance_pluvial"]["annual_exceedance_prob"] == pytest.approx(0.50)
    assert scenarios["S04_ida_rp100_slr2050"]["annual_exceedance_prob"] == pytest.approx(0.01)
    assert annual_exceedance_prob(scenarios["S06_cloudburst_with_dep_gi"]) == pytest.approx(0.05)
    ead_list = list_ead_scenarios(cfg)
    s_ids = [e["id"] for e in ead_list]
    assert any(i.startswith("S01") for i in s_ids)
    assert any(i.startswith("S07") for i in s_ids)
    for e in ead_list:
        assert 0.0 < e["annual_exceedance_prob"] <= 1.0


def test_cascading_outage_propagates_to_dry_tract(cfg, hmax_cog):
    """Flood an upstream substation → downstream tract flagged even if street-dry."""
    tracts = gpd.read_file(VEC / "census_tracts.geojson")
    # Place a substation in tract 0; place a subway line serving a different tract
    t0 = tracts.iloc[0]
    t1 = tracts.iloc[1]
    facilities = gpd.GeoDataFrame(
        [
            {
                "facility_id": "SUB1",
                "type": "electrical_substation",
                "hmax_m": 0.75,  # above 0.50 m failure threshold
                "geometry": t0.geometry.centroid,
            }
        ],
        crs=tracts.crs,
    )
    transit = gpd.GeoDataFrame(
        [
            {
                "entrance_id": "E1",
                "line": "A",
                "geometry": t0.geometry.centroid,
            },
            {
                "entrance_id": "E2",
                "line": "A",
                "geometry": t1.geometry.centroid,
            },
        ],
        crs=tracts.crs,
    )
    # Force street-level hmax == 0 on tracts
    tracts = tracts.copy()
    tracts["hmax_m"] = 0.0

    result = run_cascading_analysis(
        facilities,
        tracts,
        transit,
        failure_threshold_m=0.50,
    )
    outages = result["outages"]
    assert "asset:SUB1" in outages["failed_assets"]
    assert outages["n_outaged_tracts"] >= 1
    assert "line:A" in outages["outaged_lines"]

    flagged = result["tracts"]
    assert flagged["cascading_outage"].any()
    # At least one outaged tract has street-level hmax == 0
    dry_outages = flagged[flagged["cascading_outage"] & (flagged["hmax_m"] <= 0)]
    assert len(dry_outages) >= 1


def test_no_failure_below_threshold():
    G = CascadingGraph()
    G.graph.add_node("asset:X", kind="asset", failure_threshold_m=0.50, hmax_m=0.2)
    G.graph.add_node("tract:1", kind="tract", geoid="1")
    G.graph.add_edge("asset:X", "tract:1")
    assert G.failed_assets({"asset:X": 0.2}) == []
    assert G.propagate_outages([])["n_outaged_tracts"] == 0


def test_ead_integration_bounds(cfg, hmax_cog, tmp_path):
    paths = {
        "buildings": VEC / "buildings.geojson",
        "critical_infrastructure": VEC / "critical_infrastructure.geojson",
        "transit_entrances": VEC / "transit_entrances.geojson",
        "census_tracts": VEC / "census_tracts.geojson",
    }
    scenario_ids = [
        "S01_nuisance_pluvial",
        "S02_ida_rp10_pluvial",
        "S06_cloudburst_with_dep_gi",
        "S07_cloudburst_no_gi_baseline",
    ]
    hmax_by = {sid: hmax_cog for sid in scenario_ids}
    result = compute_ead_for_scenarios(cfg, scenario_ids, hmax_by, vector_paths=paths)
    assert result["total_ead_usd_per_yr"] >= 0.0
    # With flooded buildings in synthetic fixtures, EAD should be positive
    assert result["total_ead_usd_per_yr"] > 0.0
    tracts = result["tracts"]
    assert "ead_usd_per_yr" in tracts.columns
    assert (tracts["ead_usd_per_yr"] >= 0).all()
    # EAD should be finite and not explode beyond a reasonable ceiling
    assert result["total_ead_usd_per_yr"] < 1e12
    assert result["total_ea_transit_h"] >= 0.0


def test_gi_counterfactual_positive_benefit(cfg, hmax_cog):
    """S07 (no GI) should show higher damage than a reduced-depth S06 proxy."""
    paths = {
        "buildings": VEC / "buildings.geojson",
        "critical_infrastructure": VEC / "critical_infrastructure.geojson",
        "transit_entrances": VEC / "transit_entrances.geojson",
        "census_tracts": VEC / "census_tracts.geojson",
    }
    s07 = prepare_scenario_exposure(cfg, "S07_cloudburst_no_gi_baseline", hmax_cog, vector_paths=paths)
    s06 = prepare_scenario_exposure(cfg, "S06_cloudburst_with_dep_gi", hmax_cog, vector_paths=paths)

    # Synthetic fixtures share the same map — simulate GI depth reduction for S06
    s06 = dict(s06)
    b06 = s06["buildings"].copy()
    b06["hmax_m"] = b06["hmax_m"] * 0.6  # 40% depth reduction from GI
    s06["buildings"] = compute_scenario_damage(b06)

    benefit = gi_counterfactual_benefit(s07, s06)
    assert benefit["avoided_damage_usd"] > 0
    assert benefit["avoided_ead_usd_per_yr"] > 0
    assert benefit["depth_reduction_m"] > 0
    assert benefit["positive_benefit"] is True
    assert benefit["avoided_flooded_buildings"] >= 0


def test_build_graph_from_fixtures():
    facilities = gpd.read_file(VEC / "critical_infrastructure.geojson")
    tracts = gpd.read_file(VEC / "census_tracts.geojson")
    transit = gpd.read_file(VEC / "transit_entrances.geojson")
    graph = build_cascading_graph(facilities, tracts, transit)
    assert graph.graph.number_of_nodes() > 0
    kinds = {d.get("kind") for _, d in graph.graph.nodes(data=True)}
    assert "asset" in kinds
    assert "tract" in kinds
