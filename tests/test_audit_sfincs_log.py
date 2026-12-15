"""Phase 1: sfincs.log audit + Hautacam spatial infiltration keywords."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hydro.build_quadtree import sfincs_inp_text
from preprocessing.build_nyc_infiltration import (
    hautacam_inp_keywords,
    validate_infiltration_netcdf,
    write_infiltration_netcdf,
)
from validation.audit_sfincs_log import (
    append_gpu_device_footer,
    audit_log_file,
    parse_sfincs_log,
)

ROOT = Path(__file__).resolve().parents[1]
REAL_LOG = ROOT / "outputs" / "sfincs_quadtree_v25" / "sfincs.log"

SAMPLE_LOG = """
------------ Welcome to SFINCS ------------
Build-Revision: $Rev: v2.5.0 Hautacam Release 2026.02
Build-Date: $Date: 2026-10-30
 Warning : sfincs.inp keyword "precipfile" is deprecated, use "prcfile" instead
------------------------------------------
Processes
------------------------------------------
Subgrid topography   : yes
Quadtree refinement  : no
Advection            : no
Viscosity            : no
Coriolis             : no
Wind                 : no
Atmospheric pressure : no
Precipitation        : yes
Infiltration         : yes
SnapWave             : no
Wave paddles         : no
------------------------------------------
---- Using 32 of 32 available threads ----
---------- Simulation finished -----------
 Total time                   :      1.250
 Time in input                :      0.100
 Time in simulation           :      1.100 (100.0%)
 Average time step (s)  :     8.500
 Minimum time step (s)  :     2.000
 Number of timesteps    :      424
 Max water volume balance error : 1.2e-06
 OpenACC GPU device            : NVIDIA GeForce RTX 4090
 Compute capability            : 8.9 (target cc89 / sm_89)
 Bound to RTX 4090 cc89        : yes
----------- Closing off SFINCS -----------
"""


def test_parse_process_flags_and_timing() -> None:
    audit = parse_sfincs_log(SAMPLE_LOG, log_path="sample.log")
    assert audit.build_revision == "2.5.0"
    assert audit.build_name == "Hautacam"
    assert audit.processes["Precipitation"] is True
    assert audit.processes["Subgrid topography"] is True
    assert audit.processes["Infiltration"] is True
    assert audit.processes["Advection"] is False
    assert audit.processes["Viscosity"] is False
    assert audit.avg_dt_s == pytest.approx(8.5)
    assert audit.min_dt_s == pytest.approx(2.0)
    assert audit.timesteps == 424
    assert audit.volume_balance_error == pytest.approx(1.2e-6)
    assert audit.timing["total_time"] == pytest.approx(1.25)
    assert audit.threads_used == 32
    assert any("deprecated" in w.lower() for w in audit.warnings)
    assert audit.ignored_or_deprecated
    assert audit.gpu["likely_gpu"] is True
    assert audit.gpu["bound_to_cc89"] is True


def test_audit_detects_errors() -> None:
    text = SAMPLE_LOG + "\n Error : boom failed\n"
    audit = parse_sfincs_log(text)
    assert audit.errors
    assert audit.ok is False


@pytest.mark.skipif(not REAL_LOG.exists(), reason="benchmark sfincs.log missing")
def test_audit_latest_benchmark_log(tmp_path: Path) -> None:
    out = tmp_path / "audit.json"
    report = audit_log_file(REAL_LOG, write_footer_if_missing=True)
    out.write_text(json.dumps(report, indent=2))
    assert report["processes"]["Precipitation"] is True
    assert report["processes"]["Subgrid topography"] is True
    assert report["summary"]["warnings"] >= 0
    assert report["gpu"].get("likely_gpu") is True
    assert report["gpu"].get("bound_to_cc89") is True
    # Footer / sidecar written for cc89 confirmation (log may be root-owned from Docker).
    assert (REAL_LOG.parent / "sfincs_gpu_device.json").exists()
    footer_ok = (
        "OpenACC GPU device confirmation" in REAL_LOG.read_text(errors="replace")
        or (REAL_LOG.parent / "sfincs.log.gpu_footer").exists()
    )
    assert footer_ok


def test_append_gpu_footer(tmp_path: Path) -> None:
    log = tmp_path / "sfincs.log"
    log.write_text("------------ Welcome to SFINCS ------------\n")
    meta = append_gpu_device_footer(
        log,
        device_meta={"backend": "docker", "image": "deltares/sfincs-gpu:sfincs-v2.5.0-Hautacam", "gpus": "all"},
    )
    text = log.read_text()
    assert "OpenACC GPU device confirmation" in text
    assert meta.get("footer_written") is True
    audit = parse_sfincs_log(text, log_path=log)
    # Re-attach sidecar so cc89 binding is confirmed even if nvidia-smi unavailable in CI.
    from validation.audit_sfincs_log import attach_gpu_footer_meta

    attach_gpu_footer_meta(audit, {**meta, "name": "NVIDIA GeForce RTX 4090", "compute_capability": "8.9"})
    assert audit.gpu["bound_to_cc89"] is True


def test_spatial_infiltration_hautacam_keywords(tmp_path: Path) -> None:
    report = write_infiltration_netcdf(tmp_path)
    check = validate_infiltration_netcdf(Path(report["inffile"]), inftype="cna")
    assert check["ok"] is True
    assert check["has_scs"] is True
    assert check["has_CN"] and check["has_Smax"] and check["has_inf_rate"]

    keys = hautacam_inp_keywords(inffile="sfincs.infiltration.nc")
    assert keys == {"inftype": "cna", "inffile": "sfincs.infiltration.nc", "storecumprcp": "1"}

    fields: dict[str, str] = {}
    text = sfincs_inp_text(spatial_infiltration=True, inffile="sfincs.infiltration.nc", inftype="cna")
    for line in text.splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip()
    assert fields["inftype"] == "cna"
    assert fields["inffile"] == "sfincs.infiltration.nc"
    assert fields["storecumprcp"] == "1"
    assert "precipfile" not in fields
    assert fields["prcfile"] == "sfincs.prcp"
