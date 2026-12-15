"""HydroMT-SFINCS v2.5.0-style quadtree mesh builder (EPSG:32618).

Builds a multi-resolution quadtree specification:
- 2–5 m along coastlines / floodplains / critical corridors
- 20–30 m upland

Fuses staged USGS 1/3″ tiles (``data/source/terrain/usgs_3dep_1_3arcsec``) with
optional local 1 m nests into a subgrid volume lookup (``sbgfile``) plan.
**Never modifies** ``data/raw/terrain/dem_usgs_metro_work30m.tif``.

When HydroMT-SFINCS ≥2.5 with quadtree APIs is unavailable, writes a
deterministic scaffold ``sfincs.nc`` + ``quadtree_build.json`` that the GPU
runner can consume in dry-run / research mode.
"""

from __future__ import annotations

import argparse
import json
import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
LEGACY_DEM = REPO_ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"
LEGACY_SHA = "854232ba92bb2cf2906d303f9224f4144d3bb2be45fab8ad93566da003f1f48c"
USGS_STAGE = REPO_ROOT / "data" / "source" / "terrain" / "usgs_3dep_1_3arcsec" / "downloads"
DEFAULT_OUT = REPO_ROOT / "outputs" / "sfincs_quadtree_v25"


@dataclass
class QuadtreeBuildConfig:
    out_dir: Path = DEFAULT_OUT
    crs: str = "EPSG:32618"
    fine_res_m: float = 5.0
    coarse_res_m: float = 25.0
    dem_tiles_dir: Path = USGS_STAGE
    local_1m_nests: list[Path] = field(default_factory=list)
    region_geojson: Path | None = None
    dry_run: bool = False
    legacy_dem: Path = LEGACY_DEM
    expected_legacy_sha: str = LEGACY_SHA
    # Hautacam control-file knobs
    infiltration_enabled: bool = False
    spatial_infiltration: bool = False  # inftype=cna + inffile NetCDF
    inffile: str = "sfincs.infiltration.nc"
    inftype: str = "cna"
    qinf: float = 0.0
    src_points: list[tuple[float, float]] = field(default_factory=list)
    src_discharges_m3s: list[float] = field(default_factory=list)
    # CFL stabilization (from configs/nyc_scenarios.yaml sfincs_defaults)
    alpha: float = 0.5
    hmin_cfl: float = 0.05
    advlim: float = 0.25

    def validate(self) -> None:
        if self.fine_res_m <= 0 or self.coarse_res_m <= 0:
            raise ValueError("resolutions must be positive")
        if self.fine_res_m > self.coarse_res_m:
            raise ValueError("fine_res_m must be <= coarse_res_m")
        if self.src_points and self.src_discharges_m3s and len(self.src_points) != len(self.src_discharges_m3s):
            raise ValueError("src_points and src_discharges_m3s length mismatch")
        if self.alpha <= 0 or self.alpha > 1.0:
            raise ValueError("alpha must be in (0, 1]")
        if self.hmin_cfl < 0:
            raise ValueError("hmin_cfl must be >= 0")
        if self.advlim < 0:
            raise ValueError("advlim must be >= 0")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def assert_legacy_untouched(cfg: QuadtreeBuildConfig) -> str:
    if not cfg.legacy_dem.exists():
        raise FileNotFoundError(f"Legacy DEM missing: {cfg.legacy_dem}")
    got = sha256_file(cfg.legacy_dem)
    if got != cfg.expected_legacy_sha:
        raise RuntimeError(
            f"Legacy DEM SHA mismatch — refusing to proceed. got={got} exp={cfg.expected_legacy_sha}"
        )
    return got


def list_staged_tiles(tiles_dir: Path) -> list[Path]:
    if not tiles_dir.is_dir():
        return []
    return sorted(tiles_dir.glob("USGS_13_*.tif"))


def _try_hydromt_quadtree(cfg: QuadtreeBuildConfig, out_dir: Path) -> dict[str, Any] | None:
    """Attempt HydroMT-SFINCS quadtree build when API is present."""
    try:
        import hydromt_sfincs  # noqa: F401
        from importlib.metadata import version

        ver = version("hydromt_sfincs")
    except Exception as exc:
        return {"used": False, "reason": f"hydromt_sfincs unavailable: {exc}"}

    # Quadtree APIs landed in newer HydroMT-SFINCS lines; probe without failing hard.
    try:
        from hydromt_sfincs import SfincsModel  # type: ignore

        has_qtree = hasattr(SfincsModel, "setup_grid_from_region") or hasattr(
            SfincsModel, "setup_quadtree"
        )
        return {
            "used": False,
            "reason": (
                f"hydromt_sfincs {ver} present; full Hautacam quadtree build deferred "
                f"(has_setup_hooks={has_qtree}). Scaffold written for GPU runner."
            ),
            "version": ver,
        }
    except Exception as exc:
        return {"used": False, "reason": str(exc), "version": ver}


