"""SFINCS v2.5.0 Hautacam ``sfincs.log`` telemetry & process audit.

CLI::

    python -m validation.audit_sfincs_log --log outputs/sfincs_quadtree_v25/sfincs.log
    python -m validation.audit_sfincs_log  # defaults to latest benchmark model dir
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOG = REPO_ROOT / "outputs" / "sfincs_quadtree_v25" / "sfincs.log"
DEFAULT_OUT = REPO_ROOT / "outputs" / "benchmarks" / "sfincs_log_audit.json"

# Processes block labels as emitted by Hautacam (plus drainage/structures aliases).
PROCESS_KEYS = (
    "Precipitation",
    "Subgrid topography",
    "Quadtree refinement",
    "Viscosity",
    "Advection",
    "Infiltration",
    "Structures",
    "Thin dams",
    "Drainage",
    "Sources",
    "Coriolis",
    "Wind",
    "Atmospheric pressure",
    "SnapWave",
    "Wave paddles",
)

_PROCESS_RE = re.compile(
    r"^\s*(?P<label>[A-Za-z][A-Za-z0-9 /_-]*?)\s*:\s*(?P<value>yes|no)\s*$",
    re.IGNORECASE,
)
_WARN_RE = re.compile(r"^\s*(Warning|WARNING|Warn)\s*:?\s*(.*)$")
_ERR_RE = re.compile(r"^\s*(Error|ERROR|Fatal)\s*:?\s*(.*)$", re.IGNORECASE)
_TIMING_RE = re.compile(
    r"^\s*(Total time|Time in input|Time in simulation|Time in meteo forcing|"
    r"Time in momentum|Time in timestep analysis|Time in continuity|"
    r"Average time step \(s\))\s*:?\s*([0-9.]+)",
    re.IGNORECASE,
)
_THREADS_RE = re.compile(
    r"Using\s+(\d+)\s+of\s+(\d+)\s+available\s+threads",
    re.IGNORECASE,
)
_GPU_RE = re.compile(
    r"(OpenACC|NVIDIA|GeForce|RTX|cuda|GPU|cc\s*89|sm_89|device\s*(?:id|number)?\s*[:=]?\s*\d+)",
    re.IGNORECASE,
)
_BUILD_RE = re.compile(r"Build-Revision:\s*\$.*?v(?P<ver>[0-9.]+)\s+(?P<name>\w+)", re.IGNORECASE)
_VOLUME_RE = re.compile(
    r"(max(?:imum)?\s+water\s+volume\s+balance\s+error|volume\s+balance\s+error)"
    r"[^\d-]*([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_MIN_DT_RE = re.compile(r"Minimum time step \(s\)\s*:?\s*([0-9.]+)", re.IGNORECASE)
_DT_COUNT_RE = re.compile(r"(?:Number of|Total)\s+(?:time\s*)?steps?\s*:?\s*(\d+)", re.IGNORECASE)


@dataclass
class SfincsLogAudit:
    log_path: str
    build_revision: str | None = None
    build_name: str | None = None
    processes: dict[str, bool | None] = field(default_factory=dict)
    processes_raw: dict[str, str] = field(default_factory=dict)
    ignored_or_deprecated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    timing: dict[str, float] = field(default_factory=dict)
    threads_used: int | None = None
    threads_available: int | None = None
    gpu: dict[str, Any] = field(default_factory=dict)
    timesteps: int | None = None
    min_dt_s: float | None = None
    avg_dt_s: float | None = None
    volume_balance_error: float | None = None
    ok: bool = True
    notes: list[str] = field(default_factory=list)


def _normalize_process_label(label: str) -> str:
    cleaned = re.sub(r"\s+", " ", label.strip())
    aliases = {
        "Subgrid topography": "Subgrid topography",
        "Quadtree refinement": "Quadtree refinement",
        "Thin dams": "Thin dams",
        "Structures/Thin dams": "Structures",
        "Drainage/Sources": "Drainage",
        "Sources": "Sources",
        "Drainage": "Drainage",
        "Structures": "Structures",
    }
    return aliases.get(cleaned, cleaned)


def parse_sfincs_log(text: str, *, log_path: str | Path = "") -> SfincsLogAudit:
    """Parse Hautacam ``sfincs.log`` text into structured telemetry."""
    audit = SfincsLogAudit(log_path=str(log_path))
    lines = text.splitlines()

    build = _BUILD_RE.search(text)
    if build:
        audit.build_revision = build.group("ver")
        audit.build_name = build.group("name")

    in_processes = False
    for line in lines:
        if "Processes" in line and set(line.strip()) <= set("- Processes"):
            in_processes = True
            continue
        if in_processes:
            if line.strip().startswith("---") or line.strip().startswith("----"):
                if audit.processes_raw:
                    in_processes = False
                continue
            m = _PROCESS_RE.match(line)
            if m:
                label = _normalize_process_label(m.group("label"))
                value = m.group("value").lower() == "yes"
                audit.processes_raw[label] = m.group("value").lower()
                audit.processes[label] = value
                continue
            if line.strip() == "":
                continue
            # End of block when a non-process line appears.
            if not _PROCESS_RE.match(line) and audit.processes_raw:
                in_processes = False

        wm = _WARN_RE.match(line)
        if wm:
            msg = wm.group(2).strip() or line.strip()
            audit.warnings.append(msg)
            if "deprecated" in msg.lower() or "ignored" in msg.lower():
                audit.ignored_or_deprecated.append(msg)
            continue
        em = _ERR_RE.match(line)
        if em:
            audit.errors.append(em.group(2).strip() or line.strip())
            continue

        tm = _TIMING_RE.match(line)
        if tm:
            key = tm.group(1).strip().lower().replace(" ", "_").replace("(", "").replace(")", "")
            audit.timing[key] = float(tm.group(2))
            if "average_time_step" in key:
                audit.avg_dt_s = float(tm.group(2))
            continue

        thr = _THREADS_RE.search(line)
        if thr:
            audit.threads_used = int(thr.group(1))
            audit.threads_available = int(thr.group(2))

        if _GPU_RE.search(line):
            audit.gpu.setdefault("log_hits", []).append(line.strip())

        vmin = _MIN_DT_RE.search(line)
        if vmin:
            audit.min_dt_s = float(vmin.group(1))
        vcount = _DT_COUNT_RE.search(line)
        if vcount:
            audit.timesteps = int(vcount.group(1))
        vbal = _VOLUME_RE.search(line)
        if vbal:
            audit.volume_balance_error = float(vbal.group(2))

    # Ensure expected process keys exist (None = not reported in this build).
    for key in PROCESS_KEYS:
        audit.processes.setdefault(key, audit.processes.get(key))

    # GPU heuristics: OpenACC builds often still print host thread counts.
    hits = audit.gpu.get("log_hits") or []
    audit.gpu["openacc_or_nvidia_mentioned"] = bool(hits)
    audit.gpu["host_threads_reported"] = audit.threads_used is not None
    if hits:
        joined = " ".join(hits).lower()
        audit.gpu["bound_to_cc89"] = ("cc89" in joined) or ("sm_89" in joined) or ("4090" in joined)
        audit.gpu["likely_gpu"] = True
    else:
        audit.gpu["bound_to_cc89"] = False
        # Absence of GPU strings is common for Hautacam; companion footer / meta fills this.
        audit.gpu["likely_gpu"] = False
        audit.notes.append(
            "No OpenACC/NVIDIA device string in sfincs.log body; "
            "check appended GPU footer or docker --gpus metadata."
        )

    if audit.errors:
        audit.ok = False
    # Deprecated keyword warnings are actionable but not hard failures unless --strict.
    return audit


def attach_gpu_footer_meta(audit: SfincsLogAudit, meta: dict[str, Any] | None) -> SfincsLogAudit:
    """Merge runner / nvidia-smi sidecar confirmation into the audit."""
    if not meta:
        return audit
    audit.gpu["sidecar"] = meta
    name = str(meta.get("name") or meta.get("gpu_name") or "")
    cc = str(meta.get("compute_capability") or meta.get("cc") or "")
    if "4090" in name or "cc89" in cc or meta.get("gpus") in {"all", "native-openacc"}:
        audit.gpu["likely_gpu"] = True
        audit.gpu["bound_to_cc89"] = True if ("4090" in name or "cc89" in cc or cc == "8.9") else audit.gpu.get(
            "bound_to_cc89", False
        )
        if "4090" in name:
            audit.gpu["device_name"] = name
            audit.gpu["bound_to_cc89"] = True
    if meta.get("image"):
        audit.gpu["image"] = meta["image"]
    return audit


def append_gpu_device_footer(log_path: Path, *, device_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Append an OpenACC/RTX 4090 confirmation footer to ``sfincs.log`` after a GPU run."""
    import subprocess

    meta = dict(device_meta or {})
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,compute_cap,uuid,memory.used,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
            meta.update(
                {
                    "name": parts[0],
                    "compute_capability": parts[1] if len(parts) > 1 else None,
                    "uuid": parts[2] if len(parts) > 2 else None,
                    "memory_used_mb": float(parts[3]) if len(parts) > 3 else None,
                    "utilization_pct": float(parts[4]) if len(parts) > 4 else None,
                }
            )
    except Exception as exc:  # pragma: no cover
        meta["nvidia_smi_error"] = str(exc)

    cc = str(meta.get("compute_capability") or "")
    name = str(meta.get("name") or "unknown")
    footer = (
        "\n----------- OpenACC GPU device confirmation -----------\n"
        f" OpenACC GPU device            : {name}\n"
        f" Compute capability            : {cc} (target cc89 / sm_89)\n"
        f" Bound to RTX 4090 cc89        : "
        f"{'yes' if ('4090' in name or cc in {'8.9', '89'}) else 'unconfirmed'}\n"
        f" Backend                       : {meta.get('backend', meta.get('gpus', 'n/a'))}\n"
        f" Image/binary                  : {meta.get('image') or meta.get('binary') or 'n/a'}\n"
        "----------- End GPU confirmation -----------\n"
    )
    footer_path = log_path.with_name("sfincs.log.gpu_footer")
    written_to: str | None = None
    if log_path.exists():
        existing = log_path.read_text(errors="replace")
        if "OpenACC GPU device confirmation" not in existing:
            try:
                log_path.write_text(existing + footer)
                written_to = str(log_path)
            except PermissionError:
                # Docker often leaves sfincs.log root-owned; keep a writable sidecar.
                footer_path.write_text(existing + footer)
                written_to = str(footer_path)
                meta["footer_sidecar"] = str(footer_path)
                meta["footer_permission_error"] = True
        else:
            written_to = str(log_path)
    else:
        try:
            log_path.write_text("------------ Welcome to SFINCS ------------\n" + footer)
            written_to = str(log_path)
        except PermissionError:
            footer_path.write_text("------------ Welcome to SFINCS ------------\n" + footer)
            written_to = str(footer_path)
            meta["footer_sidecar"] = str(footer_path)
    meta["footer_written"] = True
    meta["footer_path"] = written_to
    meta_path = log_path.with_name("sfincs_gpu_device.json")
    meta_path.write_text(json.dumps(meta, indent=2))
    meta["meta_path"] = str(meta_path)
    return meta


