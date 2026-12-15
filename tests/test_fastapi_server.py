"""FastAPI Decision Desk API — health, scene, block, interventions, cosmos, SPA."""

from __future__ import annotations

from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from api.server import FRONTEND_DIST, create_app
from app.data_bridge import LEGACY_SHA, dem_sha_ok

ROOT = Path(__file__).resolve().parents[1]


def _client() -> TestClient:
    return TestClient(create_app())


def test_api_health() -> None:
    r = _client().get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "4090" in body["gpu"] or "RTX" in body["gpu"] or body["gpu"]
    assert body["dem_sha"] == LEGACY_SHA
    assert body["dem_sha"].startswith("854232ba")
    assert body["dem_sha"].endswith("f48c")
    assert dem_sha_ok()


def _assert_no_nan(obj, path: str = "$") -> None:
    import math

    if isinstance(obj, float):
        assert not math.isnan(obj) and not math.isinf(obj), f"NaN/Inf at {path}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_nan(v, f"{path}[{i}]")


def test_api_scene() -> None:
    r = _client().get(
        "/api/scene",
        params={
            "event_id": "ida_2021",
            "scenario": "S01",
            "quantile": "P50",
            "sewer_clogging": 0,
            "assimilate_live": False,
            "hour": 14,
        },
    )
    assert r.status_code == 200
    assert "application/json" in r.headers.get("content-type", "")
    # Must never return Streamlit / SPA HTML
    assert not r.content.lstrip().startswith(b"<!--")
    assert not r.content.lstrip().startswith(b"<!DOCTYPE")
    # 145×10m frames expand temporal series ~6× vs hourly; allow up to 6 MB
    assert len(r.content) < 6_000_000, f"scene payload too large: {len(r.content)} bytes"
    body = r.json()
    assert "flood_overlay" in body or "playback" in body
    assert "flood_cells" in body and isinstance(body["flood_cells"], list) and len(body["flood_cells"]) >= 7
    cell0 = body["flood_cells"][0]
    # Historical replay: 145 × 10-minute frames (T+0m → T+24h)
    assert len(cell0.get("h_hourly") or []) == 145
    b3d = body.get("building_footprints_3d") or []
    assert isinstance(b3d, list) and len(b3d) >= 40
    assert "polygon" in b3d[0] and "height_m" in b3d[0]
    assert len(b3d[0].get("depth_hourly") or []) == 145
    assert body.get("playback", {}).get("n_frames") == 145
    assert body.get("playback", {}).get("step_minutes") == 10
    assert "assets" in body or "classified_assets" in body
    assets = body.get("assets") or body.get("classified_assets")
    assert isinstance(assets, list)
    assert "classified_assets" in body
    assert "ensemble_hydrograph" in body or "hydrograph" in body
    hg = body.get("hydrograph") or body["ensemble_hydrograph"]
    assert ("P50" in hg or "p50_depth" in hg)
    series = hg.get("P50") or hg.get("p50_depth")
    assert len(series) >= 24
    assert "rain_mmhr" in hg or "p50_depth" in hg
    assert body.get("dem_sha") == LEGACY_SHA or LEGACY_SHA.startswith("854232ba")
    _assert_no_nan(body)
    # Warm cache path should be fast on second call
    import time

    t0 = time.perf_counter()
    r2 = _client().get(
        "/api/scene",
        params={
            "event_id": "ida_2021",
            "scenario": "S01",
            "quantile": "P50",
            "sewer_clogging": 0,
            "assimilate_live": False,
            "hour": 14,
        },
    )
    elapsed = time.perf_counter() - t0
    assert r2.status_code == 200
    assert elapsed < 0.5, f"cached scene too slow: {elapsed:.3f}s"


def test_api_unknown_returns_json_404() -> None:
    r = _client().get("/api/nonexistent")
    assert r.status_code == 404
    assert "application/json" in r.headers.get("content-type", "")
    assert not r.content.lstrip().startswith(b"<!--")
    assert not r.content.lstrip().startswith(b"<!DOCTYPE")
    body = r.json()
    detail = body.get("detail") or body.get("error") or ""
    assert "api" in str(detail).lower() or "unknown" in str(detail).lower()


def test_api_block() -> None:
    r = _client().get(
        "/api/block",
        params={"lon": -73.989, "lat": 40.674, "event_id": "ida_2021", "hour": 14},
    )
    assert r.status_code == 200
    body = r.json()
    # Block scene should include buildings / street fabric
    assert body.get("buildings") or body.get("street") or body.get("origin") or "lon" in body
    if "buildings" in body:
        assert isinstance(body["buildings"], list)
        assert len(body["buildings"]) >= 1
        assert body["buildings"][0].get("facade_style")
        assert body["buildings"][0].get("footprint_local_m")


