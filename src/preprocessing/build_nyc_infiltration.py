"""Build Hautacam spatial infiltration NetCDF for NYC pilot domains.

SFINCS v2.5.0 (Hautacam) spatial infiltration uses::

    inftype = cna
    inffile = sfincs.infiltration.nc
    storecumprcp = 1

For ``inftype = cna`` Hautacam reads the ``scs`` variable (potential maximum
soil-moisture retention **S** in inches). We also store companion diagnostics
``CN``, ``Smax`` (m), and ``inf_rate`` (mm/hr) so dashboards / audits can
inspect curve-number provenance without changing the solver path.

CLI::

    python -m preprocessing.build_nyc_infiltration --out-dir outputs/sfincs_quadtree_v25
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import xarray as xr

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO_ROOT / "outputs" / "sfincs_quadtree_v25"
DEFAULT_INFFILE = "sfincs.infiltration.nc"

# Hautacam-required + companion diagnostic names.
HAUTACAM_CNA_VAR = "scs"
COMPANION_VARS = ("CN", "Smax", "inf_rate")


@dataclass
class InfiltrationBuildConfig:
    out_dir: Path = DEFAULT_OUT
    inffile_name: str = DEFAULT_INFFILE
    inftype: str = "cna"
    nmax: int = 6
    mmax: int = 6
    # Urban-ish default CN (~85) → S = 1000/CN - 10 inches
    cn_default: float = 85.0
    # Optional uniform rate diagnostic (mm/hr); not used by cna solver path.
    inf_rate_mm_hr: float = 0.0
    storecumprcp: int = 1


def cn_to_scs_inches(cn: np.ndarray | float) -> np.ndarray:
    """USDA Curve Number → potential max retention S (inches)."""
    cn_arr = np.asarray(cn, dtype=np.float64)
    cn_arr = np.clip(cn_arr, 1.0, 100.0)
    return (1000.0 / cn_arr) - 10.0


def scs_inches_to_smax_m(scs_in: np.ndarray | float) -> np.ndarray:
    """Convert S (inches) → Smax (metres)."""
    return np.asarray(scs_in, dtype=np.float64) * 0.0254


def build_infiltration_dataset(
    cfg: InfiltrationBuildConfig | None = None,
    *,
    cn: np.ndarray | None = None,
) -> xr.Dataset:
    """Create a quadtree-aligned Hautacam infiltration NetCDF dataset."""
    cfg = cfg or InfiltrationBuildConfig()
    ncells = int(cfg.nmax * cfg.mmax)
    if cn is None:
        cn_arr = np.full(ncells, float(cfg.cn_default), dtype=np.float32)
    else:
        cn_arr = np.asarray(cn, dtype=np.float32).ravel()
        if cn_arr.size != ncells:
            raise ValueError(f"CN array size {cn_arr.size} != ncells {ncells}")

    scs = cn_to_scs_inches(cn_arr).astype(np.float32)
    smax_m = scs_inches_to_smax_m(scs).astype(np.float32)
    inf_rate = np.full(ncells, float(cfg.inf_rate_mm_hr), dtype=np.float32)

    ds = xr.Dataset(
        data_vars={
            # Hautacam cna required variable
            HAUTACAM_CNA_VAR: (("mesh2d_nFaces",), scs, {"units": "inch", "long_name": "SCS potential max retention S"}),
            "CN": (("mesh2d_nFaces",), cn_arr, {"units": "1", "long_name": "Curve Number"}),
            "Smax": (("mesh2d_nFaces",), smax_m, {"units": "m", "long_name": "Max soil moisture storage"}),
            "inf_rate": (("mesh2d_nFaces",), inf_rate, {"units": "mm.hr-1", "long_name": "Diagnostic infiltration rate"}),
        },
        attrs={
            "inftype": cfg.inftype,
            "title": "NYC Hautacam spatial infiltration (cna)",
            "convention_note": (
                "SFINCS v2.5.0 Hautacam reads 'scs' for inftype=cna; "
                "CN/Smax/inf_rate are companion diagnostics derived from CN."
            ),
        },
    )
    return ds


def write_infiltration_netcdf(
    out_dir: Path,
    cfg: InfiltrationBuildConfig | None = None,
    *,
    cn: np.ndarray | None = None,
) -> dict[str, Any]:
    cfg = cfg or InfiltrationBuildConfig(out_dir=out_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ds = build_infiltration_dataset(cfg, cn=cn)
    path = out_dir / cfg.inffile_name
    ds.to_netcdf(path)
    report = {
        "inffile": str(path),
        "inftype": cfg.inftype,
        "storecumprcp": cfg.storecumprcp,
        "variables": list(ds.data_vars),
        "hautacam_required": [HAUTACAM_CNA_VAR],
        "companion": list(COMPANION_VARS),
        "n_cells": int(ds.sizes["mesh2d_nFaces"]),
        "sfincs_inp_keywords": {
            "inftype": cfg.inftype,
            "inffile": cfg.inffile_name,
            "storecumprcp": cfg.storecumprcp,
        },
    }
    meta = out_dir / "infiltration_build.json"
    meta.write_text(json.dumps(report, indent=2))
    report["meta"] = str(meta)
    return report


def validate_infiltration_netcdf(path: Path, *, inftype: str = "cna") -> dict[str, Any]:
    """Confirm NetCDF variable names are Hautacam-compatible."""
    path = Path(path)
    with xr.open_dataset(path) as ds:
        names = set(ds.data_vars)
    required = {HAUTACAM_CNA_VAR} if inftype == "cna" else set()
    missing_required = sorted(required - names)
    missing_companion = sorted(set(COMPANION_VARS) - names)
    return {
        "path": str(path),
        "inftype": inftype,
        "variables": sorted(names),
        "ok": not missing_required,
        "missing_required": missing_required,
        "missing_companion": missing_companion,
        "has_CN": "CN" in names,
        "has_Smax": "Smax" in names,
        "has_inf_rate": "inf_rate" in names,
        "has_scs": "scs" in names,
    }


def hautacam_inp_keywords(
    *,
    inffile: str = DEFAULT_INFFILE,
    inftype: str = "cna",
    storecumprcp: int = 1,
) -> dict[str, str]:
    """Exact ``sfincs.inp`` keywords for spatial infiltration (Hautacam)."""
    return {
        "inftype": inftype,
        "inffile": inffile,
        "storecumprcp": str(int(storecumprcp)),
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    p.add_argument("--inffile-name", default=DEFAULT_INFFILE)
    p.add_argument("--cn", type=float, default=85.0)
    p.add_argument("--inf-rate", type=float, default=0.0, help="Diagnostic mm/hr")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = InfiltrationBuildConfig(
        out_dir=args.out_dir,
        inffile_name=args.inffile_name,
        cn_default=args.cn,
        inf_rate_mm_hr=args.inf_rate,
    )
    report = write_infiltration_netcdf(args.out_dir, cfg)
    check = validate_infiltration_netcdf(Path(report["inffile"]), inftype=cfg.inftype)
    print(json.dumps({"report": report, "validate": check}, indent=2))
    return 0 if check["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