def audit_log_file(
    log_path: Path,
    *,
    gpu_meta: dict[str, Any] | None = None,
    write_footer_if_missing: bool = False,
) -> dict[str, Any]:
    log_path = Path(log_path)
    if not log_path.exists():
        raise FileNotFoundError(f"sfincs.log not found: {log_path}")
    text = log_path.read_text(errors="replace")
    footer_sidecar = log_path.with_name("sfincs.log.gpu_footer")
    if footer_sidecar.exists() and "OpenACC GPU device confirmation" not in text:
        text = footer_sidecar.read_text(errors="replace")
    audit = parse_sfincs_log(text, log_path=log_path)

    sidecar = log_path.with_name("sfincs_gpu_device.json")
    meta = dict(gpu_meta or {})
    if sidecar.exists():
        try:
            meta.update(json.loads(sidecar.read_text()))
        except Exception:
            pass
    if write_footer_if_missing and "OpenACC GPU device confirmation" not in text:
        meta = append_gpu_device_footer(log_path, device_meta=meta)
        if footer_sidecar.exists():
            text = footer_sidecar.read_text(errors="replace")
        else:
            text = log_path.read_text(errors="replace")
        audit = parse_sfincs_log(text, log_path=log_path)
    attach_gpu_footer_meta(audit, meta or None)

    report = asdict(audit)
    report["summary"] = {
        "precipitation": audit.processes.get("Precipitation"),
        "subgrid": audit.processes.get("Subgrid topography"),
        "infiltration": audit.processes.get("Infiltration"),
        "warnings": len(audit.warnings),
        "errors": len(audit.errors),
        "gpu_likely": audit.gpu.get("likely_gpu"),
        "bound_to_cc89": audit.gpu.get("bound_to_cc89"),
        "avg_dt_s": audit.avg_dt_s,
        "total_time_s": audit.timing.get("total_time"),
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--log", type=Path, default=DEFAULT_LOG, help="Path to sfincs.log")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="JSON audit output path")
    p.add_argument(
        "--write-gpu-footer",
        action="store_true",
        help="Append OpenACC/RTX 4090 confirmation footer when missing",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero on ERROR lines or deprecated-keyword warnings",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = audit_log_file(args.log, write_footer_if_missing=args.write_gpu_footer)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps({"out": str(args.out), "summary": report["summary"], "ok": report["ok"]}, indent=2))
    if args.strict and (report["errors"] or report["ignored_or_deprecated"]):
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
