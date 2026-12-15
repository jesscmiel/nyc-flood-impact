"""Unit/integration tests for Earth2 forcing pipeline (historical-ida)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from forcing.earth2_pipeline import (
    Earth2ForcingConfig,
    build_forcing_dataset,
    cuda_available,
    run_forcing_pipeline,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "data" / "forecasts" / "nyc_precip_ida_ens2.nc"


@pytest.mark.skipif(not FIXTURE.exists(), reason="Ida fixture missing")
def test_historical_ida_shapes_and_crs(tmp_path: Path) -> None:
    cfg = Earth2ForcingConfig(
        mode="historical-ida",
        n_ens=4,
        fixture_path=FIXTURE,
        out_dir=tmp_path,
        resolution_m=4000.0,
        output_format="netcdf",
    )
    ds = build_forcing_dataset(cfg)
    da = ds["precipitation_mm_hr"]
    assert da.dims == ("ensemble", "lead_time_hours", "y", "x")
    assert da.sizes["ensemble"] == 4
    assert da.sizes["y"] > 0 and da.sizes["x"] > 0
    assert str(ds.attrs.get("crs")) == "EPSG:32618"
    assert da.attrs.get("units") in {"mm hr-1", "mm/hr"}
    assert float(np.nanmax(da.values)) > 0.0


@pytest.mark.skipif(not FIXTURE.exists(), reason="Ida fixture missing")
def test_historical_ida_writes_nonempty(tmp_path: Path) -> None:
    meta = run_forcing_pipeline(
        Earth2ForcingConfig(
            mode="historical-ida",
            n_ens=4,
            fixture_path=FIXTURE,
            out_dir=tmp_path,
            resolution_m=5000.0,
            output_format="both",
        )
    )
    assert meta["non_empty"] is True
    assert Path(meta["outputs"]["netcdf"]).exists()
    assert Path(meta["outputs"]["zarr"]).exists()
    with xr.open_dataset(meta["outputs"]["netcdf"]) as ds:
        assert "precipitation_mm_hr" in ds
        assert ds["precipitation_mm_hr"].sizes["ensemble"] == 4


def test_cuda_probe_does_not_crash() -> None:
    # May be False on CI; must be a bool.
    assert isinstance(cuda_available(), bool)


def test_live_mode_raises_without_stack() -> None:
    cfg = Earth2ForcingConfig(mode="live", n_ens=2, require_cuda=True)
    with pytest.raises((RuntimeError, ImportError, FileNotFoundError)):
        build_forcing_dataset(cfg)
