from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import geopandas as gpd
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env={**dict(__import__("os").environ), "PYTHONPATH": str(ROOT)},
    )


@pytest.fixture(scope="module")
def empirical_outputs(tmp_path_factory):
    # Ensure synthetic base outputs exist for local-only validation.
    r0 = _run(["tests/fixtures/make_synthetic_sfincs.py"])
    assert r0.returncode == 0, r0.stdout + r0.stderr
    r0b = _run(["tests/fixtures/make_synthetic_vectors.py"])
    assert r0b.returncode == 0, r0b.stdout + r0b.stderr

    # Build COG and susceptibility outputs.
    r1 = _run(
        [
            "-m",
            "src.export.cloud_native_export",
            "--map",
            "tests/fixtures/cpu_baseline/sfincs_map.nc",
            "--dem",
            "tests/fixtures/subgrid_dem.tif",
            "--out-dir",
            "outputs/cpu_baseline",
            "--scenario",
            "empirical_cpu",
            "--validate",
        ]
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    r2 = _run(
        [
            "-m",
            "src.impact.nyc_susceptibility",
            "--config",
            "configs/nyc_scenarios.yaml",
            "--scenario",
            "ida_tidesurge_rp10_pluvial",
            "--hmax-cog",
            "outputs/cpu_baseline/hmax_cog.tif",
            "--out-dir",
            "outputs/impact",
        ]
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr

    # Fetch empirical validation datasets (quick mode).
    r3 = _run(["scripts/fetch_nyc_validation.py", "--quick", "--force", "--offline"])
    assert r3.returncode == 0, r3.stdout + r3.stderr

    # Run benchmark module.
    r4 = _run(
        [
            "-m",
            "src.validation.nyc_empirical_validation",
            "--hmax-cog",
            "outputs/cpu_baseline/hmax_cog.tif",
            "--susceptibility-tracts",
            "outputs/impact/tract_susceptibility_ida_tidesurge_rp10_pluvial.geojson",
            "--fvi-tracts",
            "data/validation/nyc_fvi_tracts.gpkg",
            "--reports-311",
            "data/validation/nyc_311_flood_reports.gpkg",
            "--floodnet-sensors",
            "data/validation/nyc_floodnet_sensors.gpkg",
            "--out-json",
            "outputs/validation/nyc_empirical_benchmark.json",
            "--out-blindspot-gpkg",
            "outputs/validation/fvi_blindspot_tracts.gpkg",
        ]
    )
    assert r4.returncode == 0, r4.stdout + r4.stderr
    return {
        "json": ROOT / "outputs/validation/nyc_empirical_benchmark.json",
        "blindspot": ROOT / "outputs/validation/fvi_blindspot_tracts.gpkg",
        "validation_dir": ROOT / "data/validation",
    }


def test_validation_datasets_schema(empirical_outputs):
    vdir = empirical_outputs["validation_dir"]
    paths = {
        "fvi": vdir / "nyc_fvi_tracts.gpkg",
        "f311": vdir / "nyc_311_flood_reports.gpkg",
        "floodnet": vdir / "nyc_floodnet_sensors.gpkg",
    }
    for p in paths.values():
        assert p.exists() and p.stat().st_size > 0
    fvi = gpd.read_file(paths["fvi"])
    assert {"geoid", "fshri", "ss_cur", "ss_50s", "ss_80s", "tid_20s", "tid_50s", "tid_80s"}.issubset(fvi.columns)
    assert fvi.geometry.notna().all()
    f311 = gpd.read_file(paths["f311"])
    assert {"unique_key", "created_date", "complaint_type", "descriptor"}.issubset(f311.columns)
    floodnet = gpd.read_file(paths["floodnet"])
    assert {"deployment_id", "name", "sensor_type"}.issubset(floodnet.columns)


def test_empirical_outputs_and_quadrants(empirical_outputs):
    report_path = empirical_outputs["json"]
    blind_path = empirical_outputs["blindspot"]
    assert report_path.exists() and report_path.stat().st_size > 0
    assert blind_path.exists() and blind_path.stat().st_size > 0
    report = json.loads(report_path.read_text())
    assert "point_validation" in report
    assert "nyc_311" in report["point_validation"]
    assert "floodnet" in report["point_validation"]
    quadrants = {row["quadrant"] for row in report["fvi_blindspot_quadrants"]}
    expected = {
        "Coastal + Pluvial Compound Hotspot",
        "Inland Pluvial Blind-Spot",
        "Coastal Surge Legacy Zone",
        "Low Compound Risk",
    }
    assert quadrants.issubset(expected)
    blind = gpd.read_file(blind_path)
    assert "blindspot_quadrant" in blind.columns
    assert blind["blindspot_quadrant"].notna().all()
