"""Ida 311 offline fallback uses tracked observed archives, never synthetic rows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ingestion.nyc_311 import _collection, _features_from_payload, load_ida_2021_311

# Resolve against the checkout that owns this test file (not an editable-install ROOT).
ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "raw" / "impacts" / "nyc_311_ida.json"


def test_tracked_ida_311_json_is_present() -> None:
    assert ARCHIVE.exists()
    assert ARCHIVE.name == "nyc_311_ida.json"
    assert ARCHIVE.parent == ROOT / "data" / "raw" / "impacts"


def test_tracked_ida_json_filters_observed_flood_complaints() -> None:
    payload = json.loads(ARCHIVE.read_text(encoding="utf-8"))
    features = _features_from_payload(payload, source="nyc_open_data_erm2-nwe9_nyc_311_ida_json")
    collection = _collection(features, source="nyc_open_data_erm2-nwe9_nyc_311_ida_json")
    boroughs = {str(b).upper() for b in collection["boroughs"]}
    assert {"MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND"} <= boroughs
    assert collection["n_reports"] >= 50
    assert "synthetic" not in collection["source"]
    assert "fixture" not in collection["source"]


def test_offline_ida_311_covers_five_boroughs_from_tracked_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    # Point the loader at this checkout's archive even if an editable install resolves elsewhere.
    import ingestion.nyc_311 as nyc_311

    monkeypatch.setattr(nyc_311, "IDA_ARCHIVE_JSON", ARCHIVE)
    monkeypatch.setattr(nyc_311, "REPO_ROOT", ROOT)
    reports = load_ida_2021_311(allow_network=False)
    boroughs = {str((f.get("properties") or {}).get("borough") or "").upper() for f in reports["features"]}
    assert {"MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND"} <= boroughs
    assert reports["n_reports"] >= 50
    source = str(reports.get("source") or "")
    assert "nyc_open_data" in source or "archive" in source
    assert "synthetic" not in source.lower()
    assert "fixture" not in source.lower()
