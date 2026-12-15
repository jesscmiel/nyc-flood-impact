"""Scene / Validate resilience, live t=0 anchoring and the HAZUS-style loss model."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.server import create_app

QUANTILES = ("P10", "P50", "P90")
SEWERS = (0, 30, 60)


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(scope="module")
def scenes(client: TestClient) -> dict[tuple[str, int], dict]:
    out: dict[tuple[str, int], dict] = {}
    for q in QUANTILES:
        for s in SEWERS:
            r = client.get(
                "/api/scene",
                params={
                    "event_id": "ida_2021",
                    "scenario": "S01",
                    "quantile": q,
                    "sewer_clogging": s,
                    "assimilate_live": "true",
                    "hour": 14,
                    "mode": "historical",
                },
            )
            assert r.status_code == 200, (q, s, r.text[:300])
            out[(q, s)] = r.json()
    return out


# ── 1. every quantile × sewer combination resolves; Validate too ──────────────
def test_all_quantile_sewer_scenes_return_200(scenes) -> None:
    assert len(scenes) == 9
    for (q, s), body in scenes.items():
        assert body["flood_cells"], (q, s)
        assert body["loss"].get("total_musd") is not None, (q, s, body["loss"])


_REPO = Path(__file__).resolve().parents[1]
_MRMS_SAMPLE = (
    _REPO
    / "data"
    / "raw"
    / "rainfall"
    / "mrms_qpe_01h"
    / "MRMS_MultiSensor_QPE_01H_Pass1_00.00_20210901-120000.grib2.gz"
)


@pytest.mark.parametrize("path", ["/api/validation/ensemble", "/api/validate/ensemble"])
@pytest.mark.parametrize("sewer", SEWERS)
def test_ensemble_validation_all_sewer_levels_200(client: TestClient, path: str, sewer: int) -> None:
    if not _MRMS_SAMPLE.is_file():
        pytest.skip("optional archived MRMS QPE missing (data/raw/rainfall/mrms_qpe_01h)")
    r = client.get(path, params={"sewer_clogging": sewer})
    assert r.status_code == 200, r.text[:300]


def test_concurrent_netcdf_reads_do_not_crash() -> None:
    """Regression: concurrent cache-miss reads of sfincs_map.nc segfaulted Uvicorn (exit 139)."""
    from app import data_bridge as db

    root = db.ROOT
    if not any(p.exists() for p in db._sfincs_map_candidates(root)):
        pytest.skip("no sfincs_map.nc in this checkout")
    db._HOURLY_SCALES_CACHE.clear()
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda _: db._hourly_scales_from_sfincs_map(root), range(16)))
    assert all(r == results[0] for r in results)
    assert results[0] is not None and len(results[0]) == 25


def test_assimilate_live_never_runs_against_historical_replay(scenes) -> None:
    tel = scenes[("P50", 0)]["live_telemetry"]
    assert tel["assimilated"] is False
    assert "Live mode" in tel["reason"]


# ── 2. live t=0 anchoring ─────────────────────────────────────────────────────
def test_probe_anchors_t0_to_newest_complete_scan() -> None:
    from forecast.stormscope_nowcast import ScanIncomplete, probe_latest_complete_scan

    now = datetime(2026, 12, 10, 16, 43, 20, tzinfo=timezone.utc)
    tried: list[datetime] = []

    def fetch(t0: datetime):
        tried.append(t0)
        if t0 >= datetime(2026, 12, 10, 16, 40, tzinfo=timezone.utc):
            raise ScanIncomplete("16:40 slot still uploading")
        return ("goes", "coords", "mrms", "coords", {"ok": True})

    t0, data, obs = probe_latest_complete_scan(fetch, now=now)
    assert tried[0] == datetime(2026, 12, 10, 16, 40, tzinfo=timezone.utc)  # newest slot tried first
    assert t0 == datetime(2026, 12, 10, 16, 30, tzinfo=timezone.utc)
    assert obs["t0_utc"] == "2026-12-10T16:30:00+00:00"
    assert obs["t_minus_10m_utc"] == "2026-12-10T16:20:00+00:00"
    assert obs["upstream_latency_min"] == pytest.approx(13.0)
    assert [p["ok"] for p in obs["probes"]] == [False, True]
    assert data[0] == "goes"


def test_probe_uses_wall_clock_not_a_stale_window() -> None:
    from forecast.stormscope_nowcast import probe_latest_complete_scan

    before = datetime.now(timezone.utc)
    t0, _, obs = probe_latest_complete_scan(lambda t: ("g", None, "m", None, {"ok": True}))
    assert timedelta(0) <= before - t0 < timedelta(minutes=10, seconds=5)
    assert obs["upstream_latency_min"] < 11


def test_probe_fails_loudly_when_noaa_has_nothing_recent() -> None:
    from forecast.stormscope_nowcast import probe_latest_complete_scan

    def fetch(_t0):
        raise FileNotFoundError("not on s3")

    with pytest.raises(RuntimeError, match="No complete GOES-19/MRMS scan"):
        probe_latest_complete_scan(fetch, now=datetime(2026, 12, 10, 16, 43, tzinfo=timezone.utc))


def test_live_scene_cache_follows_the_serving_snapshot(monkeypatch) -> None:
    """A new snapshot (Update Live Forecast) must never be answered with the previous snapshot's t=0."""
    import api.server as server
    from forecast import stormscope_nowcast as ss

    def fake_build(**_kw):
        with ss._LOCK:
            t0 = ss._PIPELINE.get("t0_utc")
        return {"live_status": {"valid_time_utc": t0}, "meta": {}}

    monkeypatch.setattr(server, "_build_cockpit_payload", fake_build)
    saved = dict(ss._PIPELINE)
    try:
        with ss._LOCK:
            ss._PIPELINE.update(snapshot_id="SNAP_OLD", t0_utc="2026-12-10T14:10:00+00:00")
        a = server._load_scene_dict(event_id="live", mode="live")
        with ss._LOCK:
            ss._PIPELINE.update(snapshot_id="SNAP_NEW", t0_utc="2026-12-10T16:30:00+00:00")
        b = server._load_scene_dict(event_id="live", mode="live")
    finally:
        with ss._LOCK:
            ss._PIPELINE.clear()
            ss._PIPELINE.update(saved)
    assert a["live_status"]["valid_time_utc"] == "2026-12-10T14:10:00+00:00"
    assert b["live_status"]["valid_time_utc"] == "2026-12-10T16:30:00+00:00"


