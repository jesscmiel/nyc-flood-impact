"""POST /api/agent/query — NVIDIA Agentic Decision Support (grounded answers + executable UI actions)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from api import ops_copilot as oc
from api.server import create_app

PROMPTS = {
    "access": "Which hospitals lose ambulance access?",
    "loss": "Summarize peak loss & top breaches",
    "intervene": "What interventions reduce risk right now?",
    "compare": "Compare P50 vs P90 exposure",
    "trust": "How much can I trust this forecast?",
    "verify": "Is the street really flooded?",
}
ACTION_TYPES = {"select_asset", "open_dispatch", "set_scenario", "open_cosmos", "open_validation"}


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def _no_nim(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("NVIDIA_API_KEY", "NGC_API_KEY", "NIM_BASE_URL"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture(scope="module")
def hist_scene(client: TestClient) -> dict:
    r = client.get("/api/scene", params={"event_id": "ida_2021", "mode": "historical"})
    assert r.status_code == 200
    return r.json()


def _ask(client: TestClient, message: str, **kw) -> dict:
    body = {"message": message, "mode": "historical", "event_id": "ida_2021", "quantile": "P50",
            "sewer_blockage": 0, "step_idx": 84, "selected_asset_id": None}
    body.update(kw)
    r = client.post("/api/agent/query", json=body)
    assert r.status_code == 200, r.text[:400]
    return r.json()


def _assert_actions_valid(out: dict, scene: dict, max_step: int = 144) -> None:
    ids = {a["id"] for a in scene["assets"]}
    for a in out["recommended_actions"]:
        assert a["type"] in ACTION_TYPES and a["label"], a
        if a["type"] == "select_asset":
            assert a["asset_id"] in ids, a
        elif a["type"] == "open_dispatch":
            assert a["vehicle_profile"] in ("swift_water", "ambulance"), a
        elif a["type"] == "set_scenario":
            assert a["quantile"] in ("P10", "P50", "P90"), a
            assert 0 <= a["sewer_blockage"] <= 100 and 0 <= a["step_idx"] <= max_step, a


# ── Historical ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("intent", sorted(PROMPTS))
def test_historical_prompts_grounded_with_valid_actions(client, hist_scene, intent: str) -> None:
    out = _ask(client, PROMPTS[intent])
    assert out["intent"] == intent
    assert out["engine"] == "grounded-fallback" and out["engine_note"] is None
    assert out["answer"] and len(out["takeaways"]) >= 2
    assert out["recommended_actions"], intent
    assert out["context"]["scenario_label"] == "Ida · T+14h · P50 · Sewer 0%"
    _assert_actions_valid(out, hist_scene)


def test_loss_answer_uses_exact_scene_numbers(client, hist_scene) -> None:
    out = _ask(client, PROMPTS["loss"])
    total = hist_scene["loss"]["total_musd"]
    assert oc._musd(total) in out["answer"] + " ".join(out["takeaways"])
    # top breach = the deepest lifeline at step 84, with its exact depth
    life = [a for a in hist_scene["assets"] if a["type"] in oc.LIFELINES]
    top = max(life, key=lambda a: a["depth_hourly"][84])
    first = next(a for a in out["recommended_actions"] if a["type"] == "select_asset")
    assert first["asset_id"] == top["id"]
    assert f"{top['depth_hourly'][84]:.2f} m" in first["label"]
    cited = {c["id"]: c for c in out["citations"]}
    assert "loss" in cited and oc._musd(total) in cited["loss"]["value"]


def test_access_answer_matches_cuopt_unreachable(client) -> None:
    out = _ask(client, PROMPTS["access"])
    route = client.post("/api/routing/optimize", json={"mode": "historical", "step": 84, "vehicle_type": "ambulance"})
    if route.status_code != 200:
        pytest.skip(f"cuOpt unavailable here: {route.status_code}")
    names = [o["name"] for o in route.json().get("infeasible_orders") or []]
    text = out["answer"] + " ".join(out["takeaways"])
    for n in names:
        assert n in text, (n, text)
    assert any(a["type"] == "open_dispatch" for a in out["recommended_actions"])


def test_compare_switches_to_p90_and_peak_exposure_rises(client) -> None:
    out = _ask(client, PROMPTS["compare"])
    act = next(a for a in out["recommended_actions"] if a["type"] == "set_scenario")
    assert (act["quantile"], act["step_idx"]) == ("P90", 84)
    cmp = next(c for c in out["citations"] if c["id"] == "compare")
    assert "P50" in cmp["label"] and "P90" in cmp["label"]


def test_sewer_question_offers_sewer_stress_action(client) -> None:
    out = _ask(client, "What if the sewers are 60% clogged?")
    act = next(a for a in out["recommended_actions"] if a["type"] == "set_scenario")
    assert act["sewer_blockage"] == 60 and act["quantile"] == "P50"


def test_selected_asset_question_is_about_that_asset(client, hist_scene) -> None:
    hosp = next(a for a in hist_scene["assets"] if a["type"] == "hospital" and a["peak_depth_m"] > 0.15)
    out = _ask(client, "Tell me about this asset", selected_asset_id=hosp["id"])
    assert out["intent"] == "asset"
    assert f"{hosp['depth_hourly'][84]:.2f} m" in out["answer"]
    assert any(a["type"] == "select_asset" and a["asset_id"] == hosp["id"] for a in out["recommended_actions"])
    assert any(a["type"] == "open_dispatch" for a in out["recommended_actions"])  # hospital → access check


def test_step_changes_the_answer(client) -> None:
    early = _ask(client, PROMPTS["loss"], step_idx=10)
    peak = _ask(client, PROMPTS["loss"], step_idx=84)
    assert early["context"]["scenario_label"].startswith("Ida · T+1h40m")
    assert early["answer"] != peak["answer"]


def test_grounded_engine_is_fast_and_validates_input(client) -> None:
    _ask(client, PROMPTS["loss"])  # warm the scene cache
    out = _ask(client, PROMPTS["loss"])
    assert out["latency_ms"] < 300
    assert client.post("/api/agent/query", json={"message": ""}).status_code == 422
    assert client.post("/api/agent/query", json={"message": "x", "step_idx": 999}).status_code == 422
    assert client.post("/api/agent/query", json={"message": "x", "quantile": "P75"}).status_code == 422


# ── Live ──────────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def live_scene(client: TestClient):
    r = client.get("/api/scene", params={"mode": "live", "event_id": "live", "assimilate_live": "true"})
    if r.status_code != 200:
        pytest.skip(f"no Live snapshot available here: {r.status_code}")
    yield r.json()
    # The server's scene cache is process-wide: don't leak this (dry) Live scene into tests that monkeypatch
    # the live conditions and then expect a fresh build.
    from api import server

    for key in [k for k in server._SCENE_CACHE if len(k) > 5 and k[5] == "live"]:
        server._SCENE_CACHE.pop(key, None)
        if key in server._SCENE_CACHE_ORDER:
            server._SCENE_CACHE_ORDER.remove(key)


@pytest.mark.parametrize("intent", ["loss", "access", "intervene", "compare", "verify"])
def test_live_prompts_grounded_with_valid_actions(client, live_scene, intent: str) -> None:
    out = _ask(client, PROMPTS[intent], mode="live", event_id="live", step_idx=6)
    assert out["context"]["mode"] == "live"
    assert out["context"]["scenario_label"].startswith("Live · +60m")
    assert out["answer"] and out["takeaways"] and out["recommended_actions"]
    _assert_actions_valid(out, live_scene, max_step=len(live_scene["assets"][0]["depth_hourly"]) - 1)


def test_live_dry_scene_says_so_instead_of_inventing_damage(client, live_scene) -> None:
    if (live_scene.get("loss") or {}).get("total_musd"):
        pytest.skip("live scene has flooding")
    out = _ask(client, PROMPTS["loss"], mode="live", event_id="live", step_idx=0)
    assert out["answer"].startswith("No flood damage is forecast")
    assert "+-" not in json.dumps(out)


# ── NVIDIA NIM path + fallback ───────────────────────────────────────────────
def _ctx_for(client, hist_scene) -> dict:
    return oc.build_context(hist_scene, mode="historical", event_id="ida_2021", quantile="P50", sewer=0, step=84,
                            selected_asset_id=None)


def test_nim_used_when_key_set_and_choices_are_constrained(monkeypatch, client, hist_scene) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    seen: dict = {}

    def fake(cfg, messages):
        seen["cfg"], seen["user"] = cfg, json.loads(messages[1]["content"])
        return ("<think>x</think>```json\n" + json.dumps({
            "answer": "Substation breach dominates.", "takeaways": ["ConEd Red Hook 1.12 m"],
            "citation_ids": ["breaches", "made_up"], "action_ids": ["act2", "act99"]}) + "\n```")

    monkeypatch.setattr(oc, "nim_transport", fake)
    out = _ask(client, PROMPTS["loss"])
    assert out["engine"] == "nvidia-nim:nvidia/llama-3.3-nemotron-super-49b-v1"
    assert out["answer"] == "Substation breach dominates."
    assert [c["id"] for c in out["citations"]] == ["breaches"]  # hallucinated id dropped
    assert [a["id"] for a in out["recommended_actions"]] == ["act2"]  # only engine-produced actions survive
    assert seen["cfg"]["url"] == oc.NIM_URL_DEFAULT
    assert seen["user"]["context"]["loss"]["total_musd"] == hist_scene["loss"]["total_musd"]


@pytest.mark.parametrize("failure", ["raise", "garbage", "empty"])
def test_nim_failure_falls_back_to_grounded_answer(monkeypatch, client, failure: str) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")

    def fake(cfg, messages):
        if failure == "raise":
            raise TimeoutError("nim down")
        return "no json here" if failure == "garbage" else json.dumps({"answer": ""})

    monkeypatch.setattr(oc, "nim_transport", fake)
    out = _ask(client, PROMPTS["loss"])
    assert out["engine"] == "grounded-fallback" and out["engine_note"].startswith("NIM unavailable")
    assert out["recommended_actions"] and "$" in out["answer"]


def test_local_nim_endpoint_config(monkeypatch) -> None:
    monkeypatch.setenv("NIM_BASE_URL", "http://localhost:8000/v1")
    cfg = oc.nim_config()
    assert cfg and cfg["url"] == "http://localhost:8000/v1/chat/completions" and cfg["key"] == ""


def test_intent_classifier() -> None:
    assert oc.classify_intent("Which hospitals lose ambulance access?", False) == "access"
    assert oc.classify_intent("Compare P50 vs P90 exposure", False) == "compare"
    assert oc.classify_intent("anything about this one", True) == "asset"
    assert oc.classify_intent("hello", False) == "loss"
