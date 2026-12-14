"""Icechunk StormScope commits and Ida 311 time filtering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np

from forecast.stormscope_nowcast import (
    N_STEPS,
    _cuda_lagrangian_conus,
    commit_stormscope_snapshot,
    read_snapshot_arrays,
)
from ingestion.nyc_311 import filter_311_as_of, load_ida_2021_311


def test_icechunk_repository_commits_and_reads_stormscope_snapshot(tmp_path) -> None:
    import icechunk
    import zarr

    raw = _cuda_lagrangian_conus(grid_n=8, dry_clear=False, qpf_hourly=[6.0] * 7, seed_dbz=42.0)
    payload = {
        **raw,
        "lead_minutes": list(range(0, 361, 10)),
    }
    snapshot_id = commit_stormscope_snapshot(payload, repo_path=tmp_path)
    assert snapshot_id

    repo = icechunk.Repository.open_or_create(storage=icechunk.local_filesystem_storage(str(tmp_path)))
    session = repo.readonly_session(snapshot_id=snapshot_id)
    group = zarr.open_group(store=session.store, mode="r")
    stored = read_snapshot_arrays(snapshot_id, repo_path=tmp_path)

    for name in ("goes_ir", "mrms_radar", "nyc_flood_depth"):
        assert name in group
        assert stored[name].shape[0] == N_STEPS
        assert stored[name].shape == np.asarray(group[name]).shape
    assert np.allclose(stored["mrms_radar"], np.asarray(group["mrms_radar"]))
    assert float(np.nanmax(stored["mrms_radar"])) > 10.0


def test_ida_2021_311_covers_five_boroughs_and_filters_by_storm_time() -> None:
    reports = load_ida_2021_311(allow_network=False)
    boroughs = {str((f.get("properties") or {}).get("borough") or "").upper() for f in reports["features"]}
    assert {"MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND"} <= boroughs
    assert reports["n_reports"] >= 50

    early = filter_311_as_of(reports, "2021-09-01T18:20:00-04:00")
    peak = filter_311_as_of(reports, "2021-09-02T02:00:00-04:00")
    late = filter_311_as_of(reports, "2021-09-02T12:00:00-04:00")
    assert early["n_reports"] < peak["n_reports"] <= late["n_reports"]
    cutoff = datetime(2021, 9, 2, 2, 0, tzinfo=timezone(timedelta(hours=-4)))
    for feat in peak["features"]:
        created = datetime.fromisoformat(feat["properties"]["created_date"])
        assert created <= cutoff
