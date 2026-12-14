"""FastAPI application for FloodOps UI development.

Serves the same routes the React client already calls. Responses are labeled
development fixtures so frontend work can proceed without CUDA, StormScope
weights, or untracked historical archives.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from api import dev_fixtures as fx
from api.dev_mode import FIXTURE_LABEL

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"


class AgentQueryRequest(BaseModel):
    message: str
    mode: Literal["historical", "live"] = "historical"
    event_id: str = "ida_2021"
    scenario: str = "S01"
    quantile: str = "P50"
    sewer_blockage: int = 0
    step_idx: int = 0
    selected_asset_id: str | None = None


class GenericBody(BaseModel):
    event_id: str | None = None
    lon: float | None = None
    lat: float | None = None
    hour: int | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


def create_ui_dev_app() -> FastAPI:
    app = FastAPI(
        title="NYC FloodOps API (UI development fixtures)",
        version="1.0.0",
        description=FIXTURE_LABEL,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return fx.health_payload(frontend_built=(FRONTEND_DIST / "index.html").exists())

    @app.get("/api/config")
    def config() -> dict[str, Any]:
        return fx.config_payload()

    @app.get("/api/scene")
    def scene(
        event_id: str = Query("ida_2021"),
        scenario: str = Query("S01"),
        quantile: str = Query("P50"),
        sewer_clogging: int = Query(0, ge=0, le=100),
        assimilate_live: bool = Query(False),
        hour: int = Query(14, ge=0, le=144),
        mode: str = Query("historical", pattern="^(historical|live)$"),
    ) -> JSONResponse:
        payload = fx.scene_payload(
            event_id=event_id,
            scenario=scenario,
            quantile=quantile,
            sewer_clogging=sewer_clogging,
            hour=hour,
            mode=mode,
        )
        payload["assimilate_live"] = assimilate_live
        return JSONResponse(payload)

    @app.get("/api/weather/live")
    def weather(
        mode: str = Query("live", pattern="^(live|historical)$"),
        event_id: str = Query("ida_2021"),
        hour: int = Query(0, ge=0, le=144),
        step_minutes: int | None = Query(None, ge=0, le=1440),
    ) -> JSONResponse:
        return JSONResponse(fx.weather_payload(mode=mode, event_id=event_id, hour=hour, step_minutes=step_minutes))

    @app.get("/api/311/flood")
    def flood_311() -> JSONResponse:
        return JSONResponse(fx.reports_311())

    @app.get("/api/nowcast/status")
    def nowcast_status() -> JSONResponse:
        return JSONResponse(fx.nowcast_status())

    @app.post("/api/nowcast/reload")
    def nowcast_reload() -> JSONResponse:
        return JSONResponse(fx.nowcast_status())

    @app.post("/api/tiles/warm")
    def tiles_warm() -> dict[str, Any]:
        return fx._tag({"ok": True, "n_tiles": 0, "ms": 1, "note": FIXTURE_LABEL})

    def _png(layer: str, step: int, live: bool) -> Response:
        return Response(
            content=fx.fixture_png(layer=layer, step=step, live=live),
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-FloodOps-Data-Class": "development_fixture",
                "X-FloodOps-Fixture": "1",
            },
        )

    @app.get("/api/historical/{scenario}/conus/{layer}/{step_index}.png")
    def historical_conus(scenario: str, layer: str, step_index: int) -> Response:
        return _png(layer, int(step_index), live=False)

    @app.get("/api/historical/{scenario}/frame/{step_index}.png")
    def historical_frame(scenario: str, step_index: int) -> Response:
        return _png("mrms_radar", int(step_index), live=False)

    @app.get("/api/nowcast/snapshots/{snapshot_id}/{layer}/{step}.png")
    def live_snapshot(snapshot_id: str, layer: str, step: int) -> Response:
        return _png(layer, int(step), live=True)

    @app.get("/api/nowcast/frame/{layer}/{step_minutes}.png")
    def live_frame(layer: str, step_minutes: int) -> Response:
        return _png(layer, int(step_minutes), live=True)

    @app.get("/api/nowcast/tiles/{layer}/{step}/{z}/{x}/{y}.png")
    def live_tile(layer: str, step: int, z: int, x: int, y: int) -> Response:
        return _png(layer, int(step), live=True)

    @app.get("/api/tiles/{mode}/{run_or_scenario}/{layer}/{step}/{z}/{x}/{y}.png")
    def generic_tile(mode: str, run_or_scenario: str, layer: str, step: int, z: int, x: int, y: int) -> Response:
        return _png(layer, int(step), live=mode == "live")

    @app.get("/api/validation/ensemble")
    @app.get("/api/validate/ensemble")
    def ensemble(sewer_clogging: int = Query(0, ge=0, le=100)) -> JSONResponse:
        return JSONResponse(fx.ensemble_payload(sewer_clogging))

    @app.get("/api/validation/zero-shot")
    def zero_shot() -> JSONResponse:
        path = REPO_ROOT / "data" / "validation" / "ida_asset_validation.json"
        if path.exists():
            import json

            data = json.loads(path.read_text(encoding="utf-8"))
            body = {k: data.get(k) for k in ("event", "generated_utc", "thresholds_m", "decision_hours", "forecast_horizon_h", "provenance", "headline")}
            body["data_class"] = "committed_scientific_artifact"
            body["development_fixture"] = False
            body["note"] = "Served from the committed Ida zero-shot audit JSON; not recomputed in UI-dev mode."
            return JSONResponse(body)
        return JSONResponse(fx.zero_shot_unavailable(), status_code=404)

    @app.get("/api/block")
    def block(
        lon: float = Query(..., ge=-74.5, le=-73.5),
        lat: float = Query(..., ge=40.4, le=41.0),
        event_id: str = Query("ida_2021"),
        hour: int = Query(14, ge=0, le=144),
    ) -> JSONResponse:
        return JSONResponse(fx.block_payload(lon, lat, hour))

    @app.post("/api/agent/query")
    def agent(body: AgentQueryRequest) -> JSONResponse:
        return JSONResponse(
            fx.agent_payload(
                body.message,
                body.mode,
                body.event_id,
                body.quantile,
                body.sewer_blockage,
                body.step_idx,
            )
        )

    @app.post("/api/routing/optimize")
    def routing() -> JSONResponse:
        return JSONResponse(fx.routing_unavailable(), status_code=503)

    @app.post("/api/cosmos/analyze")
    @app.post("/api/cosmos/analyze/upload")
    def cosmos() -> JSONResponse:
        return JSONResponse(fx.cosmos_unavailable(), status_code=503)

    @app.get("/api/cosmos/models")
    def cosmos_models() -> dict[str, Any]:
        return fx._tag({"models": [], "available": False, "reason": "UI development mode"})

    @app.post("/api/cosmos/assimilate")
    def cosmos_assimilate() -> dict[str, Any]:
        return fx._tag({"assimilated": False, "reason": "UI development mode does not assimilate Cosmos observations."})

    @app.post("/api/interventions/simulate")
    def interventions() -> JSONResponse:
        return JSONResponse(fx.interventions_unavailable(), status_code=503)

    @app.post("/api/street/photoreal")
    def street_photoreal() -> JSONResponse:
        return JSONResponse(fx.street_unavailable("Street photoreal / Cosmos Transfer"))

    @app.post("/api/street/depth-flood")
    def street_depth() -> JSONResponse:
        return JSONResponse(fx.street_unavailable("Street depth flood"))

    @app.post("/api/archive/snapshot")
    def archive() -> dict[str, Any]:
        return fx._tag({"ok": False, "error": "Storm archival is disabled in UI development mode."})

    if FRONTEND_DIST.is_dir():
        assets_dir = FRONTEND_DIST / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.api_route("/", methods=["GET", "HEAD"])
        def index() -> FileResponse:
            return FileResponse(FRONTEND_DIST / "index.html")

        @app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
        def spa(full_path: str):
            if full_path == "api" or full_path.startswith("api/"):
                return JSONResponse({"error": f"Unknown API endpoint: /{full_path}"}, status_code=404)
            candidate = FRONTEND_DIST / full_path
            if candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(FRONTEND_DIST / "index.html")
    else:

        @app.api_route("/", methods=["GET", "HEAD"])
        def index_missing() -> JSONResponse:
            return JSONResponse(
                {
                    "status": "ui_dev_api_only",
                    "message": "Vite dev server proxies /api here. Run `cd frontend && npm run dev`.",
                    "health": "/api/health",
                    "data_class": "development_fixture",
                    "fixture_label": FIXTURE_LABEL,
                }
            )

    return app
