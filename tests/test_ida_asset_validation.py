"""Zero-shot Ida audit: metric helpers, the committed audit artefact, and GET /api/validation/zero-shot."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import validate_ida_assets as v  # noqa: E402

ARTEFACT = ROOT / "data" / "validation" / "ida_asset_validation.json"


def test_auc_is_rank_probability() -> None:
    label = np.array([True, True, False, False])
    assert v.auc(np.array([0.9, 0.8, 0.2, 0.1]), label) == 1.0
    assert v.auc(np.array([0.1, 0.2, 0.8, 0.9]), label) == 0.0
    assert v.auc(np.array([0.5, 0.5, 0.5, 0.5]), label) == 0.5
    assert v.auc(np.array([1.0, 2.0]), np.array([True, True])) is None


def test_first_crossing_and_bias_offset() -> None:
    d = np.array([0.0, 0.1, 0.35, 0.9, 0.5])
    assert v.first_crossing(d, 0.30) == 2 and v.first_crossing(d, 2.0) is None
    adj = v.variant_depth({"depth": d}, 0.566)
    assert adj.max() == pytest.approx(0.9 - 0.566)  # peak lowered by the offset, time course kept
    assert int(np.argmax(adj)) == 3
    assert v.variant_depth({"depth": np.zeros(3)}, 0.566).max() == 0.0


def test_score_assets_recall_precision_lift() -> None:
    mk = lambda i, peak, n: {"id": i, "type": "hospital", "depth": np.r_[np.zeros(60), peak, np.zeros(84)], "n311": n, "first311_h": 12.0}  # noqa: E731
    assets = [mk(0, 0.5, 2), mk(1, 0.5, 0), mk(2, 0.0, 2), mk(3, 0.0, 0)]
    s = v.score_assets(assets, 0.0, 1)["by_decision_time"]["0.30m@T+14h"]
    assert (s["flagged"], s["recall_311"], s["precision_311"], s["lift_vs_base_rate"]) == (2, 0.5, 0.5, 1.0)
    assert s["model_crossing_before_first_311_h"]["median_h"] == pytest.approx(12.0 - 60 / 6)


@pytest.fixture(scope="module")
def audit() -> dict:
    if not ARTEFACT.exists():
        pytest.skip("run PYTHONPATH=src python scripts/validate_ida_assets.py first")
    return json.loads(ARTEFACT.read_text())


def test_artefact_is_honestly_labelled(audit) -> None:
    p = audit["provenance"]
    assert "OBSERVED" in p["forcing"] and "not forecast skill" in p["forcing"]
    assert "in-sample" in p["bias_offset"] and "NOT zero-shot" in p["bias_offset"]
    assert "unscored" in p["truth_hospitals"]
    assert audit["variants"]["P50_raw"]["zero_shot"] is True
    assert audit["variants"]["P50_offset_in_sample"]["zero_shot"] is False
    assert audit["corridors"]["P50"]["Belt Pkwy"]["scorable"] is False  # not in the routing graph: never invented
    assert audit["hospital_access"]["P50"]["scored"] is False


def test_artefact_numbers_are_internally_consistent(audit) -> None:
    h = audit["headline"]
    for q in ("P50", "P90"):
        c = h["corridors"][q]
        scored = {n: x for n, x in audit["corridors"][q].items() if x["scorable"]}
        assert c["n_scorable"] == len(scored)
        assert c["flagged_by_T+14h"] == sum(x["flagged_impassable_by"]["T+14h"] for x in scored.values())
        assert set(c["missed"]) == {n for n, x in scored.items() if x["first_h_ge_0.30m"] is None}
        r = h["lifeline_ranking"][q]
        s = audit["variants"][f"{q}_raw"]["min1_report"]
        assert r["auc"] == s["rank_auc_peak_depth"] and 0.0 <= r["auc"] <= 1.0
        assert r["lift_T+14h"] == pytest.approx(r["precision_T+14h"] / r["base_rate_311"], abs=0.02)
    a = audit["assimilation"]
    assert a["status"] == "ok" and a["n_pairs"] >= 10
    assert a["rmse_assimilated_m"] < a["rmse_prior_m"]  # leave-one-sensor-out lift
    assert h["onset_vs_floodnet"]["first_floodnet_reading_h"] > 6  # no sensor data at T+6h: stated, not faked
    lo, hi = audit["floodnet_sensors"]["P50"]["loo_bias_range_m"]
    assert lo < 0.566 < hi  # the in-sample offset is inside, not equal to, the cross-validated range


def test_zero_shot_endpoint(audit) -> None:
    from api.server import create_app

    r = TestClient(create_app()).get("/api/validation/zero-shot")
    assert r.status_code == 200
    d = r.json()
    assert d["headline"] == audit["headline"] and "bias_offset" in d["provenance"]
    assert "variants" not in d  # drawer payload stays small
