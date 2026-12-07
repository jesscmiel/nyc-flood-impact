"""Hybrid Mac ↔ Alienware job router.

Lightweight FastAPI worker intended to run on the Alienware GPU workstation
(``100.99.103.37:8765`` over Tailscale) plus a matching client that falls back
to local Mac CPU execution when the workstation is unreachable.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .backend import get_compute_context

DEFAULT_ALIENWARE_HOST = "100.99.103.37"
DEFAULT_ALIENWARE_PORT = 8765
REACHABILITY_TIMEOUT_S = 1.5

JobKind = Literal["export", "validation", "infiltration", "susceptibility", "ping"]


class JobRequest(BaseModel):
    kind: JobKind
    payload: dict[str, Any] = Field(default_factory=dict)
    scenario: str | None = None
    force_local: bool = False


class JobResult(BaseModel):
    ok: bool
    kind: JobKind
    executed_on: Literal["alienware", "local"]
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    elapsed_s: float = 0.0


def _nvidia_smi_telemetry() -> dict[str, Any]:
    """Best-effort GPU telemetry via ``nvidia-smi``."""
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
            return {"available": False, "error": (proc.stderr or "nvidia-smi failed").strip()}
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            return {"available": False, "raw": line}
        return {
            "available": True,
            "name": parts[0],
            "memory_total_mb": float(parts[1]),
            "memory_used_mb": float(parts[2]),
            "utilization_pct": float(parts[3]),
            "temperature_c": float(parts[4]),
        }
    except FileNotFoundError:
        return {"available": False, "error": "nvidia-smi not found"}
    except Exception as exc:  # pragma: no cover
        return {"available": False, "error": str(exc)}


def _disk_space(path: str | Path = ".") -> dict[str, float]:
    usage = shutil.disk_usage(path)
    return {
        "total_gb": round(usage.total / (1024**3), 2),
        "used_gb": round(usage.used / (1024**3), 2),
        "free_gb": round(usage.free / (1024**3), 2),
    }


def build_health_payload() -> dict[str, Any]:
    ctx = get_compute_context(refresh=True)
    return {
        "status": "ok",
        "host": socket.gethostname(),
        "compute_mode": ctx.mode,
        "cuda_flags": ctx.flags,
        "gpu": _nvidia_smi_telemetry(),
        "disk": _disk_space(Path.cwd()),
        "ts": time.time(),
    }


def _run_export_job(payload: dict[str, Any]) -> dict[str, Any]:
    from export.cloud_native_export import export_cloud_native

    map_path = Path(payload["map"])
    dem_path = Path(payload["dem"])
    out_dir = Path(payload["out_dir"])
    scenario = str(payload.get("scenario", "remote"))
    return export_cloud_native(
        map_path,
        dem_path,
        out_dir,
        scenario=scenario,
        compression=str(payload.get("compression", "deflate")),
        downscale_mode=str(payload.get("downscale_mode", "zsmax_minus_dem")),
        remove_disconnected_flooding=bool(payload.get("remove_disconnected_flooding", True)),
        min_connected_area_m2=float(payload.get("min_connected_area_m2", 500.0)),
    )


def _run_validation_job(payload: dict[str, Any]) -> dict[str, Any]:
    from validation.compare_runs import compare_runs, write_validation_outputs

    cpu = Path(payload["cpu"])
    gpu = Path(payload["gpu"])
    out_dir = Path(payload.get("out_dir", "outputs/validation"))
    report = compare_runs(cpu, gpu)
    write_validation_outputs(report, out_dir, cpu_path=cpu, gpu_path=gpu)
    return report


def _run_infiltration_job(payload: dict[str, Any]) -> dict[str, Any]:
    from preprocessing.build_nyc_infiltration import build_infiltration_grids

    dem = Path(payload["dem"])
    gi = Path(payload.get("gi", "data/static/nyc_dep_green_infrastructure.gpkg"))
    out_baseline = Path(payload.get("out_baseline", "data/static/nyc_infiltration_baseline_cn.nc"))
    out_gi = Path(payload.get("out_gi", "data/static/nyc_infiltration_gi_cn.nc"))
    amc = str(payload.get("amc", "AMC_II"))
    return build_infiltration_grids(
        dem_path=dem,
        gi_path=gi,
        out_baseline=out_baseline,
        out_gi=out_gi,
        amc=amc,
        gi_storage_mm=float(payload.get("gi_storage_mm", 12.0)),
    )

def execute_job(kind: JobKind, payload: dict[str, Any]) -> dict[str, Any]:
    if kind == "ping":
        return {"pong": True, **build_health_payload()}
    if kind == "export":
        return _run_export_job(payload)
    if kind == "validation":
        return _run_validation_job(payload)
    if kind == "infiltration":
        return _run_infiltration_job(payload)
    if kind == "susceptibility":
        from impact.nyc_susceptibility import run_susceptibility

        return run_susceptibility(
            Path(payload["config"]),
            str(payload["scenario"]),
            Path(payload["hmax_cog"]),
            Path(payload["out_dir"]),
        )
    raise ValueError(f"Unknown job kind: {kind}")


def create_app() -> FastAPI:
    """Build the Alienware FastAPI worker application."""
    app = FastAPI(
        title="NYC Flood Impact — Alienware GPU Worker",
        version="0.1.0",
        description="Remote SFINCS export / validation / infiltration worker",
    )

    @app.get("/health")
    def health() -> dict[str, Any]:
        return build_health_payload()

    @app.post("/jobs/run", response_model=JobResult)
    def run_job(req: JobRequest) -> JobResult:
        t0 = time.perf_counter()
        try:
            result = execute_job(req.kind, req.payload)
            # Ensure JSON-serializable
            safe = json.loads(json.dumps(result, default=str))
            return JobResult(
                ok=True,
                kind=req.kind,
                executed_on="alienware",
                result=safe,
                elapsed_s=time.perf_counter() - t0,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    return app


# Module-level app for ``uvicorn compute.remote_worker:app``
app = create_app()


class RemoteAlienwareClient:
    """Hybrid dispatcher: try Alienware over Tailscale, else run locally on Mac."""

    def __init__(
        self,
        host: str = DEFAULT_ALIENWARE_HOST,
        port: int = DEFAULT_ALIENWARE_PORT,
        *,
        timeout_s: float = REACHABILITY_TIMEOUT_S,
        scheme: str = "http",
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self.base_url = f"{scheme}://{host}:{port}"

    def is_reachable(self) -> bool:
        """Fast Tailscale reachability probe (default 1.5 s)."""
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s):
                return True
        except OSError:
            return False

    def health(self) -> dict[str, Any] | None:
        if not self.is_reachable():
            return None
        try:
            import urllib.request

            with urllib.request.urlopen(f"{self.base_url}/health", timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    def status_badge(self) -> str:
        if self.is_reachable():
            return f"Connected: {self.host}"
        return "Offline — Local Mac Cache Mode"

    def run_job(
        self,
        kind: JobKind,
        payload: dict[str, Any] | None = None,
        *,
        force_local: bool = False,
        scenario: str | None = None,
    ) -> JobResult:
        payload = payload or {}
        t0 = time.perf_counter()

        if not force_local and self.is_reachable():
            try:
                import urllib.error
                import urllib.request

                body = json.dumps(
                    {"kind": kind, "payload": payload, "scenario": scenario, "force_local": False}
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"{self.base_url}/jobs/run",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=max(30.0, self.timeout_s)) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return JobResult(**data)
            except Exception as exc:
                # Fall through to local execution
                local_error = f"remote failed ({exc}); fell back to local"
            else:  # pragma: no cover
                local_error = None
        else:
            local_error = None

        try:
            # Force CPU context on local Mac path
            os.environ.setdefault("NYC_FLOOD_FORCE_CPU", "1")
            result = execute_job(kind, payload)
            safe = json.loads(json.dumps(result, default=str))
            return JobResult(
                ok=True,
                kind=kind,
                executed_on="local",
                result=safe,
                error=local_error,
                elapsed_s=time.perf_counter() - t0,
            )
        except Exception as exc:
            return JobResult(
                ok=False,
                kind=kind,
                executed_on="local",
                result={},
                error=str(exc),
                elapsed_s=time.perf_counter() - t0,
            )


def main(argv: list[str] | None = None) -> int:
    """CLI entry: ``python -m compute.remote_worker --host 0.0.0.0 --port 8765``."""
    import argparse

    import uvicorn

    p = argparse.ArgumentParser(description="Alienware GPU FastAPI worker")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=DEFAULT_ALIENWARE_PORT)
    p.add_argument("--reload", action="store_true")
    args = p.parse_args(argv)
    uvicorn.run(
        "compute.remote_worker:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
