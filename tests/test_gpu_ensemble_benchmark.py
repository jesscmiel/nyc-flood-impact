"""Phase 1: Hautacam inp hardening + GPU ensemble benchmark harness."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydro.build_quadtree import (
    LEGACY_SHA,
    QuadtreeBuildConfig,
    assert_legacy_untouched,
    build_quadtree_model,
    dedupe_source_points,
    sfincs_inp_text,
)
from validation.benchmark_gpu_ensemble import (
    BenchmarkConfig,
    extract_top_cfl_cells,
    run_benchmark,
)

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"


def _inp_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        fields[k.strip()] = v.strip()
    return fields


@pytest.mark.skipif(not LEGACY.exists(), reason="legacy DEM missing")
def test_legacy_dem_sha_preserved() -> None:
    sha = assert_legacy_untouched(QuadtreeBuildConfig(legacy_dem=LEGACY))
    assert sha == LEGACY_SHA
    assert sha.startswith("854232ba")


def test_sfincs_inp_hautacam_hardening() -> None:
    fields = _inp_fields(sfincs_inp_text())
    assert "dtout" not in fields
    assert float(fields["dtmapout"]) > 0
    assert fields["timestep_analysis"] == "1"
    assert "storecumprcp" not in fields

    with_inf = _inp_fields(sfincs_inp_text(infiltration_enabled=True, qinf=0.5))
    assert with_inf["storecumprcp"] == "1"
    assert float(with_inf["qinf"]) == 0.5


@pytest.mark.skipif(not LEGACY.exists(), reason="legacy DEM missing")
def test_build_quadtree_writes_hardened_inp(tmp_path: Path) -> None:
    report = build_quadtree_model(
        QuadtreeBuildConfig(
            out_dir=tmp_path,
            legacy_dem=LEGACY,
            dem_tiles_dir=tmp_path / "no_tiles",
            infiltration_enabled=True,
            qinf=0.25,
            src_points=[(580025.0, 4500025.0), (580025.0, 4500025.0)],
            src_discharges_m3s=[1.0, 2.0],
        )
    )
    fields = _inp_fields(Path(report["sfincs_inp"]).read_text())
    assert fields["dtmapout"]
    assert fields["timestep_analysis"] == "1"
    assert fields["storecumprcp"] == "1"
    assert fields["srcfile"] == "sfincs.src"
    assert fields["disfile"] == "sfincs.dis"
    assert report["src_dis"]["unique_cells"] == 2
    assert report["src_dis"]["warnings"]
    assert Path(report["src_dis"]["srcfile"]).exists()
    assert Path(report["src_dis"]["disfile"]).exists()
    assert report["legacy_sha"] == LEGACY_SHA


def test_dedupe_source_points_offsets_colocated() -> None:
    pts = [(580010.0, 4500010.0), (580010.0, 4500010.0), (580010.0, 4500010.0)]
    out = dedupe_source_points(pts, [1.0, 1.0, 1.0])
    assert out["unique_cells"] == len(set(out["cell_indices"]))
    assert out["unique_cells"] >= 2
    assert out["warnings"]


def test_benchmark_dry_run_schema(tmp_path: Path) -> None:
    report = run_benchmark(
        BenchmarkConfig(
            mode="historical-ida",
            n_ens=4,
            strict_gpu=False,
            dry_run=True,
            out_dir=tmp_path / "bench",
            ensemble_out=tmp_path / "ens",
        )
    )
    json_path = Path(report["outputs"]["json"])
    md_path = Path(report["outputs"]["markdown"])
    assert json_path.exists() and md_path.exists()
    raw = json.loads(json_path.read_text())
    for key in (
        "n_ens",
        "total_seconds",
        "ensemble_members_per_min",
        "stages",
        "vram",
        "nvidia_smi",
        "sfincs_inp_fields",
        "top_cfl_cells",
        "cog_validation",
        "pmtiles_validation",
        "legacy_dem_sha",
    ):
        assert key in raw
    assert raw["n_ens"] == 4
    assert raw["sfincs_inp_fields"]["dtmapout"]
    assert raw["sfincs_inp_fields"]["timestep_analysis"] == "1"
    assert raw["legacy_dem_sha"] == LEGACY_SHA or raw["legacy_dem_sha"] is None
    assert any(s["name"] == "earth2_forcing" for s in raw["stages"])
    assert any(s["name"] == "sfincs_openacc_cog_pmtiles" for s in raw["stages"])
    # dry-run still produces COGs/PMTiles via synthetic depths
    assert set(raw["cog_validation"]) >= {"p10", "p50", "p90"}


def test_extract_top_cfl_cells_empty(tmp_path: Path) -> None:
    assert extract_top_cfl_cells(tmp_path / "missing.nc") == []


def test_cfl_params_propagate_into_sfincs_inp() -> None:
    """configs/nyc_scenarios.yaml sfincs_defaults → sfincs.inp alpha/hmin/advlim."""
    from validation.benchmark_gpu_ensemble import load_sfincs_defaults

    defaults = load_sfincs_defaults(ROOT / "configs" / "nyc_scenarios.yaml")
    assert defaults["alpha"] == pytest.approx(0.45)
    assert defaults["hmin_cfl"] == pytest.approx(0.05)
    assert defaults["advlim"] == pytest.approx(0.25)

    fields = _inp_fields(
        sfincs_inp_text(
            alpha=defaults["alpha"],
            hmin_cfl=defaults["hmin_cfl"],
            advlim=defaults["advlim"],
        )
    )
    assert float(fields["alpha"]) == pytest.approx(0.45)
    assert float(fields["hmin"]) == pytest.approx(0.05)
    assert float(fields["advlim"]) == pytest.approx(0.25)
    assert "dtout" not in fields
    assert fields["timestep_analysis"] == "1"
