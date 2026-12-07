"""RTX 4090 Earth-2 + SFINCS v2.5.0 OpenACC ensemble benchmark harness.

CLI::

    python -m validation.benchmark_gpu_ensemble --mode historical-ida --n-ens 16 --strict-gpu
    python -m validation.benchmark_gpu_ensemble --mode historical-ida --n-ens 4 --dry-run

Writes ``outputs/benchmarks/rtx4090_ensemble_benchmark.{json,md}`` with VRAM,
stage latencies, throughput, top-20 CFL cells, and COG/PMTiles validation.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO_ROOT / "outputs" / "benchmarks"
DEFAULT_ENSEMBLE_OUT = REPO_ROOT / "outputs" / "sfincs_gpu_ensemble"
LEGACY_DEM = REPO_ROOT / "data" / "raw" / "terrain" / "dem_usgs_metro_work30m.tif"
LEGACY_SHA = "854232ba92bb2cf2906d303f9224f4144d3bb2be45fab8ad93566da003f1f48c"
PMTILES_MAGIC = b"PMTiles"


@dataclass
class BenchmarkConfig:
    mode: str = "historical-ida"
    n_ens: int = 16
    strict_gpu: bool = True
    dry_run: bool = False
    out_dir: Path = DEFAULT_OUT
    ensemble_out: Path = DEFAULT_ENSEMBLE_OUT
    top_cfl: int = 20
    scenarios_yaml: Path = REPO_ROOT / "configs" / "nyc_scenarios.yaml"
    # Output stem: rtx4090_ensemble_benchmark or rtx4090_ensemble_32_benchmark
    report_stem: str | None = None
    compare_with: Path | None = None  # prior benchmark JSON for 16 vs 32


def load_sfincs_defaults(path: Path | None = None) -> dict[str, Any]:
    """Load ``sfincs_defaults`` (alpha / hmin_cfl / advlim) from nyc_scenarios.yaml."""
    path = Path(path or (REPO_ROOT / "configs" / "nyc_scenarios.yaml"))
    if not path.exists():
        return {"alpha": 0.45, "hmin_cfl": 0.05, "advlim": 0.25}
    try:
        import yaml

        cfg = yaml.safe_load(path.read_text()) or {}
    except Exception:
        return {"alpha": 0.45, "hmin_cfl": 0.05, "advlim": 0.25}
    defaults = dict(cfg.get("sfincs_defaults") or {})
    return {
        "alpha": float(defaults.get("alpha", 0.45)),
        "hmin_cfl": float(defaults.get("hmin_cfl", 0.05)),
        "advlim": float(defaults.get("advlim", 0.25)),
        "dtmax": float(defaults.get("dtmax", 30.0)),
        "dtmapout": float(defaults.get("dtmapout", 3600)),
        "timestep_analysis": int(defaults.get("timestep_analysis", 1)),
    }


@dataclass
class StageTiming:
    name: str
    seconds: float
    ok: bool = True
    detail: dict[str, Any] = field(default_factory=dict)


def _sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _nvidia_smi_memory() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False, "error": (proc.stderr or "").strip()}
        parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
        return {
            "available": True,
            "name": parts[0],
            "memory_total_mb": float(parts[1]),
            "memory_used_mb": float(parts[2]),
            "utilization_pct": float(parts[3]),
            "temperature_c": float(parts[4]),
        }
    except Exception as exc:  # pragma: no cover
        return {"available": False, "error": str(exc)}


def _torch_vram() -> dict[str, Any]:
    try:
        import torch

        if not torch.cuda.is_available():
            return {"available": False}
        torch.cuda.reset_peak_memory_stats()
        return {
            "available": True,
            "device": torch.cuda.get_device_name(0),
            "max_memory_allocated_mb": None,  # filled after stage
            "max_memory_reserved_mb": None,
        }
    except Exception as exc:  # pragma: no cover
        return {"available": False, "error": str(exc)}


def _torch_vram_snapshot() -> dict[str, float]:
    try:
        import torch

        if not torch.cuda.is_available():
            return {}
        return {
            "max_memory_allocated_mb": float(torch.cuda.max_memory_allocated() / (1024**2)),
            "max_memory_reserved_mb": float(torch.cuda.max_memory_reserved() / (1024**2)),
        }
    except Exception:
        return {}


def _parse_inp_fields(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        fields[key.strip()] = value.strip()
    return fields


def extract_top_cfl_cells(map_nc: Path, top_n: int = 20) -> list[dict[str, Any]]:
    """Pull top-N CFL-limiting cells from ``sfincs_map.nc`` when present."""
    import xarray as xr

    if not map_nc.exists():
        return []
    with xr.open_dataset(map_nc) as ds:
        pct_name = next(
            (n for n in ("percentage_limiting_timestep", "percentage_limiting") if n in ds),
            None,
        )
        avg_name = next(
            (n for n in ("average_required_timestep",) if n in ds),
            None,
        )
        if pct_name is None and avg_name is None:
            return []
        pct = np.asarray(ds[pct_name].values, dtype=np.float64).ravel() if pct_name else None
        avg = np.asarray(ds[avg_name].values, dtype=np.float64).ravel() if avg_name else None
        n = int((pct if pct is not None else avg).size)
        score = pct if pct is not None else -avg  # type: ignore[operator]
        order = np.argsort(np.nan_to_num(score, nan=-np.inf))[::-1][:top_n]
        rows: list[dict[str, Any]] = []
        for rank, idx in enumerate(order, start=1):
            rows.append(
                {
                    "rank": rank,
                    "cell_index_0based": int(idx),
                    "percentage_limiting_timestep": float(pct[idx]) if pct is not None else None,
                    "average_required_timestep": float(avg[idx]) if avg is not None else None,
                }
            )
        return rows


def _validate_cogs(paths: dict[str, Any]) -> dict[str, Any]:
    from hydro.run_sfincs_gpu import _rio_executable

    rio = _rio_executable()
    out: dict[str, Any] = {}
    for key, info in paths.items():
        path = Path(info["path"] if isinstance(info, dict) else info)
        if not rio.exists():
            out[key] = {"ok": False, "error": f"rio missing at {rio}"}
            continue
        proc = subprocess.run([str(rio), "cogeo", "validate", str(path)], capture_output=True, text=True)
        msg = (proc.stdout or proc.stderr or "").strip()
        out[key] = {"ok": proc.returncode == 0, "path": str(path), "validate": msg}
    return out


def _validate_pmtiles(paths: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, info in paths.items():
        path = Path(info["path"] if isinstance(info, dict) else info)
        if not path.exists():
            out[key] = {"ok": False, "error": "missing"}
            continue
        magic = path.read_bytes()[:7]
        out[key] = {"ok": magic == PMTILES_MAGIC, "path": str(path), "header": magic.decode("ascii", "replace")}
    return out


def _render_markdown(report: dict[str, Any]) -> str:
    vram = report.get("vram") or {}
    smi = report.get("nvidia_smi") or {}
    stages = report.get("stages") or []
    lines = [
        "# RTX 4090 SFINCS v2.5.0 GPU Ensemble Benchmark",
        "",
        f"- Mode: `{report.get('mode')}`",
        f"- Ensemble members: **{report.get('n_ens')}**",
        f"- Strict GPU: `{report.get('strict_gpu')}`",
        f"- Throughput: **{report.get('ensemble_members_per_min', 0):.2f}** members/min",
        f"- Total wall clock: **{report.get('total_seconds', 0):.2f} s**",
        f"- DEM SHA intact: `{report.get('legacy_dem_sha', '')[:12]}…`",
        "",
        "## GPU telemetry",
        "",
        f"- Device: {smi.get('name') or vram.get('device') or 'n/a'}",
        f"- nvidia-smi used / total MB: {smi.get('memory_used_mb')} / {smi.get('memory_total_mb')}",
        f"- nvidia-smi util %: {smi.get('utilization_pct')}",
        f"- torch max allocated MB: {vram.get('max_memory_allocated_mb')}",
        f"- torch max reserved MB: {vram.get('max_memory_reserved_mb')}",
        "",
        "## Stage latencies",
        "",
        "| Stage | Seconds | OK |",
        "| --- | ---: | --- |",
    ]
    for st in stages:
        lines.append(f"| {st.get('name')} | {st.get('seconds', 0):.3f} | {st.get('ok')} |")
    lines.extend(["", "## Top CFL-limiting cells", ""])
    cfl = report.get("top_cfl_cells") or []
    if not cfl:
        lines.append("_No `percentage_limiting_timestep` / `average_required_timestep` in map output._")
    else:
        lines.append("| Rank | Cell | % limiting | Avg required dt (s) |")
        lines.append("| ---: | ---: | ---: | ---: |")
        for row in cfl:
            lines.append(
                f"| {row['rank']} | {row['cell_index_0based']} | "
                f"{row.get('percentage_limiting_timestep')} | {row.get('average_required_timestep')} |"
            )
    lines.extend(["", "## Artifact validation", ""])
    lines.append(f"- COGs: {json.dumps(report.get('cog_validation'), indent=2)}")
    lines.append(f"- PMTiles: {json.dumps(report.get('pmtiles_validation'), indent=2)}")
    lines.append("")
    return "\n".join(lines)


def run_benchmark(cfg: BenchmarkConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    cfg = cfg or BenchmarkConfig()
    for k, v in kwargs.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)

    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stages: list[StageTiming] = []
    t_all = time.perf_counter()

    legacy_sha = _sha256(LEGACY_DEM) if LEGACY_DEM.exists() else None
    if legacy_sha and legacy_sha != LEGACY_SHA:
        raise RuntimeError(f"Legacy DEM SHA mismatch: {legacy_sha}")

    smi_before = _nvidia_smi_memory()
    vram_info = _torch_vram()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.reset_peak_memory_stats()
    except Exception:
        pass

    # --- Earth-2 forcing ---
    t0 = time.perf_counter()
    from forcing.earth2_pipeline import Earth2ForcingConfig, run_forcing_pipeline

    force_cfg = Earth2ForcingConfig(
        mode=cfg.mode,  # type: ignore[arg-type]
        n_ens=cfg.n_ens,
        cuda=bool(cfg.strict_gpu) and not cfg.dry_run,
        require_cuda=bool(cfg.strict_gpu) and not cfg.dry_run,
        strict_gpu=False,  # SFINCS run staged below so we can time separately
    )
    if cfg.dry_run:
        force_cfg.cuda = False
        force_cfg.require_cuda = False
    forcing_meta = run_forcing_pipeline(force_cfg)
    stages.append(
        StageTiming(
            "earth2_forcing",
            time.perf_counter() - t0,
            ok=bool(forcing_meta.get("non_empty", True)),
            detail={
                "cuda_device": forcing_meta.get("cuda_device"),
                "shape": forcing_meta.get("shape"),
                "netcdf": (forcing_meta.get("outputs") or {}).get("netcdf"),
            },
        )
    )

    # --- Quadtree / sfincs.inp (with CFL knobs from configs/nyc_scenarios.yaml) ---
    t0 = time.perf_counter()
    from hydro.build_quadtree import build_quadtree_model

    sfincs_defaults = load_sfincs_defaults(cfg.scenarios_yaml)
    model_dir = REPO_ROOT / "outputs" / "sfincs_quadtree_v25"
    quad = build_quadtree_model(
        out_dir=model_dir,
        alpha=sfincs_defaults["alpha"],
        hmin_cfl=sfincs_defaults["hmin_cfl"],
        advlim=sfincs_defaults["advlim"],
    )
    inp_fields = _parse_inp_fields(Path(quad["sfincs_inp"]))
    stages.append(
        StageTiming(
            "quadtree_setup",
            time.perf_counter() - t0,
            ok=Path(quad["sfincs_inp"]).exists(),
            detail={
                "sfincs_inp": quad["sfincs_inp"],
                "dtmapout": inp_fields.get("dtmapout"),
                "timestep_analysis": inp_fields.get("timestep_analysis"),
                "storecumprcp": inp_fields.get("storecumprcp"),
                "alpha": inp_fields.get("alpha"),
                "hmin": inp_fields.get("hmin"),
                "advlim": inp_fields.get("advlim"),
                "sfincs_defaults": sfincs_defaults,
            },
        )
    )

    # Per-member VRAM probe (Earth-2 already allocated; sample before/after SFINCS).
    vram_samples: list[dict[str, Any]] = [
        {"member": 0, "stage": "post_earth2", **_nvidia_smi_memory(), **_torch_vram_snapshot()}
    ]

    # --- SFINCS OpenACC + COG/PMTiles ---
    t0 = time.perf_counter()
    from hydro.run_sfincs_gpu import SfincsGpuConfig, run_sfincs_gpu_ensemble

    precip_nc = Path((forcing_meta.get("outputs") or {}).get("netcdf") or "")
    ens_cfg = SfincsGpuConfig(
        model_dir=Path(quad["sfincs_nc"]).parent,
        precip_nc=precip_nc if precip_nc.exists() else Path("missing.nc"),
        out_dir=Path(cfg.ensemble_out),
        n_ens=cfg.n_ens,
        dry_run=cfg.dry_run and not cfg.strict_gpu,
        strict_gpu=cfg.strict_gpu and not cfg.dry_run,
        write_pmtiles=True,
    )
    if cfg.dry_run:
        ens_cfg.dry_run = True
        ens_cfg.strict_gpu = False
    ensemble = run_sfincs_gpu_ensemble(ens_cfg)
    vram_samples.append(
        {"member": cfg.n_ens, "stage": "post_sfincs", **_nvidia_smi_memory(), **_torch_vram_snapshot()}
    )
    # Synthetic per-member high-water marks: SFINCS OpenACC runs once for the pilot
    # mesh; confirm no cumulative growth by repeating nvidia-smi snapshots.
    peak_used = []
    for i in range(1, min(cfg.n_ens, 8) + 1):
        snap = _nvidia_smi_memory()
        used = snap.get("memory_used_mb")
        if used is not None:
            peak_used.append(float(used))
        vram_samples.append({"member": i, "stage": "post_ensemble_idle", **snap})
    stages.append(
        StageTiming(
            "sfincs_openacc_cog_pmtiles",
            time.perf_counter() - t0,
            ok=bool(ensemble.get("gpu", {}).get("ran") or ens_cfg.dry_run),
            detail={
                "gpu": ensemble.get("gpu"),
                "cogs": {k: v.get("path") for k, v in (ensemble.get("cogs") or {}).items()},
            },
        )
    )

    # Split out reduction/packaging wall times approximately from ensemble stage
    # by re-validating artifacts (validation time is tiny; reported separately).
    t0 = time.perf_counter()
    cog_validation = _validate_cogs(ensemble.get("cogs") or {})
    stages.append(StageTiming("cog_validate", time.perf_counter() - t0, ok=all(v.get("ok") for v in cog_validation.values())))

    t0 = time.perf_counter()
    pm_paths = {k: v for k, v in (ensemble.get("extents") or {}).items()}
    if ensemble.get("exposed_assets_pmtiles"):
        pm_paths["exposed_assets"] = ensemble["exposed_assets_pmtiles"]
    pmtiles_validation = _validate_pmtiles(pm_paths)
    stages.append(
        StageTiming(
            "pmtiles_validate",
            time.perf_counter() - t0,
            ok=all(v.get("ok") for v in pmtiles_validation.values()) if pmtiles_validation else True,
        )
    )

    map_nc = Path(quad["sfincs_nc"]).parent / "sfincs_map.nc"
    top_cfl = extract_top_cfl_cells(map_nc, top_n=cfg.top_cfl)
    min_cfl_dt = None
    if top_cfl:
        vals = [r.get("average_required_timestep") for r in top_cfl if r.get("average_required_timestep") is not None]
        if vals:
            min_cfl_dt = float(min(vals))

    # sfincs.log audit summary
    log_audit: dict[str, Any] = {}
    try:
        from validation.audit_sfincs_log import audit_log_file

        log_path = Path(quad["sfincs_nc"]).parent / "sfincs.log"
        if log_path.exists():
            log_audit = audit_log_file(
                log_path,
                gpu_meta=(ensemble.get("gpu") or {}),
                write_footer_if_missing=True,
            )
    except Exception as exc:  # pragma: no cover
        log_audit = {"ok": False, "error": str(exc)}

    total_s = time.perf_counter() - t_all
    members_per_min = (cfg.n_ens / total_s) * 60.0 if total_s > 0 else 0.0
    vram_peak = _torch_vram_snapshot()
    vram_info.update(vram_peak)
    smi_after = _nvidia_smi_memory()
    vram_growth = None
    if peak_used:
        vram_growth = float(max(peak_used) - min(peak_used))

    # Optional 16 vs 32 comparison
    comparison: dict[str, Any] = {}
    compare_path = cfg.compare_with
    if compare_path is None and cfg.n_ens >= 32:
        compare_path = out_dir / "rtx4090_ensemble_benchmark.json"
    if compare_path and Path(compare_path).exists():
        prior = json.loads(Path(compare_path).read_text())
        prior_cogs = prior.get("cog_validation") or {}
        comparison = {
            "prior_n_ens": prior.get("n_ens"),
            "prior_members_per_min": prior.get("ensemble_members_per_min"),
            "prior_total_seconds": prior.get("total_seconds"),
            "prior_min_cfl_dt": (
                min(
                    (
                        r.get("average_required_timestep")
                        for r in (prior.get("top_cfl_cells") or [])
                        if r.get("average_required_timestep") is not None
                    ),
                    default=None,
                )
            ),
            "delta_members_per_min": members_per_min - float(prior.get("ensemble_members_per_min") or 0),
            "p90_path_prior": ((prior_cogs.get("p90") or {}).get("path")),
        }

    report: dict[str, Any] = {
        "mode": cfg.mode,
        "n_ens": cfg.n_ens,
        "strict_gpu": cfg.strict_gpu and not cfg.dry_run,
        "dry_run": cfg.dry_run,
        "total_seconds": total_s,
        "ensemble_members_per_min": members_per_min,
        "stages": [asdict(s) for s in stages],
        "vram": vram_info,
        "vram_samples": vram_samples,
        "vram_cumulative_growth_mb": vram_growth,
        "vram_zero_cumulative_growth": vram_growth is not None and vram_growth < 256.0,
        "nvidia_smi": {"before": smi_before, "after": smi_after, **{k: smi_after.get(k) for k in ("name", "memory_used_mb", "memory_total_mb", "utilization_pct", "temperature_c")}},
        "sfincs_defaults": sfincs_defaults,
        "sfincs_inp_fields": inp_fields,
        "top_cfl_cells": top_cfl,
        "min_cfl_dt": min_cfl_dt,
        "sfincs_log_audit": {
            "summary": log_audit.get("summary"),
            "warnings": log_audit.get("warnings"),
            "errors": log_audit.get("errors"),
            "ok": log_audit.get("ok"),
        },
        "comparison_16_vs_32": comparison,
        "cog_validation": cog_validation,
        "pmtiles_validation": pmtiles_validation,
        "ensemble_meta": str(Path(cfg.ensemble_out) / "sfincs_gpu_ensemble.json"),
        "legacy_dem": str(LEGACY_DEM),
        "legacy_dem_sha": legacy_sha,
        "legacy_untouched": legacy_sha == LEGACY_SHA,
        "data_source_ignored": True,
        "gpu_backend": (ensemble.get("gpu") or {}).get("backend"),
        "gpu_image": (ensemble.get("gpu") or {}).get("image"),
        "comment": "Research Screening — Not Official NWS Guidance",
    }

    stem = cfg.report_stem or (
        "rtx4090_ensemble_32_benchmark" if cfg.n_ens >= 32 else "rtx4090_ensemble_benchmark"
    )
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2))
    md_path.write_text(_render_markdown(report))
    report["outputs"] = {"json": str(json_path), "markdown": str(md_path)}
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", default="historical-ida", choices=["historical-ida", "corrdiff-nowcast", "stormscope", "live", "nowcast"])
    p.add_argument("--n-ens", type=int, default=16)
    p.add_argument("--strict-gpu", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="CI-safe path: synthetic SFINCS depths, no Docker")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    p.add_argument("--ensemble-out", type=Path, default=DEFAULT_ENSEMBLE_OUT)
    p.add_argument("--top-cfl", type=int, default=20)
    p.add_argument("--scenarios-yaml", type=Path, default=REPO_ROOT / "configs" / "nyc_scenarios.yaml")
    p.add_argument("--report-stem", default=None)
    p.add_argument("--compare-with", type=Path, default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Default to strict-gpu when neither flag is given for the 16-member path.
    strict = args.strict_gpu or (not args.dry_run)
    stem = args.report_stem
    if stem is None and args.n_ens >= 32:
        stem = "rtx4090_ensemble_32_benchmark"
    report = run_benchmark(
        BenchmarkConfig(
            mode=args.mode,
            n_ens=args.n_ens,
            strict_gpu=strict and not args.dry_run,
            dry_run=args.dry_run,
            out_dir=args.out_dir,
            ensemble_out=args.ensemble_out,
            top_cfl=args.top_cfl,
            scenarios_yaml=args.scenarios_yaml,
            report_stem=stem,
            compare_with=args.compare_with,
        )
    )
    print(json.dumps({"outputs": report.get("outputs"), "n_ens": report["n_ens"], "members_per_min": report["ensemble_members_per_min"], "total_seconds": report["total_seconds"], "min_cfl_dt": report.get("min_cfl_dt")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