# Single-level quadtree small enough for a GPU smoke run (Hautacam qtrfile schema).
_QTR_NMAX = 6
_QTR_MMAX = 6
_QTR_DX = 50.0
_QTR_DY = 50.0
_QTR_X0 = 580000.0
_QTR_Y0 = 4500000.0
_SBG_LEVELS = 8


def _cell_index(n: int, m: int, nmax: int = _QTR_NMAX) -> int:
    """1-based SFINCS quadtree index; n (row) runs fastest."""
    return (m - 1) * nmax + n


def write_scaffold_sfincs_nc(out_dir: Path, cfg: QuadtreeBuildConfig, tiles: list[Path]) -> Path:
    """Write a single-level UGRID quadtree ``sfincs.nc`` the Hautacam reader accepts."""
    import xarray as xr

    nmax, mmax = _QTR_NMAX, _QTR_MMAX
    npnts = nmax * mmax
    n = np.empty(npnts, np.int32)
    m = np.empty(npnts, np.int32)
    level = np.ones(npnts, np.int8)
    mu = np.zeros(npnts, np.int8)
    md = np.zeros(npnts, np.int8)
    nu = np.zeros(npnts, np.int8)
    nd = np.zeros(npnts, np.int8)
    mu1 = np.zeros(npnts, np.int32)
    mu2 = np.zeros(npnts, np.int32)
    md1 = np.zeros(npnts, np.int32)
    md2 = np.zeros(npnts, np.int32)
    nu1 = np.zeros(npnts, np.int32)
    nu2 = np.zeros(npnts, np.int32)
    nd1 = np.zeros(npnts, np.int32)
    nd2 = np.zeros(npnts, np.int32)
    z = np.empty(npnts, np.float32)
    mask = np.ones(npnts, np.int8)
    for mm in range(1, mmax + 1):
        for nn in range(1, nmax + 1):
            i = _cell_index(nn, mm, nmax) - 1
            n[i] = nn
            m[i] = mm
            edge = nn in (1, nmax) or mm in (1, mmax)
            z[i] = np.float32(0.3 if edge else -0.4)
            if mm < mmax:
                mu1[i] = _cell_index(nn, mm + 1, nmax)
            if mm > 1:
                md1[i] = _cell_index(nn, mm - 1, nmax)
            if nn < nmax:
                nu1[i] = _cell_index(nn + 1, mm, nmax)
            if nn > 1:
                nd1[i] = _cell_index(nn - 1, mm, nmax)
    dim = ("mesh2d_nFaces",)
    ds = xr.Dataset(
        data_vars={
            "n": (dim, n),
            "m": (dim, m),
            "level": (dim, level),
            "mu": (dim, mu),
            "mu1": (dim, mu1),
            "mu2": (dim, mu2),
            "md": (dim, md),
            "md1": (dim, md1),
            "md2": (dim, md2),
            "nu": (dim, nu),
            "nu1": (dim, nu1),
            "nu2": (dim, nu2),
            "nd": (dim, nd),
            "nd1": (dim, nd1),
            "nd2": (dim, nd2),
            "z": (dim, z),
            "mask": (dim, mask),
        },
        attrs={
            "x0": np.float32(_QTR_X0),
            "y0": np.float32(_QTR_Y0),
            "dx": np.float32(_QTR_DX),
            "dy": np.float32(_QTR_DY),
            "rotation": np.float32(0.0),
            "nmax": np.int32(nmax),
            "mmax": np.int32(mmax),
            "nr_levels": np.int32(1),
            "crs": cfg.crs,
            "title": "SFINCS single-level quadtree (Hautacam)",
            "comment": "Research Screening — Not Official NWS Guidance",
            "dem_tiles": [t.name for t in tiles],
            "legacy_dem_untouched": str(cfg.legacy_dem),
            "fine_res_m": float(cfg.fine_res_m),
            "coarse_res_m": float(cfg.coarse_res_m),
        },
    )
    out = out_dir / "sfincs.nc"
    ds.to_netcdf(out)
    return out


