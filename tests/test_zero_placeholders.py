"""Zero-placeholders / no-silent-fallback audit tests (Cosmos, cuOpt, assimilation, validation, GOES)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from api.server import create_app

_REPO = Path(__file__).resolve().parents[1]


def _client() -> TestClient:
    return TestClient(create_app())


# ── Cosmos ───────────────────────────────────────────────────────────────────
def test_synthetic_video_and_canned_presets_are_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("COSMOS_ALLOW_SYNTHETIC", raising=False)
    from vision.cosmos_frames import CosmosSourceUnavailable
    from vision.cosmos_transit_monitor import ingest_youtube_or_video

    with pytest.raises(CosmosSourceUnavailable):
        ingest_youtube_or_video("preset-b61-gowanus")  # not a real file/URL -> no generated stand-in
    with pytest.raises(CosmosSourceUnavailable):
        ingest_youtube_or_video("/nonexistent/clip.mp4")


def test_deterministic_storm_scale_and_mock_json_are_gated(monkeypatch) -> None:
    for k in ("COSMOS_ALLOW_DETERMINISTIC", "COSMOS_ALLOW_MOCK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("COSMOS_VLM_MOCK_JSON", '{"floodwater_visible_on_ground": true}')
    from vision import cosmos_transit_monitor as M
    from vision.cosmos_frames import CosmosSourceUnavailable

    an = M.CosmosTransitAnalyzer(prefer_live=False)
    with pytest.raises(CosmosSourceUnavailable):
        an.analyze("B61-carroll", hour=14)
    assert an.analyze_all(hour=14) == []
    assert an.map_pins_geojson(hour=14)["features"] == [] or all(
        f["properties"]["source"] for f in an.map_pins_geojson(hour=14)["features"]
    )
    # the MOCK env var is ignored without COSMOS_ALLOW_MOCK (frames would hit the real VLM, which we stub as unavailable)
    import vision.cosmos_reason2_vlm as V

    calls = []
    monkeypatch.setattr(V, "infer_frame_flood_json", lambda rgb: calls.append(1) or (_ for _ in ()).throw(RuntimeError("real vlm")))
    fr = M.VideoFramePacket(index=0, timestamp_s=0.0, timestamp_label="0", rgb=np.zeros((64, 64, 3), np.uint8))
    out = M.analyze_video_frames([fr], camera_id="B61-carroll")
    assert calls, "mock JSON must not bypass the real VLM"
    assert out[0].source == "cosmos_reason2_2b_unavailable"


def test_dry_outdoor_street_is_a_valid_dry_observation_not_a_rejection() -> None:
    from vision.cosmos_reason2_vlm import normalize_vlm_frame_result

    dry = normalize_vlm_frame_result(
        {"is_outdoor_street_or_transit_infrastructure": True, "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
         "floodwater_visible_on_ground": False, "estimated_water_depth_m": 0.0, "scene_summary": "dry street"}
    )
    assert dry["status"] == "OK_DRY" and dry["hazard_class"] == "CLEAR" and dry["indoor_cutaway"] is False
    studio = normalize_vlm_frame_result(
        {"is_outdoor_street_or_transit_infrastructure": False, "is_tv_studio_or_vehicle_interior_or_anchor_closeup": True}
    )
    assert studio["status"] == "REJECTED_NON_STREET"


def test_ida_footage_manifest_points_at_a_real_local_clip() -> None:
    from vision.cosmos_frames import ida_clips

    clips = ida_clips()
    if not clips:
        pytest.skip("optional Ida Cosmos footage archive missing (data/raw/cosmos/ida_footage.json)")
    assert clips and all(c["event"] == "ida_2021" for c in clips)
    from vision.cosmos_transit_monitor import extract_video_frames

    frames = extract_video_frames(clips[0]["abs_path"], max_frames=3)
    assert len(frames) == 3 and frames[0].rgb.ndim == 3


def test_cosmos_obs_store_roundtrip_and_expiry(tmp_path, monkeypatch) -> None:
    import vision.cosmos_frames as F

    monkeypatch.setattr(F, "OBS_DIR", tmp_path)
    F.record_observations("live", [{"camera_id": "x", "lon": -74.0, "lat": 40.7, "estimated_depth_m": 0.2}])
    assert len(F.recent_observations("live")) == 1
    assert F.recent_observations("live", max_age_s=-1) == []
    assert F.recent_observations("historical") == []


# ── cuOpt ────────────────────────────────────────────────────────────────────
def _dispatch(**kw):
    from optimization.cuopt_routing import solve_flood_aware_dispatch

    cells = [
        {"id": f"c{i}", "lon": -73.99 + 0.01 * (i % 5), "lat": 40.68 + 0.01 * (i // 5),
         "h_hourly": [0.0] * 5 + [0.12] * 20}
        for i in range(25)
    ]
    return solve_flood_aware_dispatch(hour=14, flood_cells=cells, vehicle_type="ambulance", **kw)


def test_cuopt_runs_on_the_gpu_with_real_telemetry() -> None:
    from optimization.cuopt_routing import CUOPT_AVAILABLE, CUOPT_IMPORT_ERROR

    if not CUOPT_AVAILABLE:
        pytest.skip(f"optional cuOpt GPU stack not installed: {CUOPT_IMPORT_ERROR}")
    r = _dispatch()
    t = r["solver_telemetry"]
    assert r["solver_backend"] == "nvidia_cuopt_gpu" and r["matrix_source"].startswith("cuopt.distance_engine")
    assert t["solver_status"] in {"SUCCESS", "TIMEOUT"} and t["gpu_total_ms"] > 0 and t["cuopt_version"]
    assert "RTX" in t["gpu_after"]["name"] or "NVIDIA" in t["gpu_after"]["name"]


def test_cuopt_failure_is_loud_unless_cpu_is_explicitly_allowed(monkeypatch) -> None:
    import optimization.cuopt_routing as C

    if not C.CUOPT_AVAILABLE:
        pytest.skip(f"optional cuOpt GPU stack not installed: {C.CUOPT_IMPORT_ERROR}")

    def boom(*a, **k):
        raise RuntimeError("simulated cuopt failure")

    monkeypatch.setattr(C, "_cuopt_dispatch", boom)
    with pytest.raises(C.CuOptUnavailableError):
        _dispatch()
    r = _dispatch(allow_cpu_fallback=True)
    assert r["solver_backend"] == "cpu_fallback" and "simulated" in r["gpu_error"]
    r = _dispatch(solver_backend="cpu_fallback")  # explicit CPU request is honest and allowed
    assert r["solver_backend"] == "cpu_fallback"


def test_cuopt_unimportable_is_503_not_silent_cpu(monkeypatch) -> None:
    import optimization.cuopt_routing as C

    # Force the GPU default even when this venv never imported cuOpt (clean checkouts
    # set DEFAULT_SOLVER_BACKEND=cpu_fallback at import time).
    monkeypatch.setattr(C, "CUOPT_AVAILABLE", False)
    monkeypatch.setattr(C, "CUOPT_IMPORT_ERROR", "ModuleNotFoundError: cupy")
    monkeypatch.setattr(C, "DEFAULT_SOLVER_BACKEND", "nvidia_cuopt_gpu")
    r = _client().post("/api/routing/optimize", json={"event_id": "ida_2021", "hour": 14, "vehicle_type": "ambulance"})
    assert r.status_code == 503
    body = r.json()
    err = str(body.get("error") or body.get("detail") or body)
    assert "cupy" in err.lower() or "cuopt" in err.lower()


# ── Assimilation / validation / archive ─────────────────────────────────────
IDA_PEAK_STEP = 84  # 2021-09-02 02:00Z
_FLOODNET_EVENTS = _REPO / "data" / "raw" / "floodnet" / "floodnet_flooding_events.csv"
_MRMS_SAMPLE = (
    _REPO
    / "data"
    / "raw"
    / "rainfall"
    / "mrms_qpe_01h"
    / "MRMS_MultiSensor_QPE_01H_Pass1_00.00_20210901-120000.grib2.gz"
)


def test_historical_floodnet_is_real_archived_series() -> None:
    if not _FLOODNET_EVENTS.is_file():
        pytest.skip("optional FloodNet event archive CSV missing (data/raw/floodnet/)")
    from telemetry.live_ingestion import fetch_floodnet_real

    reads = fetch_floodnet_real(datetime(2021, 9, 2, 2, 0, tzinfo=timezone.utc), live=False)
    ids = {r.sensor_id for r in reads}
    assert len(reads) >= 3 and "BK-carroll-st-4th-av-0ery00" in ids
    assert all(r.source == "floodnet_event_archive" for r in reads)
    assert max(r.observed_depth_m for r in reads) > 0.5  # Carroll St/4th Ave ~0.87 m at 02Z in the raw series
    assert fetch_floodnet_real(datetime(2021, 9, 1, 12, 0, tzinfo=timezone.utc), live=False) == []


def test_synthetic_sensors_can_be_disabled() -> None:
    from telemetry.live_ingestion import fetch_floodnet_sensors, fetch_noaa_tide

    assert fetch_floodnet_sensors(hour=14, allow_network=False, use_cache=False, allow_synthetic=False) == []
    with pytest.raises(LookupError):
        fetch_noaa_tide("battery", hour=14, allow_network=False, use_cache=False, allow_synthetic=False)


def _ida_cells():
    from api.server import _load_scene_dict

    sc = _load_scene_dict(event_id="ida_2021", scenario="S01", quantile="P50", hour=14, sewer_clogging=0, mode="historical")
    return sc


def test_validation_metrics_are_computed_not_hardcoded() -> None:
    if not _FLOODNET_EVENTS.is_file():
        pytest.skip("optional FloodNet event archive CSV missing (data/raw/floodnet/)")
    sc = _ida_cells()
    v = sc["validation_metrics"]
    assert v["status"] == "ok" and "computed" in v["source"]
    assert v["n_floodnet"] >= 3 and v["n_311"] > 100
    assert (v["rmse_m"], v.get("r2")) != (0.12, 0.81)
    assert v["csi_0_05"] != 0.72 and v["brier_score"] is None
    for k in ("csi_0_05", "pod_0_05", "far_0_05"):
        assert 0.0 <= v[k] <= 1.0
    assert all({"sensor_id", "obs_m", "model_m"} <= set(p) for p in v["floodnet_pairs"])
    # truthful: every pair's observed value matches a real FloodNet peak, not the model
    assert any(p["obs_m"] > 0.5 for p in v["floodnet_pairs"])


def test_validation_with_no_observations_says_so() -> None:
    from api.real_obs import validate_real

    cells = [{"id": "a", "lon": -74.0, "lat": 40.7, "h_hourly": [0.0, 0.3]}]
    out = validate_real(cells, {"features": []}, event_id="live", mode="live")
    assert out["status"] == "no_observations" and "rmse_m" not in out


def test_assimilation_uses_only_real_observations_for_ida() -> None:
    pytest.importorskip("scipy")
    if not _FLOODNET_EVENTS.is_file():
        pytest.skip("optional FloodNet event archive CSV missing (data/raw/floodnet/)")
    from api.real_obs import assimilate_real

    sc = _ida_cells()
    out = assimilate_real(sc["flood_cells"], event_id="ida_2021", mode="historical", step=IDA_PEAK_STEP)
    if out["sources"]["noaa_coops"] == 0:
        pytest.skip(f"NOAA CO-OPS archive unreachable: {out['notes']}")
    assert out["sources"]["noaa_coops"] == 2 and out["sources"]["floodnet"] >= 3
    assert out["assimilated"] and out["applied_to_cells"] is False
    kinds = {o["kind"] for o in out["assimilation"]["diagnostics"]["observations"]}
    assert kinds <= {"floodnet", "tide", "cosmos"}
    srcs = {t["source"] for t in out["tides"]} | {f["source"] for f in out["floodnet"]}
    assert not any("synthetic" in s for s in srcs)
    tide = out["tides"][0]
    assert 0.5 < tide["residual_m"] < 1.2  # real Battery surge residual during Ida (~0.69 m at 02Z)


def test_assimilation_off_and_empty_are_reported_honestly() -> None:
    sc = _ida_cells()
    assert sc["live_telemetry"]["assimilated"] is False and sc["live_telemetry"]["mode"] == "off"
    from api.real_obs import assimilate_real

    out = assimilate_real([], event_id="ida_2021", mode="historical", step=0)  # T+0: no real FloodNet flooding yet
    assert out["sources"]["floodnet"] == 0
    if out["sources"]["noaa_coops"] == 0:
        assert out["assimilated"] is False and out["reason"]


def test_archive_never_fabricates_forecasts_or_default_rows(tmp_path) -> None:
    from validation.storm_archiver import archive_storm_snapshot

    arch = archive_storm_snapshot("ida_2021", root=tmp_path, floodnet=[{"observed_depth_m": 0.5, "lon": -74, "lat": 40.7}])
    assert arch["manifest"]["n_residuals"] == 0  # no forecast_m -> row skipped, no canned fallback rows
    assert arch["metrics"]["rmse"] is None and arch["metrics"]["n"] == 0
    arch = archive_storm_snapshot(
        "ida_2021", root=tmp_path, timestamp="t2",
        floodnet=[{"observed_depth_m": 0.5, "forecast_m": 0.2, "lon": -74, "lat": 40.7}],
    )
    assert arch["manifest"]["n_residuals"] == 1 and arch["metrics"]["bias"] == pytest.approx(-0.3, abs=1e-6)


# ── GOES-16 cloud (optional local archives; skip when not fetched) ───────────
_GOES_MANIFEST = _REPO / "data" / "raw" / "goes16" / "ida_2021_c13" / "manifest.json"
_ICECHUNK_IDA_META = _REPO / "outputs" / "nowcast" / "icechunk_repo" / "ida_2021_meta.json"


@pytest.mark.skipif(
    not _GOES_MANIFEST.is_file(),
    reason="optional GOES-16 Ida archive missing (run scripts/fetch_ida_historical_archives.py)",
)
def test_goes_archive_is_complete_and_cold_over_nyc_at_the_peak() -> None:
    from forecast import goes_archive as G
    from forecast.stormscope_nowcast import CONUS_EAST, CONUS_NORTH, CONUS_SOUTH, CONUS_WEST

    man = json.loads((G.GOES_DIR / "manifest.json").read_text())
    assert len(man["steps"]) == 145
    assert all((G.GOES_DIR / s["file"]).exists() for s in man["steps"])
    lons = np.linspace(CONUS_WEST, CONUS_EAST, 1800, dtype=np.float32)
    lats = np.linspace(CONUS_SOUTH, CONUS_NORTH, 1125, dtype=np.float32)
    f = G.GOES_DIR / man["steps"][85]["file"]
    tb = G.GeosCanvasMap(f, lons, lats).tb(f)
    assert 0.9 < np.isfinite(tb).mean() < 1.0
    ix, iy = np.argmin(abs(lons + 74.0)), np.argmin(abs(lats - 40.7))
    assert np.nanmedian(tb[iy - 6 : iy + 6, ix - 6 : ix + 6]) < 235.0  # Ida's deep convective tops over NYC


@pytest.mark.skipif(
    not (_ICECHUNK_IDA_META.is_file() and _GOES_MANIFEST.is_file()),
    reason="optional icechunk/GOES Ida archives missing (local nowcast + fetch_ida_historical_archives)",
)
def test_ida_cloud_layer_is_served_from_the_real_goes_snapshot() -> None:
    from forecast.stormscope_nowcast import IDA_CUBE_VERSION

    meta = json.loads(_ICECHUNK_IDA_META.read_text())
    assert meta["radar_version"] == IDA_CUBE_VERSION and "GOES-16" in meta["cloud_source"] or "goes16" in meta["cloud_source"].lower()
    r = _client().get("/api/historical/ida_2021/conus/goes_ir/85.png", params={"v": "mrms-qpe-v3"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


# ── Validate drawer: Ida hindcast ensemble spread vs observations ───────────
def test_ensemble_verification_is_computed_from_real_observations() -> None:
    if not _MRMS_SAMPLE.is_file() or not _FLOODNET_EVENTS.is_file():
        pytest.skip("optional MRMS/FloodNet archives missing for ensemble verification")
    r = _client().get("/api/validation/ensemble", params={"sewer_clogging": 0})
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    obs = d["observed"]
    assert len(d["hours"]) == 25 and len(obs["rain_in_hr"]) == 25
    assert int(np.argmax(obs["rain_in_hr"])) == 14  # real MRMS NYC peak hour (02Z Sept 2)
    assert max(obs["rain_in_hr"]) > 1.0  # >1 in/hr observed during Ida's peak hour
    assert int(np.argmax(obs["reports_311_per_hour"])) == 14 and obs["reports_311_total"] > 1000
    assert max(obs["floodnet_max_depth_m"]) == pytest.approx(0.872, abs=0.02)
    assert {m["quantile"] for m in d["members"]} == {"P10", "P50", "P90"}
    assert {m["scenario"] for m in d["members"]} == {f"S0{i}" for i in range(1, 8)}
    env = d["envelope"]["depth_max_sensor_m"]
    assert all(lo <= p <= hi for lo, p, hi in zip(env["lo"], env["p50"], env["hi"]))
    by = {(m["scenario"], m["quantile"]): m for m in d["members"]}
    assert by[("S02", "P50")]["depth_max_sensor_m"] == by[("S01", "P50")]["depth_max_sensor_m"]  # label-only scenarios
    assert max(by[("S06", "P50")]["depth_max_sensor_m"]) < max(by[("S01", "P50")]["depth_max_sensor_m"])  # GI
    m = by[("S01", "P50")]["metrics"]
    assert m["rain_rmse_in_hr"] > 0 and m["peak_depth_rmse_m"] > 0 and 0 <= m["csi_0_15"] <= 1
    assert any("P99" in n for n in d["notes"])


# ── Removed stand-ins: photoreal, weather, camera assets, block buildings ──────
def test_photoreal_procedural_stand_in_requires_explicit_opt_in(monkeypatch) -> None:
    import base64
    from io import BytesIO

    from PIL import Image

    for k in ("NVIDIA_API_KEY", "NGC_API_KEY", "COSMOS_TRANSFER_URL"):
        monkeypatch.delenv(k, raising=False)
    buf = BytesIO()
    Image.new("RGB", (32, 32), (30, 60, 90)).save(buf, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    r = _client().post("/api/street/photoreal", json={"canvas_png_b64": uri})
    assert r.status_code == 503 and r.json()["error_type"] == "CosmosTransferUnavailable"


def test_weather_live_failure_is_503_not_canned_dry_weather(monkeypatch) -> None:
    import forcing.live_stormscope as LS

    def boom(*a, **k):
        raise ConnectionError("NWS unreachable")

    monkeypatch.setattr(LS, "fetch_live_nyc_conditions", boom)
    r = _client().get("/api/weather/live")
    assert r.status_code == 503, r.text[:300]
    body = r.json()
    assert body["ok"] is False and "NWS unreachable" in body["error"] and "temp_c" not in body


def test_classified_assets_have_no_hard_coded_camera_depths() -> None:
    import api.server as S

    scene = {"playback": {"hour_scales": [1.0] * 25}}
    assert [a for a in S._classify_assets(scene) if a["type"] == "cosmos_cam"] == []


def test_dry_cosmos_observation_is_assimilated_and_store_merges_cameras(tmp_path, monkeypatch) -> None:
    import vision.cosmos_frames as F

    monkeypatch.setattr(F, "OBS_DIR", tmp_path)
    F.record_observations("live", [{"camera_id": "a", "lon": -74.0, "lat": 40.7, "estimated_depth_m": 0.0}])
    F.record_observations("live", [{"camera_id": "b", "lon": -73.95, "lat": 40.75, "estimated_depth_m": 0.3}])
    assert {o["camera_id"] for o in F.recent_observations("live")} == {"a", "b"}


def test_block_scene_never_serves_synthetic_buildings() -> None:
    d = _client().get("/api/block", params={"lon": -73.989, "lat": 40.674, "hour": 14}).json()
    assert "synthetic" not in str(d.get("source")) and not str(d.get("source")).endswith("+fill")
    assert not any(str(b.get("bin", "")).startswith("SYN") for b in d.get("buildings") or [])


# ── cuOpt: why a hospital is unreachable, and the swift-water truck reaches it ─────
def test_coney_island_unreachable_for_ambulance_explained_and_reached_by_swift_water() -> None:
    c = _client()
    amb = c.post("/api/routing/optimize", json={"event_id": "ida_2021", "step": 84, "vehicle_type": "ambulance"}).json()
    swift = c.post(
        "/api/routing/optimize", json={"event_id": "ida_2021", "step": 84, "vehicle_type": "swift_water_truck"}
    ).json()
    coney = [o for o in amb["infeasible_orders"] if o["name"] == "Coney Island Hospital"]
    assert coney, "Coney Island Hospital expected cut off at h >= 0.25 m at T+14h"
    o = coney[0]
    assert o["single_access"] is True and o["access_degree"] == 1
    access = {e["name"]: e for e in o["access_edges"]}
    assert access["Ocean Pkwy"]["blocked"] and 0.25 <= access["Ocean Pkwy"]["depth_m"] < 0.65
    assert o["blocking_segments"] and all(s["depth_m"] >= 0.25 for s in o["blocking_segments"])
    assert "Coney Island Hospital" not in {x["name"] for x in swift["infeasible_orders"]}
    assert swift["hospitals_reachable_pct"] > amb["hospitals_reachable_pct"]


# ── Cosmos: classification wins over the VLM's free text ───────────────────────
def test_rejected_frame_cards_never_show_a_flood_hazard() -> None:
    from vision.cosmos_transit_monitor import reconcile_frame_cards

    cards = {"safety_hazard": {"summary": "A flooded area with water"}, "water": {"surface_coverage_pct": 40.0}}
    out = reconcile_frame_cards(cards, {"scene_summary": "anchor in a studio"}, rejected=True, depth=0.0,
                                hazard="REJECTED_NON_STREET", bboxes=[])
    assert out["safety_hazard"]["summary"] == "None — non-street frame"
    assert out["water"]["surface_coverage_pct"] == 0.0 and out["scene"]["model_description"] == "anchor in a studio"


def test_flooded_frame_coverage_is_never_zero_when_a_water_box_exists() -> None:
    from vision.cosmos_transit_monitor import reconcile_frame_cards

    box = {"label": "standing_water", "coord_space": "norm01", "ymin": 0.5, "xmin": 0.2, "ymax": 0.8, "xmax": 0.7}
    out = reconcile_frame_cards({"water": {"surface_coverage_pct": 0.0}}, {}, rejected=False, depth=0.49,
                                hazard="ROUTE_IMPASSABLE", bboxes=[box])
    assert out["water"]["surface_coverage_pct"] == 15.0 and out["water"]["coverage_source"] == "vlm_water_bbox_area"
    assert out["safety_hazard"]["transit_route_passability"] == "IMPASSABLE"


def test_map_graphics_are_rejected_and_vlm_coverage_is_used() -> None:
    from vision.cosmos_reason2_vlm import normalize_vlm_frame_result

    m = normalize_vlm_frame_result({
        "is_outdoor_street_or_transit_infrastructure": True, "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": 0.08, "scene_summary": "A map of New York City shows flooding in Hell's Kitchen",
    })
    assert m["status"] == "REJECTED_NON_STREET"
    ok = normalize_vlm_frame_result({
        "is_outdoor_street_or_transit_infrastructure": True, "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": 0.49, "water_surface_fraction": 0.31,
        "water_bbox_norm": [0.30, 0.1, 0.9, 0.9], "scene_summary": "Flooded avenue at night",
    })
    assert ok["status"] == "OK" and ok["surface_coverage_pct"] == 31.0 and ok["water_bbox_norm"] == [0.3, 0.1, 0.9, 0.9]


def test_annotated_frame_differs_from_raw_for_flood_and_rejected() -> None:
    from vision.cosmos_transit_monitor import annotate_frame_rgb

    rgb = np.full((360, 640, 3), 90, dtype=np.uint8)
    box = {"label": "standing_water", "coord_space": "norm01", "ymin": 0.5, "xmin": 0.2, "ymax": 0.8, "xmax": 0.7}
    flood = annotate_frame_rgb(rgb, depth_m=0.49, confidence=0.9, bboxes=[box], hazard="ROUTE_IMPASSABLE")
    rej = annotate_frame_rgb(rgb, depth_m=0.0, confidence=0.0, bboxes=[], hazard="REJECTED_NON_STREET")
    zone = flood[200:280, 200:420].astype(int)
    assert zone[..., 2].mean() > 90 + 20  # cyan water-zone tint inside the box
    assert rej.mean() < rgb.mean() * 0.8  # rejected frames are dimmed, never painted with water
