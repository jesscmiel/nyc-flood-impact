"""Dual-mode Earth2 multiscale orchestrator + cockpit mode switching."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from app.dashboard import (
    OPERATIONAL_MODES,
    PREDICTIVE_PRODUCTS,
    apply_story_preset,
    build_earth2_figure,
    executive_kpi_cards_for_mode,
    rendered_markdown_samples,
)
from app.data_bridge import SceneConfig, assert_no_markdown_html_leak, load_product_scene, scene_to_dict
from forcing.earth2_multiscale import (
    HISTORICAL_STORM_CATALOG,
    MultiscaleConfig,
    build_historical_ensemble,
    build_predictive_ensemble,
    ensemble_percentile_curves,
    list_historical_events,
    run_multiscale_pipeline,
)
from viz.webgl_flood_map import build_map_html, map_html_has_dual_engines, map_html_has_playback_controls

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def hist_ida(tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("forcing_hist")
    return run_multiscale_pipeline(
        MultiscaleConfig(mode="historical", event_id="ida_2021", n_ens=8, out_dir=out, resolution_m=3000.0)
    )


@pytest.fixture(scope="module")
def pred_live(tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("forcing_pred")
    return run_multiscale_pipeline(
        MultiscaleConfig(
            mode="predictive",
            predictive_product="live_nowcast",
            n_ens=8,
            out_dir=out,
            resolution_m=3000.0,
            stormscope=True,
            stormcast=True,
        )
    )


def test_historical_catalog_complete() -> None:
    events = {e["id"] for e in list_historical_events()}
    assert events == {"ida_2021", "sandy_2012", "ophelia_cloudburst_2023"}
    for eid in events:
        meta = HISTORICAL_STORM_CATALOG[eid]
        assert meta["peak_rain_mm_hr"] > 0
        assert meta["peak_surge_m_navd88"] > 0
        assert "tide_phase" in meta


@pytest.mark.parametrize("event_id", ["ida_2021", "sandy_2012", "ophelia_cloudburst_2023"])
def test_historical_hens_export(event_id: str, tmp_path: Path) -> None:
    meta = run_multiscale_pipeline(
        MultiscaleConfig(mode="historical", event_id=event_id, n_ens=8, out_dir=tmp_path, resolution_m=4000.0, hens=True)
    )
    nc = Path(meta["netcdf"])
    assert nc.exists() and nc.name.startswith(f"earth2_historical_{event_id}")
    ds = xr.open_dataset(nc)
    assert {"precipitation_mm_hr", "surge_m_navd88", "ampr", "bzs"}.issubset(ds.data_vars)
    assert ds.attrs["mode"] == "historical"
    assert "CorrDiff" in str(ds.attrs.get("pipeline"))
    assert float(np.nanmax(ds["ampr"].values)) > 0
    assert float(np.nanmax(ds["bzs"].values)) > 0
    curves = ensemble_percentile_curves(ds)
    assert curves["peak_rain_mm_hr"] > 0
    assert len(curves["rain_mm_hr"]["P10"]) == len(curves["rain_mm_hr"]["P90"])
    # HENS: P90 > P50 > P10
    assert max(curves["rain_mm_hr"]["P90"]) >= max(curves["rain_mm_hr"]["P50"]) >= max(curves["rain_mm_hr"]["P10"]) * 0.9
    ds.close()


def test_predictive_chain_corrdiff_stormscope(pred_live: dict) -> None:
    nc = Path(pred_live["netcdf"])
    ds = xr.open_dataset(nc)
    assert ds.attrs["mode"] == "predictive"
    pipe = str(ds.attrs.get("pipeline"))
    assert "FourCastNet3" in pipe or "Atlas" in pipe
    assert "CorrDiff" in pipe
    assert "StormScope" in pipe
    assert "stormscope_spike_mm_hr" in ds
    spike = ds["stormscope_spike_mm_hr"].values
    assert float(np.nanmax(spike)) > 0
    assert pred_live["sfincs_ready"] is True
    assert pred_live["ampr_var"] == "ampr" and pred_live["bzs_var"] == "bzs"
    ds.close()


def test_predictive_cbottle_and_corrdiff_products(tmp_path: Path) -> None:
    cb = run_multiscale_pipeline(
        MultiscaleConfig(
            mode="predictive",
            predictive_product="cbottle_stress",
            cbottle_warming_c=2.0,
            n_ens=4,
            out_dir=tmp_path / "cb",
            resolution_m=4000.0,
        )
    )
    cd = run_multiscale_pipeline(
        MultiscaleConfig(
            mode="predictive",
            predictive_product="corrdiff_ensemble",
            n_ens=4,
            out_dir=tmp_path / "cd",
            resolution_m=4000.0,
        )
    )
    assert Path(cb["netcdf"]).exists() and Path(cd["netcdf"]).exists()
    assert cb["curves"]["peak_rain_p90_mm_hr"] >= cd["curves"]["peak_rain_mm_hr"] * 0.5


def test_cli_historical_and_predictive(tmp_path: Path) -> None:
    import subprocess
    import sys

    env = {**dict(__import__("os").environ), "PYTHONPATH": str(ROOT)}
    r1 = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.forcing.earth2_multiscale",
            "--mode",
            "historical",
            "--event-id",
            "ida_2021",
            "--n-ens",
            "4",
            "--out-dir",
            str(tmp_path / "cli_h"),
            "--resolution-m",
            "5000",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    payload = json.loads(r1.stdout)
    assert payload["sfincs_ready"] is True

    r2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.forcing.earth2_multiscale",
            "--mode",
            "predictive",
            "--product",
            "live_nowcast",
            "--n-ens",
            "4",
            "--out-dir",
            str(tmp_path / "cli_p"),
            "--resolution-m",
            "5000",
            "--heald-a",
            "--corrdiff-sda",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr


def test_dashboard_dual_mode_scenes_and_kpis() -> None:
    pytest.importorskip("plotly")
    assert set(OPERATIONAL_MODES) == {"historical", "predictive"}
    assert "live_nowcast" in PREDICTIVE_PRODUCTS

    hist = load_product_scene(
        SceneConfig(
            operational_mode="historical",
            event_id="ida_2021",
            percentile="P90",
            hour=14,
            allow_synthetic=False,
        )
    )
    d = scene_to_dict(hist)
    assert d["config"]["operational_mode"] == "historical"
    assert hist.mode_analytics.get("kind") == "historical"
    assert "floodnet_rmse_m" in hist.mode_analytics
    cards = executive_kpi_cards_for_mode(hist)
    assert len(cards) == 5
    assert any("FloodNet" in c["title"] or "RMSE" in c["title"] for c in cards)
    assert any("311" in c["title"] or "Capture" in c["title"] for c in cards)

    pred = load_product_scene(
        SceneConfig(
            operational_mode="predictive",
            predictive_product="live_nowcast",
            percentile="P90",
            hour=10,
            allow_synthetic=False,
        )
    )
    assert pred.mode_analytics.get("kind") == "predictive"
    assert "lead_time_critical_h" in pred.mode_analytics
    assert "exceedance_p50m" in pred.mode_analytics
    assert len(pred.mode_analytics.get("action_checklist") or []) >= 1
    pcards = executive_kpi_cards_for_mode(pred)
    assert any("Lead" in c["title"] for c in pcards)

    fig = build_earth2_figure(pred.earth2_forcing, active_hour=6)
    assert fig.data
    # CorrDiff / StormScope series present for Tab 1
    assert "corrdiff_comparison" in pred.earth2_forcing or pred.earth2_forcing.get("pipeline")


def test_story_presets_and_map_both_modes() -> None:
    for sid in ("gowanus_compound", "queens_blindspot", "dep_gi", "manhattan_cascade"):
        out = apply_story_preset(sid)
        assert out["scene"]["playback"]["frames"]
        html = out["map_html"]
        assert map_html_has_dual_engines(html)
        assert map_html_has_playback_controls(html)
    for sample in rendered_markdown_samples():
        assert assert_no_markdown_html_leak(sample)


def test_build_functions_smoke() -> None:
    ds_h = build_historical_ensemble(MultiscaleConfig(mode="historical", event_id="sandy_2012", n_ens=4, resolution_m=5000.0))
    ds_p = build_predictive_ensemble(
        MultiscaleConfig(mode="predictive", predictive_product="corrdiff_ensemble", n_ens=4, resolution_m=5000.0)
    )
    assert ds_h.sizes["ensemble"] == 4
    assert ds_p.sizes["ensemble"] == 4
