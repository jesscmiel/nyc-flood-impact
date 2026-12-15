"""Tests for HydroMT-SFINCS quadtree scaffold + GPU ensemble exporter."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import rasterio

from hydro.build_quadtree import (
    LEGACY_SHA,
    QuadtreeBuildConfig,
    assert_legacy_untouched,
    build_quadtree_model,
)
from hydro.run_sfincs_gpu import SfincsGpuConfig, run_sfincs_gpu_ensemble

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"


@pytest.mark.skipif(not LEGACY.exists(), reason="legacy DEM missing")
def test_legacy_dem_sha_guard() -> None:
    sha = assert_legacy_untouched(QuadtreeBuildConfig(legacy_dem=LEGACY))
    assert sha.startswith("854232ba")
    assert sha == LEGACY_SHA


@pytest.mark.skipif(not LEGACY.exists(), reason="legacy DEM missing")
def test_quadtree_scaffold_writes_sfincs_nc(tmp_path: Path) -> None:
    report = build_quadtree_model(
        QuadtreeBuildConfig(
            out_dir=tmp_path,
            fine_res_m=5.0,
            coarse_res_m=25.0,
            legacy_dem=LEGACY,
            dem_tiles_dir=tmp_path / "no_tiles",
        )
    )
    assert report["legacy_untouched"] is True
    assert Path(report["sfincs_nc"]).exists()
    assert Path(report["sbgfile"]).exists()
    assert Path(report["sfincs_inp"]).exists()
    assert Path(report["precipfile"]).exists()
    assert report["crs"] == "EPSG:32618"
    inp = Path(report["sfincs_inp"]).read_text()
    fields = {}
    for line in inp.splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        fields[key.strip()] = value.strip()
    assert fields["qtrfile"] == "sfincs.nc"
    assert fields["sbgfile"] == "sfincs.sbg"
    assert "precipfile" not in fields  # deprecated in Hautacam
    assert fields["prcfile"] == "sfincs.prcp"
    assert fields["storehsubgrid"] == "1"
    assert fields["tref"] and fields["tstart"] and fields["tstop"]
    assert "dtout" not in fields
    assert float(fields["dtmapout"]) > 0
    assert float(fields["dtmaxout"]) > 0
    assert fields["timestep_analysis"] == "1"
    assert "storecumprcp" not in fields  # infiltration off by default
    import xarray as xr

    with xr.open_dataset(report["sfincs_nc"]) as ds:
        assert "mesh2d_nFaces" in ds.dims
        for name in ("n", "m", "level", "z", "mask", "mu1", "nu1"):
            assert name in ds
        assert int(ds.attrs["nr_levels"]) == 1


def test_gpu_ensemble_cog_percentiles(tmp_path: Path) -> None:
    # Build a tiny precip NetCDF
    import xarray as xr

    precip = xr.Dataset(
        {
            "precipitation_mm_hr": (
                ("ensemble", "y", "x"),
                np.linspace(1, 20, 4 * 16 * 16, dtype=np.float32).reshape(4, 16, 16),
            )
        }
    )
    nc = tmp_path / "precip.nc"
    precip.to_netcdf(nc)
    out = tmp_path / "ens"
    report = run_sfincs_gpu_ensemble(
        SfincsGpuConfig(
            precip_nc=nc,
            out_dir=out,
            n_ens=4,
            dry_run=True,
            write_pmtiles=True,
            assets_geojson=ROOT / "figures" / "product_assets" / "decision_desk_shortlist.geojson",
        )
    )
    assert set(report["cogs"]) >= {"p10", "p50", "p90"}
    for key in ("p10", "p50", "p90"):
        cog = Path(report["cogs"][key]["path"])
        assert cog.exists()
        with rasterio.open(cog) as ds:
            arr = ds.read(1)
            assert arr.shape[0] > 0 and arr.shape[1] > 0
            assert np.isfinite(arr[arr != ds.nodata]).any()
    assert Path(report["exposed_assets_geojson"]).exists()
