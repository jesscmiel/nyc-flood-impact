"""UI-development fixture API: labeled, contract-shaped, no scientific substitution."""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.dev_app import create_ui_dev_app
from api.dev_mode import FIXTURE_LABEL, ui_dev_enabled
from api.server import create_app


def _client() -> TestClient:
    return TestClient(create_ui_dev_app())


def test_ui_dev_flag(monkeypatch) -> None:
    monkeypatch.delenv("FLOODOPS_UI_DEV", raising=False)
    monkeypatch.delenv("FLOODOPS_MODE", raising=False)
    assert ui_dev_enabled() is False
    monkeypatch.setenv("FLOODOPS_UI_DEV", "1")
    assert ui_dev_enabled() is True


def test_create_app_switches_to_ui_dev(monkeypatch) -> None:
    monkeypatch.setenv("FLOODOPS_UI_DEV", "1")
    app = create_app()
    client = TestClient(app)
    health = client.get("/api/health").json()
    assert health["development_fixture"] is True
    assert health["scientific_result"] is False
    assert "FIXTURE" in health["fixture_label"]


def test_health_and_scene_are_labeled_fixtures() -> None:
    client = _client()
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["development_fixture"] is True
    assert body["data_class"] == "development_fixture"

    for mode, event_id in (("historical", "ida_2021"), ("live", "live")):
        scene = client.get(
            "/api/scene",
            params={
                "event_id": event_id,
                "scenario": "S01",
                "quantile": "P50",
                "sewer_clogging": 0,
                "assimilate_live": mode == "live",
                "hour": 14,
                "mode": mode,
            },
        )
        assert scene.status_code == 200
        data = scene.json()
        assert data["development_fixture"] is True
        assert data["scientific_result"] is False
        assert data["fixture_label"] == FIXTURE_LABEL
        assert data["assets"]
        assert data["flood_cells"]
        assert data["loss"]["total_musd"] == 0.0
        assert "not a scientific result" in data["loss"]["method"].lower() or "FIXTURE" in data["loss"]["method"]


def test_historical_and_live_png_frames_decode() -> None:
    client = _client()
    hist = client.get("/api/historical/ida_2021/conus/mrms_radar/0.png")
    live = client.get("/api/nowcast/snapshots/dev-fixture-live/goes_ir/0.png")
    assert hist.status_code == 200 and hist.headers["content-type"].startswith("image/png")
    assert live.status_code == 200 and live.headers["content-type"].startswith("image/png")
    assert hist.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert live.headers.get("x-floodops-fixture") == "1"


def test_nowcast_status_is_ready_but_not_a_real_model() -> None:
    body = _client().get("/api/nowcast/status").json()
    assert body["state"] == "ready"
    assert body["snapshot_id"] == "dev-fixture-live"
    assert body["inference"]["real_model"] is False
    assert body["inference"]["synthetic_fallback"] is True


def test_copilot_and_optional_gpu_routes_stay_honest() -> None:
    client = _client()
    agent = client.post(
        "/api/agent/query",
        json={
            "message": "Which assets are compromised?",
            "mode": "historical",
            "event_id": "ida_2021",
            "quantile": "P50",
            "sewer_blockage": 0,
            "step_idx": 84,
            "selected_asset_id": None,
        },
    )
    assert agent.status_code == 200
    payload = agent.json()
    assert payload["development_fixture"] is True
    assert "not a scientific result" in payload["answer"].lower() or "FIXTURE" in payload["answer"]

    routing = client.post("/api/routing/optimize", json={})
    cosmos = client.post("/api/cosmos/analyze", json={})
    assert routing.status_code == 503
    assert cosmos.status_code == 503
    assert routing.json()["development_fixture"] is True