def test_adopted_snapshot_keeps_observation_telemetry(monkeypatch, tmp_path: Path) -> None:
    from forecast import stormscope_nowcast as ss

    sid = tmp_path / "SNAPFRESH"
    for layer in ("goes_ir", "mrms_radar"):
        (sid / layer).mkdir(parents=True)
        for lead in (0, 10):
            (sid / layer / f"{lead:04d}.png").write_bytes(b"\x89PNG")
    obs = {
        "t0_utc": "2026-12-10T16:30:00+00:00",
        "t_minus_10m_utc": "2026-12-10T16:20:00+00:00",
        "upstream_latency_min": 13.0,
        "fetched_at_utc": "2026-12-10T16:43:00+00:00",
    }
    (sid / "manifest.json").write_text(
        json.dumps(
            {
                "lead_minutes": [0, 10],
                "t0_utc": obs["t0_utc"],
                "t_minus_10m_utc": obs["t_minus_10m_utc"],
                "observation_window": obs,
                "engine": "Earth-2 StormScope DiT (test)",
                "inference": {"real_model": True},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ss, "SNAPSHOT_ROOT", tmp_path)
    saved_pipe, saved_payload = dict(ss._PIPELINE), ss._STATE.get("payload")
    try:
        with ss._LOCK:
            ss._PIPELINE.update(snapshot_id=None, running=False)
            ss._STATE["payload"] = None
        assert ss.adopt_latest_disk_snapshot() == "SNAPFRESH"
        st = ss.nowcast_status_dict()
    finally:
        with ss._LOCK:
            ss._PIPELINE.clear()
            ss._PIPELINE.update(saved_pipe)
            ss._STATE["payload"] = saved_payload
    assert st["t0_utc"] == obs["t0_utc"]
    assert st["observation_window"]["upstream_latency_min"] == 13.0


# ── 3. loss model ─────────────────────────────────────────────────────────────
def test_damage_curves_are_monotone() -> None:
    from impact.scene_loss import building_damage_ratio, lifeline_damage_ratio, road_damage_ratio

    depths = [i * 0.05 for i in range(0, 101)]
    for fn in (building_damage_ratio, lifeline_damage_ratio, road_damage_ratio):
        vals = [fn(d) for d in depths]
        assert all(b >= a for a, b in zip(vals, vals[1:])), fn.__name__
        assert vals[0] == 0.0 and vals[-1] > 0.0


def test_basement_curve_damages_shallow_street_ponding() -> None:
    """Ida NYC damage was basement-first: 0.20 m street water must already produce building loss."""
    from impact.scene_loss import building_damage_ratio

    assert building_damage_ratio(0.04) == 0.0
    shallow = building_damage_ratio(0.20)
    first_floor = building_damage_ratio(0.30)
    assert shallow > 0.15
    assert first_floor > shallow
    assert building_damage_ratio(1.5) > first_floor


def test_footprints_sampled_from_flood_cells_not_cached_hydrograph() -> None:
    """3D-city cache hydrographs must not invent live loss when the nowcast field is dry."""
    from api.server import _resample_footprint_depths

    footprints = [
        {
            "id": "fp-dry",
            "polygon": [[-74.01, 40.70], [-74.0098, 40.70], [-74.0098, 40.7002], [-74.01, 40.7002]],
            "height_m": 12,
            "depth_hourly": [0.4, 0.6, 0.8],
        }
    ]
    cells = [{"lon": -74.01, "lat": 40.70, "h_hourly": [0.0, 0.0, 0.01]}]
    out = _resample_footprint_depths(footprints, cells)
    assert max(out[0]["depth_hourly"]) <= 0.02
    from impact.scene_loss import merge_loss_inventory, scene_loss

    loss = scene_loss(merge_loss_inventory([], out))
    assert loss["total_musd"] == 0.0
    assert loss["total_by_step"] == [0.0, 0.0, 0.0]


def test_merge_loss_inventory_adds_unlisted_footprints() -> None:
    from impact.scene_loss import merge_loss_inventory, scene_loss

    assets = [{"id": "b1", "type": "building", "peak_depth_m": 0.8, "polygon": [[-74.0, 40.7], [-73.9998, 40.7], [-73.9998, 40.7002], [-74.0, 40.7002]]}]
    footprints = [
        {"id": "b1", "polygon": assets[0]["polygon"], "height_m": 12, "depth_hourly": [0.8]},
        {"id": "fp-extra", "polygon": [[-73.99, 40.71], [-73.9898, 40.71], [-73.9898, 40.7102], [-73.99, 40.7102]], "height_m": 10, "depth_hourly": [0.6]},
    ]
    merged = merge_loss_inventory(assets, footprints)
    assert len(merged) == 2
    loss = scene_loss(merged)
    assert loss["sectors"]["buildings"]["n_assets"] == 2
    assert loss["total_musd"] > scene_loss(assets)["total_musd"]


def test_asset_loss_scales_with_depth() -> None:
    from impact.scene_loss import asset_loss

    poly = [[-74.0, 40.7], [-73.9998, 40.7], [-73.9998, 40.7002], [-74.0, 40.7002]]
    proto = {
        "building": {"type": "building", "polygon": poly, "height_m": 12.0},
        "hospital": {"type": "hospital"},
        "road": {"type": "road", "path": [[-74.0, 40.7], [-73.99, 40.7]]},
    }
    for name, base in proto.items():
        losses = [asset_loss({**base, "depth_hourly": [0.0, d]})["damage_usd"] for d in (0.1, 0.3, 0.6, 1.2, 2.5)]
        assert all(b >= a for a, b in zip(losses, losses[1:])), (name, losses)
        assert losses[-1] > losses[0], name


def test_scene_loss_monotone_in_quantile_and_sewer(scenes) -> None:
    if "bias_adjusted" not in (scenes[("P50", 0)].get("loss") or {}):
        pytest.skip("bias_adjusted loss requires FloodNet archive observations")
    tot = {k: v["loss"]["total_musd"] for k, v in scenes.items()}
    adj = {k: v["loss"]["bias_adjusted"]["total_musd"] for k, v in scenes.items()}
    for s in SEWERS:
        assert tot[("P10", s)] <= tot[("P50", s)] <= tot[("P90", s)], (s, tot)
        assert adj[("P10", s)] <= adj[("P50", s)] <= adj[("P90", s)], (s, adj)
    for q in QUANTILES:
        assert tot[(q, 0)] <= tot[(q, 30)] <= tot[(q, 60)], (q, tot)
        assert adj[(q, 0)] <= adj[(q, 30)] <= adj[(q, 60)], (q, adj)


def test_scene_loss_breakdown_and_per_asset_fields(scenes) -> None:
    body = scenes[("P50", 0)]
    loss = body["loss"]
    if "bias_adjusted" not in loss:
        pytest.skip("bias_adjusted loss requires FloodNet archive observations")
    assert set(loss["sectors"]) == {"buildings", "lifelines_transit", "arterial_roads"}
    assert loss["total_musd"] == pytest.approx(sum(s["musd"] for s in loss["sectors"].values()), abs=0.05)
    assert body["kpis"]["estimated_loss_million_usd"] == loss["total_musd"]
    assert loss["bias_adjusted"]["depth_bias_m"] > 0
    assert loss["bias_adjusted"]["total_musd"] < loss["total_musd"]
    hospitals = [a for a in body["assets"] if a.get("type") == "hospital"]
    assert hospitals and all("damage_usd" in a and "borough_name" in a for a in hospitals)
    if (Path(__file__).resolve().parents[1] / "data/raw/infrastructure/facilities_ji82_xba5_rows.json").exists():
        assert any(a.get("locator") for a in hospitals)  # street address from the facilities table