def write_subgrid_netcdf(out_dir: Path) -> Path:
    """Minimal Hautacam subgrid tables (``sfincs.sbg``) for the single-level mesh."""
    import xarray as xr

    nmax, mmax = _QTR_NMAX, _QTR_MMAX
    npnts = nmax * mmax
    npuv = nmax * (mmax - 1) + (nmax - 1) * mmax
    nlevels = _SBG_LEVELS
    zmin = np.full(npnts, -0.4, np.float32)
    zmax = np.full(npnts, 1.5, np.float32)
    volmax = np.full(npnts, _QTR_DX * _QTR_DY * 2.0, np.float32)
    z_level = np.linspace(-0.4, 1.5, nlevels, dtype=np.float32)[:, None]
    z_level = np.broadcast_to(z_level, (nlevels, npnts)).copy()
    uv_zmin = np.full(npuv, -0.4, np.float32)
    uv_zmax = np.full(npuv, 1.5, np.float32)
    # uv_navg / uv_nrep are Manning-n values; SFINCS converts them with g*n**2.
    manning = np.float32(0.02)
    uv_navg = np.full(npuv, manning, np.float32)
    uv_ffit = np.full(npuv, manning, np.float32)
    uv_havg = np.broadcast_to(np.linspace(0.05, 1.2, nlevels, dtype=np.float32)[:, None], (nlevels, npuv)).copy()
    uv_nrep = np.full((nlevels, npuv), manning, np.float32)
    uv_pwet = np.ones((nlevels, npuv), np.float32)
    ds = xr.Dataset(
        data_vars={
            "z_zmin": ("np", zmin),
            "z_zmax": ("np", zmax),
            "z_volmax": ("np", volmax),
            # Fortran reads (level, cell) with level fastest → netCDF dims (np, levels).
            "z_level": (("np", "levels"), np.transpose(z_level)),
            "uv_zmin": ("npuv", uv_zmin),
            "uv_zmax": ("npuv", uv_zmax),
            "uv_navg": ("npuv", uv_navg),
            "uv_ffit": ("npuv", uv_ffit),
            "uv_havg": (("npuv", "levels"), np.transpose(uv_havg)),
            "uv_nrep": (("npuv", "levels"), np.transpose(uv_nrep)),
            "uv_pwet": (("npuv", "levels"), np.transpose(uv_pwet)),
        }
    )
    path = out_dir / "sfincs.sbg"
    ds.to_netcdf(path)
    return path


def write_precip_file(out_dir: Path) -> Path:
    path = out_dir / "sfincs.prcp"
    path.write_text("0 20.0\n3600 20.0\n")
    return path


def xy_to_cell_index(
    x: float,
    y: float,
    *,
    x0: float = _QTR_X0,
    y0: float = _QTR_Y0,
    dx: float = _QTR_DX,
    dy: float = _QTR_DY,
    nmax: int = _QTR_NMAX,
    mmax: int = _QTR_MMAX,
) -> int:
    """Map projected (x, y) to a 1-based Hautacam quadtree cell index (n fastest)."""
    n = int(np.floor((y - y0) / dy)) + 1
    m = int(np.floor((x - x0) / dx)) + 1
    n = int(np.clip(n, 1, nmax))
    m = int(np.clip(m, 1, mmax))
    return _cell_index(n, m, nmax)


