"""Live telemetry, sewer clogging, storm archival, and Cosmos transit vision tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import numpy as np

from app.data_bridge import LEGACY_SHA, dem_sha_ok
from preprocessing.sewer_drainage import (
    apply_catch_basin_clogging,
    clogging_sensitivity_curve,
    sewer_state,
)
from telemetry.live_ingestion import (
    assimilate_live_observations,
    fetch_floodnet_sensors,
    fetch_noaa_pair,
    run_live_ingestion_cycle,
)
from validation.storm_archiver import archive_storm_snapshot, compute_skill_metrics
from vision.cosmos_transit_monitor import (
    DEFAULT_COSMOS_MODEL,
    CosmosTransitAnalyzer,
    IngestionStatus,
    VideoFramePacket,
    _download_youtube_mp4,
    analyze_video_frames,
    annotate_frame_rgb,
    ensure_vision_deps,
    extract_video_frames,
    ingest_youtube_or_video,
    list_cosmos_models,
    list_incident_video_presets,
    list_transit_cameras,
    resolve_cosmos_model,
    scale_cosmos_bbox_1024_to_pixels,
    write_synthetic_flood_mp4,
)
import inspect
from viz.webgl_flood_map import build_map_html, map_html_has_decision_desk_layers

ROOT = Path(__file__).resolve().parents[1]



@pytest.fixture(autouse=True)
def _legacy_offline_cosmos(monkeypatch):
    """This module deliberately exercises the offline deterministic/synthetic Cosmos presets and the
    JSON-injection hook. They are env-gated off in production (see test_zero_placeholders.py)."""
    monkeypatch.setenv("COSMOS_ALLOW_DETERMINISTIC", "1")
    monkeypatch.setenv("COSMOS_ALLOW_SYNTHETIC", "1")
    monkeypatch.setenv("COSMOS_ALLOW_MOCK", "1")

def test_noaa_floodnet_and_cressman_assimilation() -> None:
    tides = fetch_noaa_pair(hour=14, allow_network=False)
    assert "battery" in tides and tides["battery"].station_id == "8518750"
    assert "kings_point" in tides and tides["kings_point"].residual_m > 0.2
    floodnet = fetch_floodnet_sensors(hour=14, allow_network=False)
    assert len(floodnet) >= 6
    assert all(fn.observed_depth_m >= 0.0 for fn in floodnet)
    # Prior intentionally biased low vs observations
    prior = np.full((64, 96), 0.05, dtype=np.float32)
    result = assimilate_live_observations(
        prior,
        floodnet=floodnet,
        tides=list(tides.values()),
        bounds={"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92},
    )
    assert result.n_obs >= 6
    assert result.rmse_assimilated < result.rmse_prior
    assert result.h_assimilated.shape == prior.shape
    cycle = run_live_ingestion_cycle(prior, hour=14, allow_network=False)
    assert "RMSE" in cycle["rmse_badge"]
    assert cycle["assimilation"]["improved"] is True


def test_sewer_clogging_ponding_increases() -> None:
    depth = np.full((48, 64), 0.08, dtype=np.float32)
    s0 = apply_catch_basin_clogging(depth, blockage_pct=0, rain_mm_hr=40.0)
    s30 = apply_catch_basin_clogging(depth, blockage_pct=30, rain_mm_hr=40.0)
    s60 = apply_catch_basin_clogging(depth, blockage_pct=60, rain_mm_hr=40.0)
    assert s0["mean_delta_m"] <= s30["mean_delta_m"] <= s60["mean_delta_m"]
    assert float(np.mean(s0["depth_adjusted"])) <= float(np.mean(s30["depth_adjusted"]))
    assert float(np.mean(s30["depth_adjusted"])) <= float(np.mean(s60["depth_adjusted"]))
    assert sewer_state(60).cn_sewer_adjusted > sewer_state(0).cn_sewer_adjusted
    curve = clogging_sensitivity_curve(depth, rain_mm_hr=35.0)
    assert curve["0"]["mean_depth_m"] <= curve["30"]["mean_depth_m"] <= curve["60"]["mean_depth_m"]


def test_storm_archival_csi_brier() -> None:
    floodnet = [fn.to_dict() for fn in fetch_floodnet_sensors(hour=14, allow_network=False)]
    for row in floodnet:
        row["forecast_m"] = max(0.0, float(row["observed_depth_m"]) * 0.8)
    tides = {k: v.to_dict() for k, v in fetch_noaa_pair(hour=14, allow_network=False).items()}
    analyzer = CosmosTransitAnalyzer(prefer_live=False)
    cosmos = analyzer.detections_for_assimilation(hour=14)
    arch = archive_storm_snapshot(
        "ida_2021",
        root=ROOT,
        sewer_blockage_pct=30,
        floodnet=floodnet,
        tides=tides,
        cosmos=cosmos,
        timestamp="test_telemetry",
    )
    dest = Path(arch["path"])
    assert (dest / "manifest.json").exists()
    assert (dest / "residuals.csv").exists()
    assert (dest / "calibration_weights.json").exists()
    assert arch["manifest"]["dem_sha"] == LEGACY_SHA
    m = arch["metrics"]
    assert "rmse" in m and "mae" in m and "bias" in m
    assert "0.15" in m["csi"] and "0.50" in m["csi"]
    assert 0.0 <= m["brier_score"] <= 1.0
    skill = compute_skill_metrics([0.2, 0.6, 0.1], [0.25, 0.55, 0.0])
    assert skill["n"] == 3 and skill["rmse"] >= 0.0


def test_cosmos_reason2_transit_and_assimilation() -> None:
    cams = list_transit_cameras()
    assert len(cams) >= 9
    routes = {c["route"] for c in cams}
    assert "B61" in routes and "Q44-SBS" in routes and "M15-SBS" in routes
    analyzer = CosmosTransitAnalyzer(prefer_live=False)
    det = analyzer.analyze("B61-carroll", hour=14)
    assert det.estimated_depth_m > 0.05
    assert det.hazard_class in {"EARLY_PONDING", "CURB_OVERTOP", "ROUTE_IMPASSABLE", "CLEAR"}
    assert "Cosmos Reason 2" in det.chain_of_thought or "Water" in det.chain_of_thought
    assert det.bboxes
    # Standing water appears before peak closure hour on timeline
    tl = analyzer.timeline("B61-carroll")
    wet = [r for r in tl if r["estimated_depth_m"] >= 0.05]
    assert wet and wet[0]["hour"] <= 14
    cosmos = analyzer.detections_for_assimilation(hour=14)
    assert cosmos
    prior = np.full((48, 64), 0.04, dtype=np.float32)
    result = assimilate_live_observations(prior, cosmos=cosmos)
    assert result.n_obs >= 1
    assert result.rmse_assimilated <= result.rmse_prior + 1e-6
    pins = analyzer.map_pins_geojson(hour=14)
    assert pins["features"]


def test_cockpit_wires_cosmos_and_telemetry_layers() -> None:
    from app.data_bridge import SceneConfig, load_product_scene, scene_to_dict

    scene = scene_to_dict(load_product_scene(SceneConfig(hour=14, allow_synthetic=False)))
    analyzer = CosmosTransitAnalyzer(prefer_live=False)
    scene["cosmos_vision"] = analyzer.map_pins_geojson(hour=14)
    scene["live_telemetry"] = {"rmse_badge": "RMSE 0.200 → 0.080 m"}
    html = build_map_html(scene, height_px=820)
    assert "tog-cosmos" in html and "drawCosmosVision" in html
    assert "cosmos_vision" in html
    assert map_html_has_decision_desk_layers(html)
    assert dem_sha_ok()
    assert LEGACY_SHA.startswith("854232ba") and LEGACY_SHA.endswith("f48c")
    assert "data/source" in (ROOT / ".gitignore").read_text()
    dash = (ROOT / "src" / "app" / "dashboard.py").read_text(encoding="utf-8")
    assert "Paste YouTube URL of NYC street/subway flooding" in dash
    assert "Assimilate Detected Water Depth into SFINCS Nowcast" in dash
    assert "Download & Analyze Video" in dash
    assert "Frame Filmstrip" in dash
    assert "Video Timestamp Scrubber" in dash
    assert "Curated NYC Incident Video Presets" in dash
    assert "IngestionStatus" in dash


def test_youtube_mp4_ingest_annotation_and_sfincs_assimilation(tmp_path: Path, monkeypatch) -> None:
    """Offline YouTube/MP4 path: IngestionStatus → frames → VLM JSON → structured cards → assimilate."""
    deps = ensure_vision_deps()
    assert deps["cv2"] is True

    from vision.cosmos_reason2_vlm import normalize_vlm_frame_result

    def _fake_infer(rgb: np.ndarray) -> dict:
        return normalize_vlm_frame_result(
            {
                "is_outdoor_street_or_transit_infrastructure": True,
                "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
                "floodwater_visible_on_ground": True,
                "estimated_water_depth_m": 0.42,
                "water_bbox_norm": [0.52, 0.1, 0.76, 0.9],
                "scene_summary": "Outdoor street floodwater on asphalt",
            }
        )

    monkeypatch.setattr("vision.cosmos_reason2_vlm.infer_frame_flood_json", _fake_infer)

    # Resilient yt-dlp format cascade must be present (adaptive AV + video-only retry)
    src = inspect.getsource(_download_youtube_mp4)
    assert "bv*[height<=720]+ba" in src
    assert "bv*[height<=720]/bv*/b" in src or "bv*[height<=720]" in src
    assert "web_embedded" in src and "tv_samsung" in src

    mp4 = tmp_path / "nyc_flood_test.mp4"
    write_synthetic_flood_mp4(mp4, n_frames=24, fps=6.0, peak_depth_hint=0.48, seed=42)
    assert mp4.exists() and mp4.stat().st_size > 1000

    frames = extract_video_frames(mp4, max_frames=8, burn_timestamp=True)
    assert 4 <= len(frames) <= 8
    assert frames[0].rgb.ndim == 3 and frames[0].rgb.shape[2] == 3
    assert frames[0].timestamp_label.endswith("s")
    assert frames[0].timestamp_label.startswith("00:")
    assert ":" in frames[-1].timestamp_label
    # Burned timestamp bar must alter bottom rows vs a no-burn extract
    bare = extract_video_frames(mp4, max_frames=8, burn_timestamp=False)
    assert not np.array_equal(frames[0].rgb[-10:], bare[0].rgb[-10:])

    ingest = ingest_youtube_or_video(str(mp4), cache_dir=tmp_path / "cache", max_frames=6)
    assert ingest["n_frames"] == 6
    assert ingest["source_kind"] == "local_mp4"
    assert ingest["source_type"] == "uploaded_mp4"
    status = ingest["ingestion_status"]
    assert isinstance(status, IngestionStatus)
    assert status.source_type == "uploaded_mp4"
    assert status.total_frames_extracted == 6
    assert "x" in status.resolution and status.resolution != "0x0"
    assert status.fps_sampled == 4.0
    assert status.error_reason is None
    assert status.cache_path
    assert "UPLOADED MP4" in status.banner_text()
    # Cache hit should be fast
    t_hit = ingest_youtube_or_video(str(mp4), cache_dir=tmp_path / "cache", max_frames=6)
    assert t_hit["elapsed_ms"] < 500.0
    assert t_hit["n_frames"] == 6

    # Bad / unreachable URL must surface explicit error_reason (never silent)
    bad = ingest_youtube_or_video(
        "https://www.youtube.com/watch?v=this_is_not_a_real_video_zzzz",
        cache_dir=tmp_path / "cache_bad",
        max_frames=4,
    )
    bad_status = bad["ingestion_status"]
    assert isinstance(bad_status, IngestionStatus)
    assert bad_status.source_type == "fallback_synthetic"
    assert bad_status.error_reason
    assert bad_status.total_frames_extracted >= 2
    assert "FALLBACK" in bad_status.banner_text()

    # Preset path uses synthetic fallback offline (no network YouTube)
    preset = list_incident_video_presets()[0]
    preset_ingest = ingest_youtube_or_video(preset["id"], cache_dir=tmp_path / "cache_preset", max_frames=4)
    assert preset_ingest["n_frames"] >= 2
    assert preset_ingest["source_kind"] in {"preset_synthetic", "synthetic_fallback", "youtube"}
    assert preset_ingest["source_type"] in {"fallback_synthetic", "youtube_live", "youtube_cached"}

    dets = analyze_video_frames(ingest, camera_id="B61-carroll", hour=14, prefer_live=False)
    assert len(dets) == ingest["n_frames"]
    assert all(d.estimated_depth_m >= 0.0 for d in dets)
    assert any(d.bboxes for d in dets)
    assert any(d.preview_png_b64 and len(d.preview_png_b64) > 100 for d in dets)
    assert any(d.raw_frame_png_b64 for d in dets)
    assert any(d.annotated_frame_b64 and len(d.annotated_frame_b64) > 100 for d in dets)
    assert "Cosmos Reason 2" in (dets[0].chain_of_thought or "") or "water" in (dets[0].chain_of_thought or "").lower()
    # Structured Physical AI cards + CoT on every frame
    for d in dets:
        assert d.scene and "roadway_geometry" in d.scene
        assert d.water and "estimated_depth_m" in d.water and "surface_coverage_pct" in d.water
        assert d.safety_hazard and "transit_route_passability" in d.safety_hazard
        assert d.mechanism and "root_cause" in d.mechanism
        assert d.reasoning_trace and "<think>" in d.reasoning_trace
        assert d.raw_frame_png_b64 and d.annotated_frame_b64
        # Annotated must differ from raw (bounding-box overlays)
        assert d.raw_frame_png_b64 != d.annotated_frame_b64

    # Annotation mutates a real frame with HUD labels
    ann = annotate_frame_rgb(
        frames[-1].rgb,
        depth_m=0.24,
        confidence=0.94,
        bboxes=[{"label": "standing_water", "x1": 40, "y1": 180, "x2": 600, "y2": 340, "score": 0.94}],
        hazard="CURB_OVERTOP",
        tire_submersion_pct=38.0,
        curb_overtopped=True,
        timestamp_label="00:12.0s",
    )
    assert ann.shape == frames[-1].rgb.shape
    assert not np.array_equal(ann, frames[-1].rgb)

    analyzer = CosmosTransitAnalyzer(prefer_live=False)
    result = analyzer.ingest_and_analyze_video(
        str(mp4), camera_id="B61-carroll", hour=14, max_frames=5, cache_dir=tmp_path / "cache2"
    )
    assert result["peak_depth_m"] >= 0.0
    assert result.get("ingestion_banner")
    assert isinstance(result.get("worst_frame_index"), int)
    assert isinstance(result.get("best_flood_frame_index"), int)
    assert result.get("best_flood_frame_index") == result.get("worst_frame_index")
    assert result.get("source_type") == "uploaded_mp4"
    cosmos_obs = analyzer.video_detections_for_assimilation(result["detections"])
    assert cosmos_obs
    prior = np.full((48, 64), 0.03, dtype=np.float32)
    assim = assimilate_live_observations(prior, cosmos=cosmos_obs)
    assert assim.n_obs >= 1
    assert assim.rmse_assimilated <= assim.rmse_prior + 1e-6
    cycle = run_live_ingestion_cycle(prior, hour=14, cosmos=cosmos_obs, allow_network=False)
    assert "RMSE" in cycle["rmse_badge"] or cycle["assimilation"]["n_obs"] >= 1


def test_cosmos_reason2_8b_and_cosmos3_model_routing_and_1024_boxes(tmp_path: Path) -> None:
    """Cosmos-Reason2-2B default (24 GB) / Cosmos3-Edge / 8B NIM routing + 0–1024 bbox scaling."""
    assert DEFAULT_COSMOS_MODEL == "nvidia/Cosmos-Reason2-2B"
    models = {m["id"]: m for m in list_cosmos_models()}
    assert "nvidia/Cosmos-Reason2-2B" in models
    assert "nvidia/Cosmos-Reason2-8B" in models
    assert "nvidia/Cosmos3-Edge" in models
    assert "nvidia/Cosmos3-Nano" in models
    assert "grounded-cv-fast" in models

    mid2, meta2 = resolve_cosmos_model("nvidia/Cosmos-Reason2-2B")
    assert mid2 == "nvidia/Cosmos-Reason2-2B"
    assert meta2["badge"] == "Cosmos-Reason2-2B"
    assert meta2["params_b"] == 2

    mid8, meta8 = resolve_cosmos_model("nvidia/Cosmos-Reason2-8B")
    assert mid8 == "nvidia/Cosmos-Reason2-8B"
    assert meta8["badge"] == "Cosmos-Reason2-8B"
    assert meta8["params_b"] == 8

    mid_edge, meta_edge = resolve_cosmos_model("cosmos3-edge")
    assert mid_edge == "nvidia/Cosmos3-Edge"
    assert "Edge" in str(meta_edge["badge"])

    mid_alias, _ = resolve_cosmos_model("reason2-2b")
    assert mid_alias == "nvidia/Cosmos-Reason2-2B"

    # 0–1024 → pixels on a 1280×720 frame
    scaled = scale_cosmos_bbox_1024_to_pixels(
        {
            "label": "standing_water",
            "x1": 100,
            "y1": 400,
            "x2": 900,
            "y2": 900,
            "score": 0.91,
            "coord_space": "1024",
        },
        width=1280,
        height=720,
    )
    assert scaled is not None
    assert scaled["coord_space"] == "pixels"
    assert scaled["x1"] == int(round(100 / 1024 * 1280))
    assert scaled["y1"] == int(round(400 / 1024 * 720))
    assert scaled["x2"] == int(round(900 / 1024 * 1280))
    assert scaled["y2"] == int(round(900 / 1024 * 720))
    assert scaled["label"] == "standing_water"

    # Broadcast bug / PIX11 lower-third must be rejected
    bug = scale_cosmos_bbox_1024_to_pixels(
        {"label": "PIX11.COM watermark", "x1": 50, "y1": 900, "x2": 980, "y2": 1010, "coord_space": "1024"},
        width=1280,
        height=720,
    )
    assert bug is None

    mp4 = tmp_path / "cosmos_model_route.mp4"
    write_synthetic_flood_mp4(mp4, n_frames=16, fps=6.0, peak_depth_hint=0.4, seed=7)
    a8 = CosmosTransitAnalyzer(prefer_live=False, cosmos_model="nvidia/Cosmos-Reason2-8B")
    r8 = a8.ingest_and_analyze_video(
        str(mp4), camera_id="B61-carroll", hour=14, max_frames=4, cache_dir=tmp_path / "c8", model_id="nvidia/Cosmos-Reason2-8B"
    )
    assert r8["model_id"] == "nvidia/Cosmos-Reason2-8B"
    assert r8.get("model_badge")
    assert r8["detections"]

    a_edge = CosmosTransitAnalyzer(prefer_live=False, cosmos_model="nvidia/Cosmos3-Edge")
    r_edge = a_edge.ingest_and_analyze_video(
        str(mp4),
        camera_id="B61-carroll",
        hour=14,
        max_frames=4,
        cache_dir=tmp_path / "cedge",
        model_id="nvidia/Cosmos3-Edge",
    )
    assert r_edge["model_id"] == "nvidia/Cosmos3-Edge"

    # Annotate with explicit 0–1024 boxes + model badge
    rgb = np.zeros((720, 1280, 3), dtype=np.uint8)
    rgb[:] = (40, 50, 60)
    ann = annotate_frame_rgb(
        rgb,
        depth_m=0.35,
        confidence=0.9,
        bboxes=[
            {
                "label": "standing_water",
                "x1": 120,
                "y1": 450,
                "x2": 880,
                "y2": 950,
                "score": 0.92,
                "coord_space": "1024",
            }
        ],
        hazard="CURB_OVERTOP",
        model_badge="Cosmos-Reason2-8B",
    )
    assert ann.shape == rgb.shape
    assert not np.array_equal(ann, rgb)


def _make_indoor_reporter_frame(h: int = 720, w: int = 1280) -> np.ndarray:
    """Flat cabin / studio frame + red lower-third chyron (must not hallucinate street flood)."""
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    # Soft warm interior lighting — low variance, no sky/horizon
    rgb[:, :] = (48, 42, 38)
    rgb[int(h * 0.15) : int(h * 0.55), int(w * 0.30) : int(w * 0.70)] = (72, 58, 52)
    # Red news banner / lower-third (would pollute color stats without mask)
    rgb[int(h * 0.82) :, :] = (200, 24, 32)
    rgb[int(h * 0.82) : int(h * 0.90), int(w * 0.05) : int(w * 0.55)] = (220, 30, 40)
    return rgb


def test_cosmos_indoor_reporter_cutaway_never_hallucinates_flood(monkeypatch) -> None:
    """Studio / cabin frames → REJECTED_NON_STREET with zero blue overlay (VLM JSON gate)."""
    ensure_vision_deps()
    from vision.cosmos_reason2_vlm import normalize_vlm_frame_result

    indoor = _make_indoor_reporter_frame()

    def _fake_infer(rgb: np.ndarray) -> dict:
        # Simulate Cosmos-Reason2-2B rejecting studio/cabin frames
        mean = float(np.mean(rgb[: int(rgb.shape[0] * 0.3)]))
        if mean < 90:  # dark/warm interior
            return normalize_vlm_frame_result(
                {
                    "is_outdoor_street_or_transit_infrastructure": False,
                    "is_tv_studio_or_vehicle_interior_or_anchor_closeup": True,
                    "floodwater_visible_on_ground": False,
                    "estimated_water_depth_m": 0.0,
                    "water_bbox_norm": None,
                    "scene_summary": "TV studio / cabin reporter close-up",
                }
            )
        return normalize_vlm_frame_result(
            {
                "is_outdoor_street_or_transit_infrastructure": True,
                "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
                "floodwater_visible_on_ground": True,
                "estimated_water_depth_m": 0.32,
                "water_bbox_norm": [0.55, 0.12, 0.76, 0.88],
                "scene_summary": "Outdoor flooded street",
            }
        )

    monkeypatch.setattr("vision.cosmos_reason2_vlm.infer_frame_flood_json", _fake_infer)

    an = _fake_infer(indoor)
    assert an["status"] == "REJECTED_NON_STREET"
    assert an["detections"] == []
    assert float(an["estimated_depth_m"]) == 0.0
    assert float(an["surface_coverage_pct"]) == 0.0

    # Full analyzer path over a mixed filmstrip: indoor + exterior flood
    exterior = np.zeros((720, 1280, 3), dtype=np.uint8)
    exterior[: int(720 * 0.28), :] = (110, 140, 190)  # sky
    exterior[int(720 * 0.45) :, :] = (40, 70, 95)

    packets = [
        VideoFramePacket(index=0, timestamp_s=0.0, timestamp_label="00:00.0s", rgb=indoor),
        VideoFramePacket(index=1, timestamp_s=1.0, timestamp_label="00:01.0s", rgb=exterior),
        VideoFramePacket(index=2, timestamp_s=29.4, timestamp_label="00:29.4s", rgb=indoor),
    ]
    dets = analyze_video_frames(
        packets, camera_id="B61-carroll", hour=14, prefer_live=False, model_id="nvidia/Cosmos-Reason2-2B"
    )
    assert len(dets) == 3
    assert dets[0].hazard_class == "REJECTED_NON_STREET"
    assert dets[0].estimated_depth_m == 0.0
    assert dets[0].bboxes == []
    assert dets[2].hazard_class == "REJECTED_NON_STREET"
    assert dets[2].bboxes == []
    assert dets[1].estimated_depth_m > 0.0
    assert dets[1].bboxes
    # Annotated rejected frame must not invent opaque blue flood paint vs raw
    raw0 = dets[0].raw_frame_png_b64
    ann0 = dets[0].annotated_frame_b64
    assert raw0 and ann0
    for d in (dets[0], dets[2]):
        pct = float((d.water or {}).get("surface_coverage_pct") or 0.0)
        assert pct < 1.0
        assert abs(pct - 66.6) > 1.0
        assert d.bboxes == []