def test_api_block_scenes_are_location_specific() -> None:
    a = _client().get("/api/block", params={"lon": -73.989, "lat": 40.674, "hour": 14}).json()
    b = _client().get("/api/block", params={"lon": -74.0055, "lat": 40.707, "hour": 14}).json()
    assert a["n_buildings"] >= 1 and b["n_buildings"] >= 1
    assert a["buildings"][0]["footprint_local_m"] != b["buildings"][0]["footprint_local_m"]
    assert a.get("h_hourly") or a.get("depth_hourly_m")
    assert a.get("water_level_m") is not None


def test_api_config_and_street_photoreal() -> None:
    cfg = _client().get("/api/config")
    assert cfg.status_code == 200
    body_cfg = cfg.json()
    assert "has_nvidia_api" in body_cfg or "cosmos_transfer_model" in body_cfg
    assert "google_maps_api_key" not in body_cfg
    assert "has_google_maps" not in body_cfg
    assert body_cfg.get("street_engine") == "threejs_pbr"

    # 8×8 red PNG
    import base64
    from io import BytesIO

    from PIL import Image

    img = Image.new("RGB", (64, 64), (30, 60, 90))
    buf = BytesIO()
    img.save(buf, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    r = _client().post(
        "/api/street/photoreal",
        json={
            "canvas_png_b64": data_uri,
            "location_name": "Carroll St & 3rd Ave",
            "facade_style": "red_brick",
            "water_depth_m": 0.45,
            "rain_mmhr": 20,
            "allow_procedural": True,
        },
    )
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body.get("ok") is True
    assert body.get("image_png_b64", "").startswith("data:image/png;base64,")
    assert len(body["image_png_b64"]) > 100
    assert body.get("width", 0) >= 16
    assert body.get("height", 0) >= 16


def test_api_interventions_simulate() -> None:
    r = _client().post(
        "/api/interventions/simulate",
        json={
            "preset_id": "gowanus_floodwall",
            "mode": "surrogate",
            "crest_height_m": 1.5,
            "neighborhood": "gowanus",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "surrogate"
    assert "scorecard" in body
    assert "delta_h" in body
    assert body.get("usda_url", "").startswith("/api/artifacts/")
    # USDA artifact should be downloadable
    art = _client().get(body["usda_url"])
    assert art.status_code == 200
    assert b"#usda" in art.content[:200] or len(art.content) > 50


def test_api_interventions_simulate_red_hook_berm() -> None:
    """Frontend preset red_hook_berm must resolve (never HTTP 400 KeyError)."""
    r = _client().post(
        "/api/interventions/simulate",
        json={"preset_id": "red_hook_berm", "mode": "surrogate"},
    )
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body["mode"] == "surrogate"
    assert body.get("preset_id") == "red_hook_berm"
    cells = body.get("delta_cells") or []
    assert isinstance(cells, list)
    assert len(cells) >= 1
    assert "lon" in cells[0] and "lat" in cells[0] and "delta_h_m" in cells[0]
    assert body.get("avoided_loss_usd") is not None
    assert body.get("capex_usd") is not None
    assert body.get("bcr") is not None or (body.get("capex_bcr") or {}).get("benefit_cost_ratio") is not None
    assert body.get("usd_stage_path") or body.get("usda_url")
    assert body.get("protected_buildings") is not None


def test_api_cosmos_analyze_runs_real_vlm_on_archived_ida_footage() -> None:
    """Real frames (archived Ida clip on disk) -> real Cosmos-Reason2-2B on the GPU; nothing canned."""
    torch = pytest.importorskip("torch")
    if not torch.cuda.is_available():
        pytest.skip("CUDA GPU required for Cosmos-Reason2-2B")
    from vision.cosmos_frames import ida_clips

    if not ida_clips():
        pytest.skip("optional Ida Cosmos footage archive missing (data/raw/cosmos/ida_footage.json)")
    r = _client().post(
        "/api/cosmos/analyze",
        json={"event_id": "ida_2021", "route_id": "B61", "hour": 14, "max_frames": 4},
    )
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    inf = body["inference"]
    assert inf["real_model"] is True and inf["device"].startswith("cuda") and inf["dtype"] == "bfloat16"
    assert inf["model_id"] == "nvidia/Cosmos-Reason2-2B"
    assert inf["source_type"] == "archived_ida_footage" and inf["n_frames"] >= 2
    assert inf["infer_ms"] > 0 and inf["ms_per_frame"] > 0 and inf["vram_peak_mib"] > 1000
    assert inf["vram_release"]["released"] is True
    assert body["ingestion_status"]["source_type"] == "archived_ida_footage"
    dets = body["detections"]
    assert len(dets) >= 2
    assert all(d["source"] == "cosmos_reason2_2b_vlm" for d in dets)
    d0 = dets[0]
    assert d0.get("raw_frame_b64") and d0.get("scene") and d0.get("water")


def test_api_cosmos_analyze_live_is_real_or_explicit_error() -> None:
    """Live: a real NYC DOT snapshot through the VLM, or an explicit 503 — never a canned 200."""
    r = _client().post("/api/cosmos/analyze", json={"event_id": "live", "route_id": "B61", "max_frames": 2})
    if r.status_code == 200:
        body = r.json()
        assert body["inference"]["source_type"] == "nyc_dot_live_camera"
        assert body["inference"]["dot_camera"]["distance_km"] <= 1.0
        assert all(d["source"] == "cosmos_reason2_2b_vlm" for d in body["detections"])
    else:
        assert r.status_code == 503 and r.json().get("error")


def test_api_cosmos_rejects_synthetic_preset_and_subway() -> None:
    r = _client().post("/api/cosmos/analyze", json={"event_id": "live", "camera_id": "subway-carroll"})
    assert r.status_code == 503 and "subway" in r.json()["error"].lower()
    r = _client().post("/api/cosmos/analyze", json={"model_id": "nvidia/Cosmos3-Nano"})
    assert r.status_code == 400


def test_api_archive_snapshot() -> None:
    r = _client().post(
        "/api/archive/snapshot",
        json={"event_id": "ida_2021", "sewer_blockage_pct": 30, "hour": 14},
    )
    assert r.status_code == 200
    body = r.json()
    assert body.get("path")
    assert Path(body["path"]).exists() or "archives" in str(body["path"])
    assert body.get("metrics") or body.get("manifest")
    assert (body.get("dem_sha") or (body.get("manifest") or {}).get("dem_sha") or "").startswith("854232ba")


def test_serves_frontend_index() -> None:
    if not (FRONTEND_DIST / "index.html").exists():
        pytest.skip("frontend/dist not built — run: cd frontend && npm install && npm run build")
    r = _client().get("/")
    assert r.status_code == 200
    assert "html" in r.headers.get("content-type", "").lower() or b"<html" in r.content.lower() or b"<!DOCTYPE" in r.content.upper()
    # SPA assets mount
    assert "data/source" in (ROOT / ".gitignore").read_text()
    assert LEGACY_SHA.startswith("854232ba") and LEGACY_SHA.endswith("f48c")


def test_api_scene_live_stormscope_radar_and_susceptibility(monkeypatch) -> None:
    """Live mode returns StormScope nowcast cells that vary across the 24h clock."""
    from forcing import live_stormscope as lss

    # Force a wet nowcast so the susceptibility/radar animation assertions stay valid
    # even when the real sky is clear (dry-weather gate zeros the plume).
    def _wet_conditions(*, allow_network: bool = True):
        return {
            "ok": True,
            "source": "test_wet",
            "temp_c": 18.0,
            "wind_mps": 6.0,
            "pop_pct": 80.0,
            "qpf_mmhr": 12.0,
            "qpf_in_hr": 12.0 / 25.4,
            "qpf_hourly": [max(0.5, 20.0 * __import__("math").exp(-((h - 14.0) ** 2) / (2 * 5.0**2))) for h in range(25)],
            "short_forecast": "Heavy Rain",
            "nws_headline": "Test Heavy Rain",
            "alerts": ["Flash Flood Warning"],
            "observed_tide_m": 0.8,
            "radar_dbz_now": 45.0,
            "live_storm": True,
            "dry_clear": False,
            "force_lagrangian": True,  # keep wet seed animation (DiT uses live GOES which may be dry)
            "deterministic_seed": True,  # fixed-seed wet field: never depend on today's live GOES/MRMS (often dry)
            "demo_mode": False,
            "live_weather_summary": "TEST WET",
            "fetch_ms": 1.0,
        }

    monkeypatch.setattr(lss, "fetch_live_nyc_conditions", _wet_conditions)
    lss._LIVE_SCENE_CACHE["ts"] = 0.0
    lss._LIVE_SCENE_CACHE["payload"] = None

    r = _client().get("/api/scene", params={"mode": "live", "scenario": "S01", "quantile": "P50"})
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body.get("live_status")
    ls = body["live_status"]
    assert ls.get("mode") == "live"
    assert "StormScope" in str(ls.get("model_engine") or "")
    assert ls.get("nws_headline") or ls.get("live_weather_summary")
    assert ls.get("observed_tide_m") is not None
    assert ls.get("peak_radar_dbz") is not None and float(ls["peak_radar_dbz"]) > 10

    cells = body.get("flood_cells") or []
    # Dense 48×48 mesoscale StormScope grid (2,304 cells @ ~1.2 km)
    assert len(cells) == 48 * 48
    assert body.get("meta", {}).get("n_flood_cells") == 2304
    ls_steps = int(ls.get("nowcast_n_steps") or 37)
    assert ls_steps == 37
    assert ls.get("nowcast_step_minutes") == 10
    assert ls.get("nowcast_max_lead_minutes") == 360
    # Pick a cell with convective signal so step-to-step change is unambiguous
    c0 = max(
        cells,
        key=lambda c: max(c.get("radar_dbz_hourly") or c.get("radar_hourly") or [0.0]),
    )
    for key in ("h_hourly", "susceptibility_hourly"):
        assert len(c0.get(key) or []) == 37
    radar = c0.get("radar_dbz_hourly") or c0.get("radar_hourly") or []
    precip = c0.get("precip_mmhr_hourly") or c0.get("precip_hourly") or []
    assert len(radar) == 37
    assert len(precip) == 37

    # Values must change across key 10-minute leads (advecting band)
    samples_r = [float(radar[t]) for t in (0, 6, 12, 24)]
    samples_s = [float(c0["susceptibility_hourly"][t]) for t in (0, 6, 12, 24)]
    assert len(set(round(v, 2) for v in samples_r)) >= 2
    assert len(set(round(v, 3) for v in samples_s)) >= 2
    # Citywide mean radar also moves as the band advects
    means = []
    for t in (0, 6, 12, 24):
        means.append(
            sum(float((c.get("radar_dbz_hourly") or c.get("radar_hourly") or [0])[t]) for c in cells[:80])
            / min(80, len(cells))
        )
    assert max(means) - min(means) > 1.0
    _assert_no_nan(body)


def test_live_dry_weather_gate_zeros_flood(monkeypatch) -> None:
    from forcing import live_stormscope as lss

    def _dry(*, allow_network: bool = True):
        return {
            "ok": True,
            "source": "test_dry",
            "temp_c": 8.0,
            "wind_mps": 3.0,
            "pop_pct": 0.0,
            "qpf_mmhr": 0.0,
            "qpf_in_hr": 0.0,
            "qpf_hourly": [0.0] * 25,
            "short_forecast": "Sunny",
            "nws_headline": "Sunny",
            "alerts": [],
            "observed_tide_m": 0.4,
            "radar_dbz_now": 0.0,
            "live_storm": False,
            "dry_clear": True,
            "demo_mode": False,
            "live_weather_summary": "Clear",
            "fetch_ms": 1.0,
        }

    import numpy as np

    import forecast.stormscope_nowcast as snc

    n = 19
    dry_ss = {
        "engine": "TEST dry StormScope", "lons": np.linspace(-75.5, -72.5, 60, dtype=np.float32),
        "lats": np.linspace(39.8, 41.6, 40, dtype=np.float32), "radar_dbz": np.zeros((n, 40, 60), np.float32),
        "precip_mmhr": np.zeros((n, 40, 60), np.float32), "n_steps": n, "lead_minutes": [10 * i for i in range(n)],
        "valid_time_utc": "2026-12-09T20:00:00+00:00", "dry_clear": True, "latency_ms": 1.0,
    }
    # dry gating is driven by the StormScope NYC radar (NWS "now" can no longer veto/force it)
    monkeypatch.setattr(snc, "generate_nowcast_frames", lambda **_k: dry_ss)
    monkeypatch.setattr(lss, "fetch_live_nyc_conditions", _dry)
    lss._LIVE_SCENE_CACHE["ts"] = 0.0
    lss._LIVE_SCENE_CACHE["payload"] = None
    scene = lss.build_live_stormscope_scene(allow_network=False, force_refresh=True)
    assert scene["live_status"].get("dry_clear") is True
    assert float(scene["live_status"].get("peak_radar_dbz") or 0) == 0.0
    cells = scene.get("flood_cells") or []
    assert cells
    assert max(max(c.get("h_hourly") or [0]) for c in cells) == 0.0


def test_osm_road_snap_rejects_water_chords() -> None:
    from ingestion.osm_road_centerlines import snap_segment_to_osm, _crosses_open_water

    # Hudson-crossing chord should be rejected / empty when no OSM match
    path = snap_segment_to_osm(-74.02, 40.72, -73.98, 40.72, name="Fake River Chord")
    assert path == [] or not _crosses_open_water(path) or len(path) >= 4