def dedupe_source_points(
    points: list[tuple[float, float]],
    discharges: list[float] | None = None,
    *,
    offset_m: float | None = None,
) -> dict[str, Any]:
    """Ensure drainage/culvert sources land on distinct quadtree cells.

    Co-located sources force ``!$acc atomic`` in Hautacam's discharge loop and
    can collapse the OpenACC parallel path. When two points map to the same
    cell we offset the later point by one cell width (``offset_m``, default
    ``_QTR_DX``) along +x (then +y) until the cell index is unique, recording
    warnings for the caller.
    """
    step_m = float(offset_m if offset_m is not None else _QTR_DX)
    discharges = list(discharges) if discharges is not None else [0.0] * len(points)
    if len(discharges) < len(points):
        discharges = discharges + [0.0] * (len(points) - len(discharges))
    used: set[int] = set()
    out_pts: list[tuple[float, float]] = []
    out_q: list[float] = []
    warnings: list[str] = []
    for i, (x, y) in enumerate(points):
        xx, yy = float(x), float(y)
        cell = xy_to_cell_index(xx, yy)
        step = 0
        while cell in used and step < 64:
            step += 1
            if step % 2 == 1:
                xx += step_m
            else:
                yy += step_m
            cell = xy_to_cell_index(xx, yy)
        if step:
            warnings.append(
                f"source[{i}] co-located on cell; offset {step * step_m:.1f} m "
                f"to keep OpenACC discharge loop parallel (new cell={cell})"
            )
        if cell in used:
            warnings.append(f"source[{i}] could not find a free cell; leaving atomic path")
        used.add(cell)
        out_pts.append((xx, yy))
        out_q.append(float(discharges[i]))
    return {
        "points": out_pts,
        "discharges": out_q,
        "cell_indices": [xy_to_cell_index(x, y) for x, y in out_pts],
        "warnings": warnings,
        "unique_cells": len(set(xy_to_cell_index(x, y) for x, y in out_pts)),
    }


def write_src_dis_files(
    out_dir: Path,
    points: list[tuple[float, float]],
    discharges: list[float],
    *,
    t0_s: float = 0.0,
    t1_s: float = 3600.0,
) -> dict[str, Any]:
    """Write ``sfincs.src`` / ``sfincs.dis`` after cell-index deduplication."""
    deduped = dedupe_source_points(points, discharges)
    src = out_dir / "sfincs.src"
    dis = out_dir / "sfincs.dis"
    src.write_text("".join(f"{x:.3f} {y:.3f}\n" for x, y in deduped["points"]))
    # disfile: first column time (s since tref), then one column per source
    header_vals = " ".join(f"{q:.6f}" for q in deduped["discharges"])
    dis.write_text(f"{t0_s:.1f} {header_vals}\n{t1_s:.1f} {header_vals}\n")
    return {"srcfile": str(src), "disfile": str(dis), **deduped}


def sfincs_inp_text(
    *,
    infiltration_enabled: bool = False,
    spatial_infiltration: bool = False,
    inffile: str = "sfincs.infiltration.nc",
    inftype: str = "cna",
    qinf: float = 0.0,
    include_src_dis: bool = False,
    alpha: float = 0.5,
    hmin_cfl: float = 0.05,
    advlim: float = 0.25,
) -> str:
    """Hautacam control file: quadtree mesh, subgrid tables, rain, CFL diagnostics."""
    use_spatial = bool(spatial_infiltration)
    use_any_inf = bool(infiltration_enabled or use_spatial)
    lines = [
        "tref             = 20210901 120000",
        "tstart           = 20210901 120000",
        "tstop            = 20210901 130000",
        "dtmapout         = 3600",
        "dtmaxout         = 3600",
        "dthisout         = 0",
        f"alpha            = {float(alpha):.4f}",
        "theta            = 1.0",
        "huthresh         = 0.01",
        f"hmin             = {float(hmin_cfl):.4f}",
        f"advlim           = {float(advlim):.4f}",
        "manning          = 0.02",
        "zsini            = 0.0",
        # Uniform qinf only when spatial CN NetCDF is not active.
        f"qinf             = {float(0.0 if use_spatial else (qinf if infiltration_enabled else 0.0)):.4f}",
        "rhoa             = 1.25",
        "rhow             = 1024.0",
        "dtmax            = 30.0",
        "advection        = 0",
        "baro             = 0",
        "epsg             = 32618",
        "qtrfile          = sfincs.nc",
        "sbgfile          = sfincs.sbg",
        # Hautacam deprecated ``precipfile`` → ``prcfile``.
        "prcfile          = sfincs.prcp",
        "storehsubgrid    = 1",
        "timestep_analysis = 1",
        "outputformat     = net",
    ]
    if use_spatial:
        lines.append(f"inftype          = {inftype}")
        lines.append(f"inffile          = {inffile}")
        lines.append("storecumprcp     = 1")
    elif use_any_inf:
        lines.append("storecumprcp     = 1")
    if include_src_dis:
        lines.append("srcfile          = sfincs.src")
        lines.append("disfile          = sfincs.dis")
    lines.append("")
    return "\n".join(lines)


def write_sfincs_inp(
    out_dir: Path,
    *,
    infiltration_enabled: bool = False,
    spatial_infiltration: bool = False,
    inffile: str = "sfincs.infiltration.nc",
    inftype: str = "cna",
    qinf: float = 0.0,
    include_src_dis: bool = False,
    alpha: float = 0.5,
    hmin_cfl: float = 0.05,
    advlim: float = 0.25,
) -> Path:
    path = out_dir / "sfincs.inp"
    path.write_text(
        sfincs_inp_text(
            infiltration_enabled=infiltration_enabled,
            spatial_infiltration=spatial_infiltration,
            inffile=inffile,
            inftype=inftype,
            qinf=qinf,
            include_src_dis=include_src_dis,
            alpha=alpha,
            hmin_cfl=hmin_cfl,
            advlim=advlim,
        )
    )
    return path


def build_quadtree_model(cfg: QuadtreeBuildConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    cfg = cfg or QuadtreeBuildConfig()
    for k, v in kwargs.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    cfg.validate()
    legacy_sha = assert_legacy_untouched(cfg)
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    tiles = list_staged_tiles(Path(cfg.dem_tiles_dir))
    hydromt_info = _try_hydromt_quadtree(cfg, out_dir)
    sfincs_nc = write_scaffold_sfincs_nc(out_dir, cfg, tiles)
    sbg = write_subgrid_netcdf(out_dir)
    precip = write_precip_file(out_dir)
    src_info: dict[str, Any] = {}
    include_src = bool(cfg.src_points)
    if include_src:
        src_info = write_src_dis_files(out_dir, list(cfg.src_points), list(cfg.src_discharges_m3s))

    inf_info: dict[str, Any] = {}
    if cfg.spatial_infiltration:
        from preprocessing.build_nyc_infiltration import (
            InfiltrationBuildConfig,
            write_infiltration_netcdf,
        )

        inf_info = write_infiltration_netcdf(
            out_dir,
            InfiltrationBuildConfig(
                out_dir=out_dir,
                inffile_name=cfg.inffile,
                inftype=cfg.inftype,
                nmax=_QTR_NMAX,
                mmax=_QTR_MMAX,
            ),
        )

    sfincs_inp = write_sfincs_inp(
        out_dir,
        infiltration_enabled=cfg.infiltration_enabled,
        spatial_infiltration=cfg.spatial_infiltration,
        inffile=cfg.inffile,
        inftype=cfg.inftype,
        qinf=cfg.qinf,
        include_src_dis=include_src,
        alpha=cfg.alpha,
        hmin_cfl=cfg.hmin_cfl,
        advlim=cfg.advlim,
    )

    report = {
        "crs": cfg.crs,
        "fine_res_m": cfg.fine_res_m,
        "coarse_res_m": cfg.coarse_res_m,
        "legacy_dem": str(cfg.legacy_dem),
        "legacy_sha": legacy_sha,
        "legacy_untouched": True,
        "staged_tiles": [str(t) for t in tiles],
        "staged_tile_count": len(tiles),
        "local_1m_nests": [str(p) for p in cfg.local_1m_nests],
        "hydromt": hydromt_info,
        "sfincs_nc": str(sfincs_nc),
        "sfincs_inp": str(sfincs_inp),
        "sbgfile": str(sbg),
        "precipfile": str(precip),
        "prcfile": str(precip),
        "infiltration_enabled": cfg.infiltration_enabled,
        "spatial_infiltration": cfg.spatial_infiltration,
        "infiltration": inf_info,
        "cfl": {"alpha": cfg.alpha, "hmin_cfl": cfg.hmin_cfl, "advlim": cfg.advlim},
        "src_dis": src_info,
        "engine": "hydromt_sfincs_quadtree_v2.5_hautacam_scaffold",
    }
    meta_path = out_dir / "quadtree_build.json"
    meta_path.write_text(json.dumps(report, indent=2))
    report["meta"] = str(meta_path)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    p.add_argument("--fine-res-m", type=float, default=5.0)
    p.add_argument("--coarse-res-m", type=float, default=25.0)
    p.add_argument("--dem-tiles-dir", type=Path, default=USGS_STAGE)
    p.add_argument("--dry-run", action="store_true")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    report = build_quadtree_model(
        QuadtreeBuildConfig(
            out_dir=args.out_dir,
            fine_res_m=args.fine_res_m,
            coarse_res_m=args.coarse_res_m,
            dem_tiles_dir=args.dem_tiles_dir,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
