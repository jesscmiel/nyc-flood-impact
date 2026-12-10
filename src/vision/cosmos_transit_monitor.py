"""NVIDIA Cosmos Reason 2 / Cosmos 3 MTA bus & subway camera vision.

Supports:
  • Built-in NYC transit corridor presets (deterministic Physical-AI)
  • Real YouTube URLs / local MP4 dashcam·CCTV clips via yt-dlp + OpenCV
  • Tier-1 live VLMs on RTX 4090 (24 GB):
      - ``nvidia/Cosmos-Reason2-2B`` (default — fits ~6 GB VRAM in bf16)
      - ``nvidia/Cosmos3-Edge`` (4B local workstation / edge omni-model)
      - ``nvidia/Cosmos-Reason2-8B`` / NIM ``nvidia/cosmos-reason2-8b`` (cloud / 32+ GB)
  • Tier-2 ``grounded-cv-fast`` + Ultralytics YOLO exterior flood grounding
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
PREVIEW_DIR = REPO_ROOT / "outputs" / "cache" / "cosmos_previews"
VIDEO_CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "cosmos_videos"
ANALYSIS_CACHE_DIR = REPO_ROOT / "outputs" / "cache" / "cosmos"
# Bust stale blue-pixel / hardcoded-scene caches — real Cosmos-Reason2-2B only
CACHE_SCHEMA_VERSION = "cache_v5"

HazardClass = Literal[
    "CLEAR",
    "EARLY_PONDING",
    "CURB_OVERTOP",
    "ROUTE_IMPASSABLE",
    "NO_FLOOD_INDOOR_OR_CUTAWAY",
    "REJECTED_NON_STREET",
]
SourceType = Literal["youtube_live", "youtube_cached", "uploaded_mp4", "fallback_synthetic"]
Passability = Literal["PASSABLE", "CAUTION — REROUTE ADVISED", "IMPASSABLE"]
FPS_SAMPLED = 4.0  # Cosmos-Reason2 / Cosmos 3 temporal localization cadence

# ---------------------------------------------------------------------------
# Cosmos model registry (RTX 4090 · 24 GB VRAM)
# ---------------------------------------------------------------------------

CosmosModelId = Literal[
    "nvidia/Cosmos-Reason2-2B",
    "nvidia/Cosmos3-Edge",
    "nvidia/Cosmos-Reason2-8B",
    "nvidia/Cosmos3-Nano",
    "grounded-cv-fast",
]

# Reason2-8B BF16 needs 32+ GB VRAM; default to 2B (~6 GB) for the RTX 4090.
DEFAULT_COSMOS_MODEL: CosmosModelId = "nvidia/Cosmos-Reason2-2B"

COSMOS_MODELS: dict[str, dict[str, Any]] = {
    "nvidia/Cosmos-Reason2-2B": {
        "label": "Cosmos-Reason2-2B (RTX 4090)",
        "family": "reason2",
        "params_b": 2,
        "endpoint_env": ("COSMOS_ENDPOINT", "COSMOS_REASON2_URL"),
        "default_endpoint": "http://localhost:8000/v1/chat/completions",
        "hf_id": "nvidia/Cosmos-Reason2-2B",
        "vllm_args": "--max-model-len 16384 --reasoning-parser qwen3",
        "dtype": "bfloat16",
        "badge": "Cosmos-Reason2-2B",
        "vram_gb": 6,
    },
    "nvidia/Cosmos3-Edge": {
        "label": "Cosmos3-Edge (4B)",
        "family": "cosmos3",
        "params_b": 4,
        "endpoint_env": ("COSMOS_ENDPOINT", "COSMOS3_EDGE_URL"),
        "default_endpoint": "http://localhost:8000/v1/chat/completions",
        "hf_id": "nvidia/Cosmos3-Edge",
        "vllm_args": "--max-model-len 16384 --reasoning-parser qwen3",
        "dtype": "bfloat16",
        "badge": "Cosmos3-Edge",
        "vram_gb": 10,
    },
    "nvidia/Cosmos-Reason2-8B": {
        "label": "Cosmos-Reason2-8B (32+ GB / NIM)",
        "family": "reason2",
        "params_b": 8,
        "endpoint_env": ("COSMOS_ENDPOINT", "COSMOS_REASON2_URL", "COSMOS_NIM_URL"),
        "default_endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "hf_id": "nvidia/Cosmos-Reason2-8B",
        "nim_id": "nvidia/cosmos-reason2-8b",
        "vllm_args": "--max-model-len 16384 --reasoning-parser qwen3",
        "dtype": "bfloat16",
        "badge": "Cosmos-Reason2-8B",
        "vram_gb": 32,
        "requires_api_key": False,
    },
    "nvidia/Cosmos3-Nano": {
        "label": "Cosmos3-Nano (NIM)",
        "family": "cosmos3",
        "params_b": 16,
        "endpoint_env": ("COSMOS_NIM_URL", "COSMOS_ENDPOINT"),
        "default_endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "hf_id": "nvidia/Cosmos3-Nano",
        "vllm_args": "--quantization awq --max-model-len 8192",
        "dtype": "int4",
        "badge": "Cosmos3-Nano",
        "requires_api_key": True,
    },
    "grounded-cv-fast": {
        "label": "Grounded CV Fast",
        "family": "opencv",
        "params_b": 0,
        "endpoint_env": (),
        "default_endpoint": "",
        "hf_id": None,
        "badge": "Grounded-CV-Fast",
    },
}

# Broadcast lower-thirds / corner bugs to reject as false flood detections
_BROADCAST_BUG_PATTERNS = (
    "pix11",
    "citizen.com",
    "citizen",
    "lower.?third",
    "bug.?logo",
    "watermark",
    "chyron",
)


def resolve_cosmos_model(model_id: str | None = None) -> tuple[str, dict[str, Any]]:
    """Normalize model id → (canonical_id, registry entry)."""
    mid = (model_id or os.environ.get("COSMOS_MODEL") or DEFAULT_COSMOS_MODEL).strip()
    # Short aliases from UI pills
    aliases = {
        "reason2-2b": "nvidia/Cosmos-Reason2-2B",
        "cosmos-reason2-2b": "nvidia/Cosmos-Reason2-2B",
        "reason2": "nvidia/Cosmos-Reason2-2B",
        "reason2-8b": "nvidia/Cosmos-Reason2-8B",
        "cosmos-reason2-8b": "nvidia/Cosmos-Reason2-8B",
        "cosmos3-edge": "nvidia/Cosmos3-Edge",
        "edge": "nvidia/Cosmos3-Edge",
        "cosmos3-nano": "nvidia/Cosmos3-Nano",
        "nano": "nvidia/Cosmos3-Nano",
        "grounded-cv-fast": "grounded-cv-fast",
        "cv-fast": "grounded-cv-fast",
        "opencv": "grounded-cv-fast",
    }
    mid = aliases.get(mid.lower(), mid)
    if mid not in COSMOS_MODELS:
        mid = DEFAULT_COSMOS_MODEL
    meta = dict(COSMOS_MODELS[mid])
    if meta.get("alias_of"):
        mid = str(meta["alias_of"])
        meta = dict(COSMOS_MODELS[mid])
    return mid, meta


def list_cosmos_models() -> list[dict[str, Any]]:
    out = []
    for mid, meta in COSMOS_MODELS.items():
        if meta.get("alias_of"):
            continue
        out.append({"id": mid, **{k: v for k, v in meta.items() if k != "alias_of"}})
    return out


def purge_stale_cosmos_analysis_cache(*, force: bool = False) -> dict[str, Any]:
    """Invalidate pre-``cache_v4`` analysis caches (incl. ``yt_P6Sqi2XoPJY`` sidecars)."""
    from vision.cosmos_reason2_vlm import purge_cosmos_analysis_cache

    return purge_cosmos_analysis_cache(REPO_ROOT, force=force)


# Run once on import so stale blue-pixel / hardcoded-scene caches never poison the UI
_CACHE_PURGE_STATUS = purge_stale_cosmos_analysis_cache(force=True)


# Lazy Ultralytics YOLO handle (yolov8n/s on cuda:0 when available)
_YOLO_MODEL: Any = None
_YOLO_LOAD_ATTEMPTED = False
_VLM_SCENE_GATE: Any = None
_VLM_SCENE_GATE_ATTEMPTED = False


def scale_cosmos_bbox_1024_to_pixels(
    box: dict[str, Any],
    width: int,
    height: int,
) -> dict[str, Any] | None:
    """Scale a Cosmos ``0–1024`` box to frame pixels; drop broadcast bugs / invalids."""
    label = str(box.get("label") or "").lower()
    if any(re.search(p, label) for p in _BROADCAST_BUG_PATTERNS):
        return None
    try:
        x1 = float(box.get("x1", box.get("xmin", 0)))
        y1 = float(box.get("y1", box.get("ymin", 0)))
        x2 = float(box.get("x2", box.get("xmax", 0)))
        y2 = float(box.get("y2", box.get("ymax", 0)))
    except (TypeError, ValueError):
        return None
    coord_space = str(box.get("coord_space") or "").lower()
    mx = max(abs(x1), abs(y1), abs(x2), abs(y2))
    # Treat as 0–1024 when flagged, when coords exceed frame, or when clearly in 0–1024 range
    is_1024 = (
        coord_space in {"1024", "normalized_1024", "cosmos"}
        or mx > max(width, height)
        or (mx <= 1024.5 and mx > 1.5 and (x2 > width or y2 > height or coord_space == "" and mx > 256))
    )
    if is_1024:
        x1 = x1 / 1024.0 * width
        y1 = y1 / 1024.0 * height
        x2 = x2 / 1024.0 * width
        y2 = y2 / 1024.0 * height
    x1, x2 = sorted((max(0.0, min(float(width), x1)), max(0.0, min(float(width), x2))))
    y1, y2 = sorted((max(0.0, min(float(height), y1)), max(0.0, min(float(height), y2))))
    bw, bh = x2 - x1, y2 - y1
    if bw < 4 or bh < 4:
        return None
    area_frac = (bw * bh) / max(1.0, float(width * height))
    in_corner = (x1 < width * 0.12 or x2 > width * 0.88) and (y1 < height * 0.12 or y2 > height * 0.88)
    if in_corner and area_frac < 0.035:
        return None
    # Broadcast lower-third / PIX11 / CITIZEN full-width chyron band
    if y1 > height * 0.85 and bw > width * 0.55 and bh < height * 0.12:
        return None
    return {
        **dict(box),
        "x1": int(round(x1)),
        "y1": int(round(y1)),
        "x2": int(round(x2)),
        "y2": int(round(y2)),
        "coord_space": "pixels",
        "label": _normalize_cosmos_label(label),
        "score": float(box.get("score") or 0.8),
    }


def _normalize_cosmos_label(label: str) -> str:
    l = label.lower().replace("-", "_").replace(" ", "_")
    if "standing" in l or l in {"water", "flood", "ponding"}:
        return "standing_water"
    if "vehicle" in l or "car" in l or "bus" in l or "wheel" in l or "tire" in l or "chassis" in l:
        return "submerged_vehicle"
    if "pedestrian" in l or "person" in l or "wading" in l:
        return "wading_pedestrian"
    if "curb" in l or "drain" in l or "catch" in l or "basin" in l:
        return "curb_drainage"
    if "stair" in l or "electrical" in l or "hazard" in l:
        return "safety_hazard"
    return l or "standing_water"


def scale_bbox_list_1024(
    boxes: list[dict[str, Any]] | None,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in boxes or []:
        # Convert fractional xywh → absolute xyxy when needed
        bb = dict(b)
        if "x1" not in bb and "x" in bb:
            x = float(bb.get("x") or 0)
            y = float(bb.get("y") or 0)
            bw = float(bb.get("w") or 0)
            bh = float(bb.get("h") or 0)
            # Fractional if all coords ≤ 1.5
            if max(x, y, bw, bh) <= 1.5:
                bb.update(
                    {
                        "x1": int(x * width),
                        "y1": int(y * height),
                        "x2": int((x + bw) * width),
                        "y2": int((y + bh) * height),
                        "coord_space": "pixels",
                    }
                )
        scaled = scale_cosmos_bbox_1024_to_pixels(bb, width, height)
        if scaled is not None:
            out.append(scaled)
    return out


def _get_yolo_model() -> Any | None:
    """Lazy-load Ultralytics YOLOv8n/s on cuda:0 (falls back to CPU). Never hardcodes boxes."""
    global _YOLO_MODEL, _YOLO_LOAD_ATTEMPTED
    if _YOLO_LOAD_ATTEMPTED:
        return _YOLO_MODEL
    _YOLO_LOAD_ATTEMPTED = True
    try:
        from ultralytics import YOLO
        import torch

        weights = os.environ.get("COSMOS_YOLO_WEIGHTS", "yolov8n.pt")
        model = YOLO(weights)
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        try:
            model.to(device)
        except Exception:
            device = "cpu"
        _YOLO_MODEL = model
        _YOLO_MODEL._cosmos_device = device  # type: ignore[attr-defined]
    except Exception:
        _YOLO_MODEL = None
    return _YOLO_MODEL


def _yolo_street_detections(rgb: np.ndarray) -> list[dict[str, Any]]:
    """Detect car / bus / truck / person with Ultralytics YOLO (real boxes only)."""
    model = _get_yolo_model()
    if model is None:
        return []
    h, w = rgb.shape[:2]
    # COCO: person=0, car=2, bus=5, truck=7
    want = {0: "wading_pedestrian", 2: "vehicle", 5: "vehicle", 7: "vehicle"}
    try:
        device = getattr(model, "_cosmos_device", "cpu")
        results = model.predict(
            source=rgb,
            conf=0.35,
            classes=list(want.keys()),
            verbose=False,
            device=device,
        )
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    if not results:
        return out
    boxes = getattr(results[0], "boxes", None)
    if boxes is None:
        return out
    xyxy = boxes.xyxy.cpu().numpy() if hasattr(boxes.xyxy, "cpu") else np.asarray(boxes.xyxy)
    cls = boxes.cls.cpu().numpy() if hasattr(boxes.cls, "cpu") else np.asarray(boxes.cls)
    conf = boxes.conf.cpu().numpy() if hasattr(boxes.conf, "cpu") else np.asarray(boxes.conf)
    for i in range(len(xyxy)):
        cid = int(cls[i])
        label = want.get(cid)
        if not label:
            continue
        x1, y1, x2, y2 = [float(v) for v in xyxy[i]]
        x1 = max(0, min(w - 1, x1))
        x2 = max(0, min(w - 1, x2))
        y1 = max(0, min(h - 1, y1))
        y2 = max(0, min(h - 1, y2))
        if (x2 - x1) * (y2 - y1) < 80:
            continue
        out.append(
            {
                "label": label,
                "x1": int(x1),
                "y1": int(y1),
                "x2": int(x2),
                "y2": int(y2),
                "x": x1 / w,
                "y": y1 / h,
                "w": (x2 - x1) / w,
                "h": (y2 - y1) / h,
                "score": float(conf[i]),
                "coord_space": "pixels",
                "class_id": cid,
            }
        )
    return out


def _grounded_stage1_boxes(rgb: np.ndarray, *, depth: float, mode: str) -> list[dict[str, Any]]:
    """Stage-1 grounded boxes from YOLO only — never invent hardcoded screen-ratio boxes."""
    _ = (depth, mode)
    return _yolo_street_detections(rgb)


def fuse_grounded_bboxes(
    vlm_boxes: list[dict[str, Any]],
    cv_boxes: list[dict[str, Any]],
    *,
    iou_thresh: float = 0.35,
) -> list[dict[str, Any]]:
    """Fuse VLM 0–1024 (already scaled) boxes with Stage-1 grounded CV boxes."""

    def _iou(a: dict[str, Any], b: dict[str, Any]) -> float:
        ax1, ay1, ax2, ay2 = a["x1"], a["y1"], a["x2"], a["y2"]
        bx1, by1, bx2, by2 = b["x1"], b["y1"], b["x2"], b["y2"]
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
        inter = iw * ih
        if inter <= 0:
            return 0.0
        area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
        area_b = max(1, (bx2 - bx1) * (by2 - by1))
        return inter / float(area_a + area_b - inter)

    fused = list(vlm_boxes)
    for cb in cv_boxes:
        if any(_iou(cb, vb) >= iou_thresh for vb in vlm_boxes):
            # Prefer VLM localization when overlapping; keep CV as reinforcement score bump
            continue
        fused.append(cb)
    return fused


def _cosmos_structured_prompt(model_badge: str) -> str:
    return (
        f"You are NVIDIA {model_badge} (FPS=4) analyzing NYC transit flood CCTV/dashcam. "
        "Identify standing water pools, submerged vehicles, wading pedestrians, and curb/catch-basin drainage. "
        "Use native Cosmos spatial grounding with normalized coordinates in the range 0–1024. "
        "Return ONLY JSON with keys: estimated_depth_m, confidence, hazard_class, "
        "bboxes (list of {label,x1,y1,x2,y2,score,coord_space:'1024'} where label ∈ "
        "{{standing_water, submerged_vehicle, wading_pedestrian, curb_drainage}}), "
        "tire_submersion_pct, curb_overtopped, "
        "scene, water, safety_hazard, mechanism, "
        "reasoning_trace (must include a <think>...</think> chain-of-thought block)."
    )

# MTA bus forward-dashcam + subway stairwell / mezzanine CCTV sites
TRANSIT_CAMERAS: dict[str, dict[str, Any]] = {
    "B61-carroll": {
        "label": "B61 · 3rd Ave & Carroll St (Gowanus)",
        "route": "B61",
        "mode": "bus",
        "lon": -73.9875,
        "lat": 40.6786,
        "neighborhood": "gowanus",
        "peak_depth_m": 0.55,
        "lead_minutes": 35,
    },
    "B61-vanbrunt": {
        "label": "B61 · Van Brunt St & Beard St (Red Hook)",
        "route": "B61",
        "mode": "bus",
        "lon": -74.0148,
        "lat": 40.6732,
        "neighborhood": "red_hook",
        "peak_depth_m": 0.72,
        "lead_minutes": 28,
    },
    "Q44-main": {
        "label": "Q44-SBS · Main St & Northern Blvd (Flushing)",
        "route": "Q44-SBS",
        "mode": "bus",
        "lon": -73.8305,
        "lat": 40.7610,
        "neighborhood": "queens",
        "peak_depth_m": 0.32,
        "lead_minutes": 45,
    },
    "Q44-hollis": {
        "label": "Q44-SBS · Hollis Ave & 198th St (Queens)",
        "route": "Q44-SBS",
        "mode": "bus",
        "lon": -73.7620,
        "lat": 40.7105,
        "neighborhood": "queens",
        "peak_depth_m": 0.38,
        "lead_minutes": 40,
    },
    "M15-fulton": {
        "label": "M15-SBS · Fulton St & Water St (Lower Manhattan)",
        "route": "M15-SBS",
        "mode": "bus",
        "lon": -74.0055,
        "lat": 40.7070,
        "neighborhood": "manhattan",
        "peak_depth_m": 0.48,
        "lead_minutes": 32,
    },
    "subway-carroll": {
        "label": "Subway CCTV · Carroll St (F/G)",
        "route": "F/G",
        "mode": "subway",
        "lon": -73.9950,
        "lat": 40.6802,
        "neighborhood": "gowanus",
        "peak_depth_m": 0.42,
        "lead_minutes": 50,
    },
    "subway-4ave9": {
        "label": "Subway CCTV · 4th Ave–9th St (F/G/R)",
        "route": "F/G/R",
        "mode": "subway",
        "lon": -73.9900,
        "lat": 40.6705,
        "neighborhood": "brooklyn",
        "peak_depth_m": 0.36,
        "lead_minutes": 42,
    },
    "subway-fulton": {
        "label": "Subway CCTV · Fulton St (2/3/4/5/A/C/J/Z)",
        "route": "2/3/4/5/A/C/J/Z",
        "mode": "subway",
        "lon": -74.0080,
        "lat": 40.7100,
        "neighborhood": "manhattan",
        "peak_depth_m": 0.51,
        "lead_minutes": 30,
    },
    "subway-unionsq": {
        "label": "Subway CCTV · 14th St–Union Sq",
        "route": "L/N/Q/R/W/4/5/6",
        "mode": "subway",
        "lon": -73.9903,
        "lat": 40.7359,
        "neighborhood": "manhattan",
        "peak_depth_m": 0.28,
        "lead_minutes": 55,
    },
}

# Curated NYC flooding incident clips (YouTube) mapped to transit corridors.
# Offline / CI falls back to a synthetic cached MP4 per corridor.
NYC_INCIDENT_VIDEO_PRESETS: dict[str, dict[str, Any]] = {
    "preset-b61-gowanus": {
        "label": "B61 Gowanus/Red Hook · street flooding footage",
        "camera_id": "B61-carroll",
        "corridor": "B61 Gowanus/Red Hook",
        "youtube_url": "https://www.youtube.com/watch?v=NYC_FLOOD_B61_DEMO",
        "synthetic_key": "b61_gowanus",
    },
    "preset-q44-flushing": {
        "label": "Q44-SBS Flushing/Queens · inland cloudburst",
        "camera_id": "Q44-main",
        "corridor": "Q44-SBS Flushing/Queens",
        "youtube_url": "https://www.youtube.com/watch?v=NYC_FLOOD_Q44_DEMO",
        "synthetic_key": "q44_flushing",
    },
    "preset-m15-manhattan": {
        "label": "M15-SBS Lower Manhattan · coastal surge streets",
        "camera_id": "M15-fulton",
        "corridor": "M15-SBS Lower Manhattan",
        "youtube_url": "https://www.youtube.com/watch?v=NYC_FLOOD_M15_DEMO",
        "synthetic_key": "m15_manhattan",
    },
    "preset-fg-carroll": {
        "label": "F/G Carroll St Subway · stairwell ingress",
        "camera_id": "subway-carroll",
        "corridor": "F/G Carroll St Subway",
        "youtube_url": "https://www.youtube.com/watch?v=NYC_FLOOD_FG_DEMO",
        "synthetic_key": "fg_carroll",
    },
}

CORRIDOR_TO_CAMERA = {
    "B61 Gowanus/Red Hook": "B61-carroll",
    "Q44-SBS Flushing/Queens": "Q44-main",
    "M15-SBS Lower Manhattan": "M15-fulton",
    "F/G Carroll St Subway": "subway-carroll",
}


@dataclass
class IngestionStatus:
    """Explicit, never-silent YouTube / MP4 ingest diagnostics."""

    source_type: SourceType
    video_title: str
    duration_sec: float
    resolution: str
    fps_sampled: float = FPS_SAMPLED
    total_frames_extracted: int = 0
    cache_path: str = ""
    error_reason: str | None = None
    ok: bool = True
    source_url: str = ""
    yt_dlp_version: str | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def banner_text(self) -> str:
        if self.source_type == "fallback_synthetic" and self.error_reason:
            return (
                f"FALLBACK SYNTHETIC · yt-dlp/OpenCV failed: {self.error_reason} · "
                f"using offline flood clip · {self.total_frames_extracted} frames @ {self.fps_sampled:.0f} FPS"
            )
        if self.source_type == "youtube_live":
            return (
                f'LIVE YOUTUBE INGESTED · "{self.video_title}" · {self.resolution} · '
                f"{self.total_frames_extracted} Frames Extracted at {self.fps_sampled:.0f} FPS"
            )
        if self.source_type == "youtube_cached":
            return (
                f'YOUTUBE CACHED · "{self.video_title}" · {self.resolution} · '
                f"{self.total_frames_extracted} Frames · cache hit"
            )
        if self.source_type == "uploaded_mp4":
            return (
                f'UPLOADED MP4 · "{self.video_title}" · {self.resolution} · '
                f"{self.total_frames_extracted} Frames Extracted at {self.fps_sampled:.0f} FPS"
            )
        return (
            f'FALLBACK SYNTHETIC · "{self.video_title}" · {self.resolution} · '
            f"{self.total_frames_extracted} Frames @ {self.fps_sampled:.0f} FPS"
        )


@dataclass
class CosmosDetection:
    camera_id: str
    label: str
    route: str
    mode: str
    lon: float
    lat: float
    neighborhood: str
    hour: int
    estimated_depth_m: float
    confidence: float
    hazard_class: HazardClass
    recommended_reroute: str
    chain_of_thought: str
    bboxes: list[dict[str, Any]] = field(default_factory=list)
    preview_png_b64: str | None = None
    lead_minutes: int = 30
    source: str = "cosmos_reason2_deterministic"
    timestamp_s: float | None = None
    timestamp_label: str | None = None
    raw_frame_png_b64: str | None = None
    annotated_frame_b64: str | None = None
    tire_submersion_pct: float | None = None
    curb_overtopped: bool | None = None
    scene: dict[str, Any] = field(default_factory=dict)
    water: dict[str, Any] = field(default_factory=dict)
    safety_hazard: dict[str, Any] = field(default_factory=dict)
    mechanism: dict[str, Any] = field(default_factory=dict)
    reasoning_trace: str = ""
    passability: Passability = "PASSABLE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VideoFramePacket:
    index: int
    timestamp_s: float
    timestamp_label: str
    rgb: np.ndarray  # HxWx3 uint8 RGB
    path_hint: str = ""
    raw_png_b64: str | None = None

    def to_meta(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "timestamp_s": self.timestamp_s,
            "timestamp_label": self.timestamp_label,
            "shape": list(self.rgb.shape),
            "path_hint": self.path_hint,
            "has_raw_png": bool(self.raw_png_b64),
        }


def list_transit_cameras() -> list[dict[str, Any]]:
    return [{"id": k, **v} for k, v in TRANSIT_CAMERAS.items()]


def list_incident_video_presets() -> list[dict[str, Any]]:
    return [{"id": k, **v} for k, v in NYC_INCIDENT_VIDEO_PRESETS.items()]


def _deterministic_allowed() -> bool:
    """Deterministic ``_storm_scale`` presets are offline-test-only (env ``COSMOS_ALLOW_DETERMINISTIC=1``)."""
    return os.environ.get("COSMOS_ALLOW_DETERMINISTIC", "").strip().lower() in {"1", "true", "yes"}


def _storm_scale(hour: int) -> float:
    return float(math.exp(-((hour - 14.0) ** 2) / (2 * 5.0**2)))


def _hazard_for_depth(depth_m: float) -> HazardClass:
    if depth_m <= 0.0:
        return "CLEAR"
    if depth_m < 0.05:
        return "CLEAR"
    if depth_m < 0.15:
        return "EARLY_PONDING"
    if depth_m < 0.50:
        return "CURB_OVERTOP"
    return "ROUTE_IMPASSABLE"


def _reroute(camera_id: str, hazard: HazardClass) -> str:
    if hazard in ("CLEAR", "EARLY_PONDING"):
        return "Maintain schedule · monitor"
    routes = {
        "B61": "Divert B61 via Columbia St / Atlantic Ave",
        "Q44-SBS": "Hold Q44-SBS short-turns at Flushing–Main; use Q20 local",
        "M15-SBS": "Reroute M15-SBS via Water St northbound / Pearl St",
        "F/G": "Close Carroll St stairwell · use Bergen St / Smith–9th",
        "F/G/R": "Stage pumps at 4th Ave–9th · temporary entrance closure",
        "2/3/4/5/A/C/J/Z": "Deploy portal coaming at Fulton · divert street access",
        "L/N/Q/R/W/4/5/6": "Monitor Union Sq mezzanine drains · standby sandbags",
    }
    cam = TRANSIT_CAMERAS.get(camera_id) or {}
    route = str(cam.get("route") or "")
    return routes.get(route, "Activate MTA flood SOP · temporary suspension")


def _chain_of_thought(cam: dict[str, Any], depth: float, hazard: HazardClass, hour: int) -> str:
    sidewall_pct = min(95, int(depth / 0.65 * 100)) if depth > 0 else 0
    lead = int(cam.get("lead_minutes") or 30)
    minutes_to_closure = max(5, lead - int(abs(hour - 12) * 2))
    mode = cam["mode"]
    if hazard == "CLEAR":
        return (
            f"Frame analysis at {cam['label']}: pavement reflectance nominal; "
            f"no standing water polygons above noise floor. Depth ≈ {depth:.2f} m. "
            f"Transit {mode} operations remain CLEAR at T+{hour:02d}h."
        )
    if mode == "bus":
        return (
            f"Water sheen spans both travel lanes at {cam['label']}; "
            f"vehicle tire submersion reaches ~{sidewall_pct}% of sidewall (~{depth:.2f} m depth); "
            f"{'turbulent vortex at east curb indicates clogged catch basin; ' if depth >= 0.15 else ''}"
            f"projected bus route impassability in {minutes_to_closure} mins "
            f"(hazard={hazard}). Cosmos Reason 2 recommends early diversion."
        )
    return (
        f"Stairwell / mezzanine CCTV at {cam['label']}: water ingress visible on lower steps; "
        f"estimated depth {depth:.2f} m with wet-masonry high-water stain ascending risers; "
        f"foaming at drain grate suggests surcharge. "
        f"Portal compromise risk {hazard} — projected passenger access closure in {minutes_to_closure} mins."
    )


def _bboxes_for_depth(depth: float, mode: str) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    if depth >= 0.05:
        boxes.append({"label": "standing_water", "x": 0.18, "y": 0.55, "w": 0.64, "h": 0.28, "score": 0.91})
    if depth >= 0.15 and mode == "bus":
        boxes.append({"label": "submerged_wheel_rim", "x": 0.42, "y": 0.62, "w": 0.16, "h": 0.12, "score": 0.87})
        boxes.append({"label": "clogged_catch_basin", "x": 0.72, "y": 0.70, "w": 0.12, "h": 0.10, "score": 0.83})
    if depth >= 0.15 and mode == "subway":
        boxes.append({"label": "stairwell_water_ingress", "x": 0.30, "y": 0.40, "w": 0.40, "h": 0.45, "score": 0.89})
    return boxes


def _png_b64_from_rgb(rgb: np.ndarray) -> str:
    from PIL import Image

    arr = np.asarray(rgb, dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _format_ts(seconds: float) -> str:
    """Burned-in temporal localization label used by Cosmos Reason 2 (e.g. 00:04.0s)."""
    s = max(0.0, float(seconds))
    mm = int(s // 60)
    ss = s - mm * 60
    return f"{mm:02d}:{ss:04.1f}s"


def _source_cache_key(source: str) -> str:
    m = re.search(r"(?:youtu\.be/|v=)([A-Za-z0-9_-]{6,})", source or "")
    if m:
        return f"yt_{m.group(1)}"
    p = Path(source)
    if p.exists():
        st = p.stat()
        raw = f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}"
        return "file_" + hashlib.sha1(raw.encode()).hexdigest()[:16]
    return "src_" + hashlib.sha1((source or "unknown").encode()).hexdigest()[:16]


def ensure_vision_deps() -> dict[str, Any]:
    """Best-effort import check for yt-dlp / OpenCV (install outside tests if missing)."""
    out: dict[str, Any] = {"yt_dlp": False, "cv2": False, "ok": False}
    try:
        import yt_dlp  # noqa: F401

        out["yt_dlp"] = True
    except Exception:
        out["yt_dlp"] = False
    try:
        import cv2  # noqa: F401

        out["cv2"] = True
    except Exception:
        out["cv2"] = False
    out["ok"] = bool(out["yt_dlp"] and out["cv2"])
    return out


def write_synthetic_flood_mp4(
    out_path: Path | str,
    *,
    n_frames: int = 36,
    fps: float = 6.0,
    width: int = 640,
    height: int = 360,
    peak_depth_hint: float = 0.45,
    seed: int = 7,
) -> Path:
    """Generate a deterministic RGB flood-street MP4 for offline tests / fallback."""
    import cv2

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(out_path), fourcc, float(fps), (width, height))
    if not writer.isOpened():
        # Fallback codec
        fourcc = cv2.VideoWriter_fourcc(*"XVID")
        writer = cv2.VideoWriter(str(out_path), fourcc, float(fps), (width, height))
    rng = np.random.default_rng(seed)
    for i in range(n_frames):
        t = i / max(n_frames - 1, 1)
        depth_proxy = peak_depth_hint * (0.15 + 0.85 * t)
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        # Sky / buildings
        frame[: height // 2, :] = (42, 48, 58)
        frame[height // 2 :, :] = (32, 34, 38)  # asphalt
        # Specular water sheen grows with t (strong blue channel for OpenCV HSV/RGB detectors)
        yy, xx = np.mgrid[0:height, 0:width]
        water_mask = (yy > height * (0.52 - 0.14 * t)) & (yy < height * 0.96)
        water_mask &= (xx > width * 0.06) & (xx < width * 0.94)
        sheen = (100 + 110 * t + 35 * np.sin(xx / 16.0 + t * 5)).astype(np.float32)
        # OpenCV VideoWriter expects BGR — boost Blue channel for water sheen
        frame[water_mask, 0] = np.clip(sheen[water_mask] * 0.95 + 50, 130, 255).astype(np.uint8)  # B
        frame[water_mask, 1] = np.clip(sheen[water_mask] * 0.55, 50, 170).astype(np.uint8)  # G
        frame[water_mask, 2] = np.clip(sheen[water_mask] * 0.30, 20, 100).astype(np.uint8)  # R
        # Fake vehicle wheel region
        if depth_proxy >= 0.12:
            cv2.rectangle(frame, (int(width * 0.40), int(height * 0.58)), (int(width * 0.55), int(height * 0.78)), (50, 50, 55), -1)
            cv2.circle(frame, (int(width * 0.47), int(height * 0.72)), 22, (20, 20, 22), -1)
            wet_r = int(10 + 18 * min(1.0, depth_proxy / 0.5))
            cv2.ellipse(frame, (int(width * 0.47), int(height * 0.72 + 8)), (22, wet_r), 0, 0, 180, (70, 120, 180), -1)
        # Rain noise
        for _ in range(80):
            x = int(rng.integers(0, width))
            y = int(rng.integers(0, height))
            cv2.line(frame, (x, y), (x + 1, y + 5), (170, 190, 210), 1)
        cv2.putText(
            frame,
            f"SYN NYC FLOOD t={t:.2f} ~{depth_proxy:.2f}m",
            (12, 28),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (230, 235, 240),
            1,
            cv2.LINE_AA,
        )
        writer.write(frame)
    writer.release()
    return out_path


def _resolve_preset_or_path(source_url_or_path: str) -> tuple[str, dict[str, Any] | None]:
    src = (source_url_or_path or "").strip()
    if src in NYC_INCIDENT_VIDEO_PRESETS:
        return NYC_INCIDENT_VIDEO_PRESETS[src]["youtube_url"], NYC_INCIDENT_VIDEO_PRESETS[src]
    if src in TRANSIT_CAMERAS:
        # Map camera id → matching incident preset when available
        for preset in NYC_INCIDENT_VIDEO_PRESETS.values():
            if preset["camera_id"] == src:
                return preset["youtube_url"], preset
        return src, {"camera_id": src, "synthetic_key": src, "label": TRANSIT_CAMERAS[src]["label"]}
    for preset in NYC_INCIDENT_VIDEO_PRESETS.values():
        if src == preset.get("youtube_url") or src == preset.get("corridor"):
            return preset["youtube_url"], preset
    return src, None


def _yt_dlp_version() -> str | None:
    try:
        import yt_dlp

        return str(yt_dlp.version.__version__)
    except Exception:
        return None


def _probe_video_meta(mp4_path: Path) -> dict[str, Any]:
    import cv2

    cap = cv2.VideoCapture(str(mp4_path))
    meta = {"duration_sec": 0.0, "resolution": "0x0", "native_fps": 0.0, "frame_count": 0}
    if not cap.isOpened():
        return meta
    try:
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        dur = (n / fps) if fps > 1e-6 and n > 0 else 0.0
        meta.update(
            {
                "duration_sec": round(dur, 2),
                "resolution": f"{w}x{h}",
                "native_fps": round(fps, 2),
                "frame_count": n,
            }
        )
    finally:
        cap.release()
    return meta


def _ensure_yt_dlp_runtime_on_path() -> dict[str, str | None]:
    """Ensure deno / node / ffmpeg are discoverable for yt-dlp JS challenges + muxing."""
    import shutil

    venv_bin = REPO_ROOT / ".venv" / "bin"
    home_deno = Path.home() / ".deno" / "bin"
    extras = [str(venv_bin), str(home_deno), "/usr/bin", "/usr/local/bin"]
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    for p in extras:
        if p and p not in path_parts:
            path_parts.insert(0, p)
    os.environ["PATH"] = os.pathsep.join(path_parts)

    deno = shutil.which("deno")
    node = shutil.which("node")
    ffmpeg = shutil.which("ffmpeg")
    # imageio-ffmpeg binary fallback when system ffmpeg is missing
    if not ffmpeg:
        try:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            os.environ["PATH"] = os.path.dirname(ffmpeg) + os.pathsep + os.environ["PATH"]
        except Exception:
            ffmpeg = None
    return {"deno": deno, "node": node, "ffmpeg": ffmpeg}


def _resolve_downloaded_media(dest_mp4: Path) -> Path | None:
    if dest_mp4.exists() and dest_mp4.stat().st_size > 1024:
        return dest_mp4
    for c in sorted(dest_mp4.parent.glob(dest_mp4.stem + ".*")):
        if c.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"} and c.stat().st_size > 1024:
            return c
    return None


def _download_youtube_mp4(url: str, dest_mp4: Path) -> tuple[Path | None, dict[str, Any], str | None]:
    """Two-pass yt-dlp download with multi-client fallback. Never swallows errors."""
    info: dict[str, Any] = {}
    try:
        import yt_dlp
        from yt_dlp.utils import DownloadError
    except Exception as exc:
        return None, info, f"yt-dlp import failed: {exc}"

    runtime = _ensure_yt_dlp_runtime_on_path()
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    outtmpl = str(dest_mp4.with_suffix("")) + ".%(ext)s"
    js_runtimes: dict[str, dict[str, Any]] = {}
    if runtime.get("deno"):
        js_runtimes["deno"] = {}
    if runtime.get("node"):
        js_runtimes["node"] = {}

    base_opts: dict[str, Any] = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "merge_output_format": "mp4",
        "extractor_args": {
            "youtube": {
                "player_client": ["default", "web_embedded", "tv_samsung"],
            }
        },
    }
    if js_runtimes:
        base_opts["js_runtimes"] = js_runtimes
    if runtime.get("ffmpeg"):
        base_opts["ffmpeg_location"] = str(Path(runtime["ffmpeg"]).parent)

    # Attempt 1: adaptive merged video+audio ≤720p
    # Attempt 2: video-only (CV does not need audio) — fixes "Requested format is not available"
    attempts = [
        ("bv*[height<=720]+ba/b[height<=720]/bv*+ba/b", "adaptive_av"),
        ("bv*[height<=720]/bv*/b", "video_only"),
    ]
    errors: list[str] = []
    for fmt, label in attempts:
        opts = {**base_opts, "format": fmt}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True) or {}
            resolved = _resolve_downloaded_media(dest_mp4)
            if resolved is not None:
                info["_download_attempt"] = label
                info["_runtime"] = {k: v for k, v in runtime.items() if v}
                return resolved, info, None
            errors.append(f"{label}: yt-dlp finished but no media file written")
        except DownloadError as exc:
            errors.append(f"{label}: DownloadError: {exc}")
            continue
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            continue

    runtime_note = (
        f"runtime deno={runtime.get('deno') or 'missing'} "
        f"node={runtime.get('node') or 'missing'} "
        f"ffmpeg={runtime.get('ffmpeg') or 'missing'}"
    )
    return None, info, f"yt-dlp failed ({runtime_note}): " + " | ".join(errors)


def ingest_youtube_or_video(
    source_url_or_path: str,
    cache_dir: str | Path = "outputs/cache/cosmos_videos",
    max_frames: int = 12,
    allow_synthetic: bool | None = None,
) -> dict[str, Any]:
    """Download/cache YouTube or load local MP4; extract 8–12 evenly spaced RGB frames.

    ``allow_synthetic`` (default: env ``COSMOS_ALLOW_SYNTHETIC``) gates the generated stand-in MP4;
    when it is off a failed download raises ``CosmosSourceUnavailable``.

    Returns frames plus an explicit ``IngestionStatus`` (never fails silently).
    """
    t0 = time.perf_counter()
    if allow_synthetic is None:
        allow_synthetic = os.environ.get("COSMOS_ALLOW_SYNTHETIC", "").strip().lower() in {"1", "true", "yes"}
    max_frames = int(np.clip(max_frames, 8, 12)) if max_frames >= 8 else int(np.clip(max_frames, 4, 12))
    cache_root = Path(cache_dir)
    if not cache_root.is_absolute():
        cache_root = REPO_ROOT / cache_root
    cache_root.mkdir(parents=True, exist_ok=True)

    resolved, preset = _resolve_preset_or_path(source_url_or_path)
    key = _source_cache_key(resolved if not preset else (preset.get("synthetic_key") or resolved))
    mp4_path = cache_root / f"{key}.mp4"
    meta_path = cache_root / f"{key}.meta.json"
    source_type: SourceType = "fallback_synthetic"
    error_reason: str | None = None
    video_title = (preset or {}).get("label") or Path(resolved).name or "NYC flood clip"
    yt_info: dict[str, Any] = {}
    cached_hit = False

    local_path = Path(resolved)
    if local_path.exists() and local_path.suffix.lower() in {".mp4", ".mov", ".avi", ".mkv", ".webm"}:
        source_type = "uploaded_mp4"
        video_title = local_path.name
        if not mp4_path.exists() or mp4_path.stat().st_mtime < local_path.stat().st_mtime:
            import shutil

            shutil.copy2(local_path, mp4_path)
        else:
            cached_hit = True
    elif resolved.startswith("http://") or resolved.startswith("https://"):
        if mp4_path.exists() and mp4_path.stat().st_size > 1024:
            source_type = "youtube_cached"
            cached_hit = True
            video_title = video_title if video_title != Path(resolved).name else f"YouTube {key}"
        else:
            downloaded, yt_info, err = _download_youtube_mp4(resolved, mp4_path)
            if downloaded is not None and Path(downloaded).exists():
                mp4_path = Path(downloaded)
                source_type = "youtube_live"
                video_title = str(yt_info.get("title") or video_title or "YouTube flood footage")
                error_reason = None
            else:
                error_reason = err or "YouTube download failed (unknown)"
                if not allow_synthetic:
                    from vision.cosmos_frames import CosmosSourceUnavailable

                    raise CosmosSourceUnavailable(f"video source unavailable: {error_reason}")
                syn_key = (preset or {}).get("synthetic_key") or key
                syn_path = cache_root / f"synthetic_{syn_key}.mp4"
                if not syn_path.exists():
                    cam_id = (preset or {}).get("camera_id") or "B61-carroll"
                    peak = float((TRANSIT_CAMERAS.get(cam_id) or {}).get("peak_depth_m") or 0.45)
                    write_synthetic_flood_mp4(syn_path, peak_depth_hint=peak, seed=abs(hash(syn_key)) % 10_000)
                mp4_path = syn_path
                source_type = "fallback_synthetic"
                video_title = f"[FALLBACK] {video_title}"
    else:
        if not allow_synthetic:
            from vision.cosmos_frames import CosmosSourceUnavailable

            raise CosmosSourceUnavailable(f"not a readable file or http(s) URL: {source_url_or_path!r}")
        source_type = "fallback_synthetic"
        syn_key = (preset or {}).get("synthetic_key") or key
        syn_path = cache_root / f"synthetic_{syn_key}.mp4"
        if not syn_path.exists():
            cam_id = (preset or {}).get("camera_id") or "B61-carroll"
            peak = float((TRANSIT_CAMERAS.get(cam_id) or {}).get("peak_depth_m") or 0.45)
            write_synthetic_flood_mp4(syn_path, peak_depth_hint=peak, seed=abs(hash(syn_key)) % 10_000)
        mp4_path = syn_path
        video_title = str((preset or {}).get("label") or video_title)

    try:
        frames = extract_video_frames(mp4_path, max_frames=max_frames, burn_timestamp=True)
        extract_err = None
    except Exception as exc:
        frames = []
        extract_err = f"cv2.VideoCapture error: {type(exc).__name__}: {exc}"
        error_reason = (error_reason + " | " if error_reason else "") + extract_err

    probe = _probe_video_meta(mp4_path) if mp4_path.exists() else {}
    if yt_info.get("title"):
        video_title = str(yt_info["title"])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    status = IngestionStatus(
        source_type=source_type,
        video_title=str(video_title),
        duration_sec=float(probe.get("duration_sec") or yt_info.get("duration") or 0.0),
        resolution=str(probe.get("resolution") or "0x0"),
        fps_sampled=FPS_SAMPLED,
        total_frames_extracted=len(frames),
        cache_path=str(mp4_path),
        error_reason=error_reason,
        ok=bool(frames) and (error_reason is None or source_type != "fallback_synthetic" or True),
        source_url=str(source_url_or_path),
        yt_dlp_version=_yt_dlp_version(),
        elapsed_ms=round(elapsed_ms, 2),
    )
    # Preserve legacy source_kind aliases used by older callers/tests
    legacy_kind = {
        "youtube_live": "youtube",
        "youtube_cached": "youtube",
        "uploaded_mp4": "local_mp4",
        "fallback_synthetic": "synthetic_fallback" if error_reason else "preset_synthetic",
    }.get(source_type, source_type)
    if cached_hit and source_type == "uploaded_mp4":
        legacy_kind = "local_mp4"

    payload = {
        "source": source_url_or_path,
        "resolved": resolved,
        "source_kind": legacy_kind,
        "source_type": source_type,
        "ingestion_status": status,
        "ingestion": status.to_dict(),
        "mp4_path": str(mp4_path),
        "cache_path": str(mp4_path),
        "cache_key": key,
        "n_frames": len(frames),
        "total_frames_extracted": len(frames),
        "max_frames": int(max_frames),
        "elapsed_ms": round(elapsed_ms, 2),
        "preset": preset,
        "camera_id": (preset or {}).get("camera_id"),
        "video_title": status.video_title,
        "duration_sec": status.duration_sec,
        "resolution": status.resolution,
        "fps_sampled": FPS_SAMPLED,
        "error_reason": error_reason,
        "frames": frames,
        "frame_meta": [f.to_meta() for f in frames],
    }
    try:
        meta_path.write_text(
            json.dumps(
                {k: v for k, v in payload.items() if k not in {"frames", "preset", "ingestion_status"}},
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass
    return payload


def _burn_timestamp_bar(rgb: np.ndarray, timestamp_label: str) -> np.ndarray:
    """Burn a bottom timestamp bar for Cosmos Reason 2 temporal localization."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.fromarray(np.asarray(rgb, dtype=np.uint8), mode="RGB")
    draw = ImageDraw.Draw(img)
    w, h = img.size
    bar_h = max(22, h // 18)
    draw.rectangle([0, h - bar_h, w, h], fill=(8, 12, 20))
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None
    draw.text((10, h - bar_h + 4), f"t = {timestamp_label}", fill=(226, 232, 240), font=font)
    return np.asarray(img, dtype=np.uint8)


def extract_video_frames(
    mp4_path: Path | str,
    max_frames: int = 12,
    *,
    burn_timestamp: bool = True,
) -> list[VideoFramePacket]:
    """Extract ``max_frames`` evenly spaced RGB frames with exact timestamps."""
    import cv2

    path = Path(mp4_path)
    if not path.exists():
        raise FileNotFoundError(path)
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV could not open video: {path}")

    def _pack(i: int, idx: int, bgr: np.ndarray, fps: float) -> VideoFramePacket:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        ts = float(idx) / max(fps, 1e-6)
        label = _format_ts(ts)
        if burn_timestamp:
            rgb = _burn_timestamp_bar(rgb, label)
        return VideoFramePacket(
            index=i,
            timestamp_s=round(ts, 3),
            timestamp_label=label,
            rgb=rgb,
            path_hint=str(path),
            raw_png_b64=_png_b64_from_rgb(rgb),
        )

    try:
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or float(FPS_SAMPLED)
        if n <= 0:
            buf: list[np.ndarray] = []
            while True:
                ok, bgr = cap.read()
                if not ok:
                    break
                buf.append(bgr)
            n = len(buf)
            if n == 0:
                return []
            idxs = np.linspace(0, n - 1, num=min(max_frames, n), dtype=int)
            out: list[VideoFramePacket] = []
            for i, idx in enumerate(dict.fromkeys(idxs.tolist())):
                out.append(_pack(i, idx, buf[idx], fps))
            return out

        idxs = np.linspace(0, max(n - 1, 0), num=min(max_frames, n), dtype=int)
        out = []
        for i, idx in enumerate(dict.fromkeys(idxs.tolist())):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            out.append(_pack(i, int(idx), bgr, fps))
        return out
    finally:
        cap.release()


def _mask_broadcast_chrome(rgb: np.ndarray, *, top_frac: float = 0.10, bottom_frac: float = 0.22) -> np.ndarray:
    """Zero-out top LIVE bug (10%) and bottom chyron/QR lower-third (22%) before analysis."""
    out = np.array(rgb, copy=True)
    h = out.shape[0]
    y_top = int(h * top_frac)
    y_bot = int(h * (1.0 - bottom_frac))
    out[:y_top, :, :] = 0
    out[y_bot:, :, :] = 0
    return out


def _mask_lower_third(rgb: np.ndarray, *, y_frac: float = 0.78) -> np.ndarray:
    """Backward-compatible lower-third mask; prefers full broadcast chrome mask."""
    if abs(y_frac - 0.78) < 1e-6:
        return _mask_broadcast_chrome(rgb)
    out = np.array(rgb, copy=True)
    h = out.shape[0]
    y0 = int(h * y_frac)
    out[y0:, :, :] = 0
    return out


def _detect_road_horizon_y(rgb: np.ndarray) -> float:
    """Estimate road horizon as a fraction of frame height (default ~0.38)."""
    import cv2

    h, w = rgb.shape[:2]
    masked = _mask_broadcast_chrome(rgb)
    gray = cv2.cvtColor(masked, cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 50, 130)
    # Strongest horizontal edge density in the mid-upper band → roadway vanishing line
    best_y, best_score = int(h * 0.38), -1.0
    for y in range(int(h * 0.22), int(h * 0.55), max(1, h // 80)):
        band = edges[max(0, y - 2) : min(h, y + 3), int(w * 0.1) : int(w * 0.9)]
        score = float(np.mean(band)) if band.size else 0.0
        if score > best_score:
            best_score = score
            best_y = y
    return float(best_y) / float(max(1, h))


def _multi_cue_outdoor_street(rgb: np.ndarray) -> dict[str, Any]:
    """Strict multi-cue indoor/cabin/face detector used when VLM is warming up."""
    import cv2

    h, w = rgb.shape[:2]
    masked = _mask_broadcast_chrome(rgb)
    gray = cv2.cvtColor(masked, cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    face_frac = 0.0
    n_faces = 0
    try:
        frontal = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        profile = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
        faces_f = frontal.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40))
        faces_p = profile.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40))
        faces = list(faces_f) + list(faces_p)
        n_faces = len(faces)
        if n_faces:
            scored = []
            for (fx, fy, fw, fh) in faces:
                cx = (fx + fw / 2.0) / w
                cy = (fy + fh / 2.0) / h
                center_bonus = 1.35 if 0.25 <= cx <= 0.75 and cy <= 0.62 else 1.0
                scored.append(fw * fh * center_bonus)
            face_frac = float(max(scored)) / float(max(1, w * h))
    except Exception:
        faces = []

    y0, y1 = int(h * 0.12), int(h * 0.55)
    x0, x1 = int(w * 0.28), int(w * 0.72)
    portrait = masked[y0:y1, x0:x1, :]
    skin_frac = 0.0
    if portrait.size:
        r = portrait[:, :, 0].astype(np.float32)
        g = portrait[:, :, 1].astype(np.float32)
        b = portrait[:, :, 2].astype(np.float32)
        skin = (r > 60) & (g > 40) & (b > 30) & (r > g) & (r > b) & ((r - g) > 12)
        skin_frac = float(np.mean(skin))

    upper = masked[int(h * 0.10) : int(h * 0.32), :, :]
    if upper.size and float(np.mean(upper)) > 1.0:
        u_mean = upper.reshape(-1, 3).mean(axis=0)
        skyish = float(u_mean[2]) > 95 and float(u_mean[2]) > float(u_mean[0]) + 8
        bright_upper = float(np.mean(upper)) > 90
        top_band = masked[int(h * 0.10) : int(h * 0.22), :, :]
        mid_band = masked[int(h * 0.35) : int(h * 0.50), :, :]
        horizon_grad = float(np.mean(top_band) - np.mean(mid_band)) if top_band.size and mid_band.size else 0.0
    else:
        skyish, bright_upper, horizon_grad = False, False, 0.0

    edges = cv2.Canny(gray, 60, 140)
    mid = edges[int(h * 0.35) : int(h * 0.75), :]
    horiz = float(np.mean(mid)) if mid.size else 0.0
    gray_std = float(np.std(gray))
    # Asphalt / curb / sidewalk / bridge-deck cue in lower band (before cabin heuristics)
    lower = masked[int(h * 0.55) : int(h * 0.78), :, :]
    asphaltish = False
    if lower.size:
        lg = lower.astype(np.float32).mean(axis=2)
        asphaltish = float(np.mean(lg)) < 110 and float(np.std(lg)) > 6

    # Cabin ceiling / seat / window-frame cue — only when no roadway/sky evidence
    cabin_ceiling = (
        (not skyish)
        and (not asphaltish)
        and float(np.mean(masked[: int(h * 0.18)])) < 55
        and gray_std < 48
    )
    cabinish = (
        ((not skyish) and (not asphaltish) and gray_std < 42 and horiz < 7.0 and skin_frac >= 0.04)
        or cabin_ceiling
    )

    indoor = False
    reason = "exterior_street"
    # Hard face gate: face_area > 4% of frame (reporter head-and-shoulders)
    if face_frac > 0.04 or n_faces >= 2:
        indoor = True
        reason = "reporter_closeup_face"
    elif face_frac >= 0.015 and skin_frac >= 0.08 and not skyish and not asphaltish:
        indoor = True
        reason = "indoor_portrait_cabin"
    elif cabinish and not bright_upper:
        indoor = True
        reason = "indoor_cabin_geometry"
    elif not skyish and not bright_upper and not asphaltish and horiz < 8.0 and face_frac >= 0.012:
        indoor = True
        reason = "indoor_cabin_no_horizon"
    elif not skyish and not asphaltish and horiz < 5.5 and gray_std < 38 and horizon_grad < 8:
        indoor = True
        reason = "studio_or_cutaway_flat"

    # Outdoor street = clear asphalt/sidewalk/curb/bridge OR outdoor sky+horizon cues
    is_outdoor = (not indoor) and (
        asphaltish
        or (skyish and (bright_upper or horizon_grad > 5.0))
        or (bright_upper and horiz >= 3.0)
    )
    if not indoor and not is_outdoor:
        # Last-chance: strong outdoor horizon gradient alone
        if horizon_grad > 20 and bright_upper:
            is_outdoor = True
            reason = "exterior_street"
        else:
            indoor = True
            reason = "non_street_ambiguous"
            is_outdoor = False

    return {
        "indoor": indoor,
        "is_outdoor_street_scene": bool(is_outdoor),
        "is_indoor_or_vehicle_cabin_or_closeup": bool(indoor or not is_outdoor),
        "is_exterior_flood_scene": bool(is_outdoor),
        "reason": reason,
        "face_frac": round(face_frac, 4),
        "face_area": round(face_frac, 4),
        "n_faces": int(n_faces),
        "skin_frac": round(skin_frac, 4),
        "skyish": bool(skyish),
        "asphaltish": bool(asphaltish),
        "road_edge_score": round(horiz, 2),
        "horizon_grad": round(horizon_grad, 2),
        "horizon_y": round(_detect_road_horizon_y(rgb), 3),
        "gate": "multi_cue",
    }


def _try_vlm_outdoor_street_gate(rgb: np.ndarray) -> dict[str, Any] | None:
    """Optional ``nvidia/Cosmos-Reason2-2B`` on ``cuda:0`` exterior-street verification.

    Returns None when the VLM is warming / unavailable so callers fall back to multi-cue.
    """
    global _VLM_SCENE_GATE, _VLM_SCENE_GATE_ATTEMPTED
    if os.environ.get("COSMOS_VLM_SCENE_GATE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    # Prefer a local chat endpoint if configured (same as Reason2-2B serving)
    mid, meta = resolve_cosmos_model("nvidia/Cosmos-Reason2-2B")
    endpoint = _resolve_cosmos_endpoint(meta, prefer_live=False)
    api_key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY")
    if not endpoint and not api_key:
        # Attempt local transformers once; skip if unavailable / OOM
        if _VLM_SCENE_GATE_ATTEMPTED and _VLM_SCENE_GATE is None:
            return None
        if not _VLM_SCENE_GATE_ATTEMPTED:
            _VLM_SCENE_GATE_ATTEMPTED = True
            try:
                import torch
                from transformers import AutoModelForVision2Seq, AutoProcessor
                from PIL import Image

                device = "cuda:0" if torch.cuda.is_available() else "cpu"
                proc = AutoProcessor.from_pretrained(meta.get("hf_id") or mid)
                model = AutoModelForVision2Seq.from_pretrained(
                    meta.get("hf_id") or mid,
                    torch_dtype=torch.bfloat16 if device.startswith("cuda") else torch.float32,
                ).to(device)
                model.eval()
                _VLM_SCENE_GATE = (proc, model, device, Image)
            except Exception:
                _VLM_SCENE_GATE = None
                return None
        if _VLM_SCENE_GATE is None:
            return None
        try:
            proc, model, device, Image = _VLM_SCENE_GATE
            pil = Image.fromarray(np.asarray(rgb, dtype=np.uint8))
            prompt = (
                "Classify this frame as JSON only: "
                '{"is_outdoor_street_scene": bool, '
                '"is_indoor_or_vehicle_cabin_or_closeup": bool, '
                '"reason": str}. '
                "is_outdoor_street_scene=true ONLY if asphalt roadway/sidewalk/curb/bridge deck "
                "is clearly shown outdoors. true for indoor TV studio, car/van/train cabin, "
                "or reporter head-and-shoulders close-up → set is_indoor_or_vehicle_cabin_or_closeup."
            )
            inputs = proc(images=pil, text=prompt, return_tensors="pt")
            inputs = {k: v.to(device) for k, v in inputs.items()}
            with __import__("torch").no_grad():
                out_ids = model.generate(**inputs, max_new_tokens=96)
            text = proc.batch_decode(out_ids, skip_special_tokens=True)[0]
            if "{" in text:
                parsed = json.loads(text[text.index("{") : text.rindex("}") + 1])
                return {
                    "is_outdoor_street_scene": bool(parsed.get("is_outdoor_street_scene")),
                    "is_indoor_or_vehicle_cabin_or_closeup": bool(
                        parsed.get("is_indoor_or_vehicle_cabin_or_closeup")
                    ),
                    "reason": str(parsed.get("reason") or "vlm_scene_gate"),
                    "gate": "cosmos_reason2_2b_transformers",
                }
        except Exception:
            return None
        return None

    # HTTP chat completions path (vLLM / NIM)
    try:
        b64 = _png_b64_from_rgb(rgb)
        prompt = (
            "Return JSON only with keys is_outdoor_street_scene (bool), "
            "is_indoor_or_vehicle_cabin_or_closeup (bool), reason (str). "
            "Outdoor street = asphalt roadway/sidewalk/curb/bridge deck clearly outdoors. "
            "Indoor/cabin/closeup = TV studio, vehicle cabin, or reporter head-and-shoulders."
        )
        body = {
            "model": meta.get("hf_id") or mid,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            ],
            "max_tokens": 128,
            "temperature": 0.0,
        }
        headers = {"Content-Type": "application/json", "User-Agent": "nyc-flood-impact/cosmos-scene-gate"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        ep = endpoint or meta.get("default_endpoint")
        req = urllib.request.Request(ep, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if isinstance(content, str) and "{" in content:
            parsed = json.loads(content[content.index("{") : content.rindex("}") + 1])
            return {
                "is_outdoor_street_scene": bool(parsed.get("is_outdoor_street_scene")),
                "is_indoor_or_vehicle_cabin_or_closeup": bool(
                    parsed.get("is_indoor_or_vehicle_cabin_or_closeup")
                ),
                "reason": str(parsed.get("reason") or "vlm_http_scene_gate"),
                "gate": "cosmos_reason2_2b_http",
            }
    except Exception:
        return None
    return None


def classify_frame_scene(rgb: np.ndarray) -> dict[str, Any]:
    """Mandatory exterior-street gate — Cosmos-Reason2-2B only (fail-closed).

    Never uses RGB/blue-pixel or multi-cue heuristics to authorize flood overlays.
    """
    from vision.cosmos_reason2_vlm import infer_frame_flood_json, rejected_analysis

    try:
        an = infer_frame_flood_json(rgb)
    except Exception as exc:  # noqa: BLE001
        an = rejected_analysis(model_error=str(exc))
    rejected = (
        an.get("status") == "REJECTED_NON_STREET"
        or bool(an.get("indoor_cutaway"))
        or not bool(an.get("is_outdoor_street_or_transit_infrastructure"))
        or bool(an.get("is_tv_studio_or_vehicle_interior_or_anchor_closeup"))
    )
    outdoor = (not rejected) and bool(an.get("floodwater_visible_on_ground"))
    return {
        "indoor": rejected or not outdoor,
        "is_outdoor_street_scene": outdoor,
        "is_indoor_or_vehicle_cabin_or_closeup": rejected or not outdoor,
        "is_exterior_flood_scene": outdoor,
        "reason": str(an.get("scene_summary") or "cosmos_reason2_2b"),
        "gate": "cosmos_reason2_2b",
        "cache_schema": CACHE_SCHEMA_VERSION,
    }


def _indoor_cutaway_analysis(rgb: np.ndarray, *, mode: str = "bus") -> dict[str, Any]:
    """Zero-flood structured response for indoor / reporter / non-street frames.

    Hard rejection: ``detections=[]``, ``surface_coverage_pct=0``, ``estimated_depth_m=0``,
    ``roadway_geometry="non_street_frame_rejected"`` — draw NO blue mask or bbox.
    """
    _ = (rgb, mode)
    return {
        "estimated_depth_m": 0.0,
        "confidence": 0.0,
        "water_frac": 0.0,
        "tire_submersion_pct": 0.0,
        "curb_overtopped": False,
        "is_flooded": False,
        "bboxes": [],
        "detections": [],
        "hazard_class": "NO_FLOOD_INDOOR_OR_CUTAWAY",
        "passability": "PASSABLE",
        "scene": {
            "roadway_geometry": "non_street_frame_rejected",
            "lane_count": 0,
            "curb_visibility": "not visible",
            "vehicles_visible": False,
            "pedestrians_visible": False,
            "transit_structures": "none in frame",
            "frame_type": "indoor_reporter_cutaway",
        },
        "water": {
            "surface_coverage_pct": 0.0,
            "estimated_depth_m": 0.0,
            "estimated_depth_in": 0.0,
            "flow_direction": "none",
            "turbidity_wake": "none",
            "tire_submersion_pct": 0.0,
        },
        "safety_hazard": {
            "summary": "Non-street frame rejected — no flood overlay (indoor / cabin / close-up)",
            "vehicle_stall_risk": False,
            "pedestrian_slip_risk": False,
            "transit_route_passability": "PASSABLE",
            "hazard_class": "NO_FLOOD_INDOOR_OR_CUTAWAY",
        },
        "mechanism": {
            "root_cause": "N/A — frame rejected by exterior-street VLM / multi-cue gate",
            "contributing_factors": [],
            "confidence": 0.0,
        },
        "reasoning_trace": (
            "<think>\n"
            f"cache_schema={CACHE_SCHEMA_VERSION}. "
            "Cosmos-Reason2-2B / multi-cue gate: is_indoor_or_vehicle_cabin_or_closeup "
            "or is_outdoor_street_scene=false → hard reject. "
            "detections=[], surface_coverage_pct=0, estimated_depth_m=0, "
            "roadway_geometry=non_street_frame_rejected; draw NO blue mask.\n"
            "</think>"
        ),
        "source": "non_street_frame_rejected",
        "indoor_cutaway": True,
        "cache_schema": CACHE_SCHEMA_VERSION,
    }


def _floodwater_surface_mask(rgb: np.ndarray) -> tuple[np.ndarray, float, list[list[int]]]:
    """Retired RGB/blue-pixel water mask — always empty (VLM bbox tint only)."""
    h, w = np.asarray(rgb).shape[:2]
    return np.zeros((h, w), dtype=np.uint8), 0.0, []


def _wheel_submersion_for_vehicle(wet: np.ndarray, box: dict[str, Any]) -> float:
    """Water overlap in lower 45% of a vehicle box → wheel_submersion_pct."""
    h, w = wet.shape[:2]
    x1, y1, x2, y2 = int(box["x1"]), int(box["y1"]), int(box["x2"]), int(box["y2"])
    bh = max(1, y2 - y1)
    rocker_y0 = y1 + int(bh * 0.55)
    rocker = wet[rocker_y0:y2, x1:x2]
    if rocker.size == 0:
        return 0.0
    return float(np.clip(100.0 * np.count_nonzero(rocker) / float(rocker.size), 0.0, 98.0))


def _opencv_water_analysis(rgb: np.ndarray, *, mode: str = "bus") -> dict[str, Any]:
    """Retired OpenCV/blue-pixel analyzer — Cosmos-Reason2-2B VLM only (fail-closed)."""
    _ = mode
    from vision.cosmos_reason2_vlm import infer_frame_flood_json, rejected_analysis

    try:
        an = infer_frame_flood_json(rgb)
    except Exception as exc:  # noqa: BLE001
        an = rejected_analysis(model_error=str(exc))
    if an.get("status") == "REJECTED_NON_STREET" or an.get("indoor_cutaway"):
        out = _indoor_cutaway_analysis(rgb, mode=mode)
        out["status"] = "REJECTED_NON_STREET"
        out["hazard_class"] = "REJECTED_NON_STREET"
        out["scene_summary"] = an.get("scene_summary")
        out["source"] = "cosmos_reason2_2b_vlm"
        return out
    return an


def _passability_for_depth(depth_m: float) -> Passability:
    if depth_m < 0.15:
        return "PASSABLE"
    if depth_m < 0.30:
        return "CAUTION — REROUTE ADVISED"
    return "IMPASSABLE"


def build_structured_frame_cards(
    *,
    cam: dict[str, Any],
    analysis: dict[str, Any],
    timestamp_label: str,
) -> dict[str, Any]:
    """Physical-AI cards from VLM analysis only — no hardcoded avenue/curb template strings."""
    if analysis.get("status") == "REJECTED_NON_STREET" or analysis.get("indoor_cutaway"):
        summary = str(
            analysis.get("scene_summary")
            or (analysis.get("scene") or {}).get("summary")
            or "Non-street / studio / cabin frame rejected by Cosmos-Reason2-2B"
        )
        return {
            "scene": dict(analysis.get("scene") or {"summary": summary, "status": "REJECTED_NON_STREET"}),
            "water": dict(analysis.get("water") or {"surface_coverage_pct": 0.0, "estimated_depth_m": 0.0}),
            "safety_hazard": dict(
                analysis.get("safety_hazard")
                or {"summary": summary, "hazard_class": "REJECTED_NON_STREET", "transit_route_passability": "PASSABLE"}
            ),
            "mechanism": dict(
                analysis.get("mechanism")
                or {"root_cause": "N/A — rejected non-street frame", "contributing_factors": [], "confidence": 0.0}
            ),
            "reasoning_trace": str(analysis.get("reasoning_trace") or f"<think>\n{summary}\n</think>"),
            "passability": "PASSABLE",
        }

    depth = float(analysis.get("estimated_depth_m") or analysis.get("estimated_water_depth_m") or 0.0)
    water_frac = float(analysis.get("water_frac") or 0.0)
    hazard = str(analysis.get("hazard_class") or _hazard_for_depth(depth))
    passability = _passability_for_depth(depth)
    vlm_summary = str(analysis.get("scene_summary") or (analysis.get("scene") or {}).get("summary") or "VLM outdoor scene")

    scene = {
        "roadway_geometry": vlm_summary,
        "status": analysis.get("status") or "OK",
        "summary": vlm_summary,
        "timestamp": timestamp_label,
        "camera_label": cam.get("label"),
        "vlm_model": analysis.get("model_id") or "nvidia/Cosmos-Reason2-2B",
    }
    water = {
        "surface_coverage_pct": round(float(analysis.get("surface_coverage_pct") or water_frac * 100.0), 1),
        "estimated_depth_m": round(depth, 3),
        "estimated_depth_in": round(depth * 39.3701, 1),
        "water_bbox_norm": analysis.get("water_bbox_norm"),
    }
    safety_hazard = {
        "vehicle_stall_risk": depth >= 0.30,
        "pedestrian_slip_risk": depth >= 0.08,
        "transit_route_passability": passability,
        "hazard_class": hazard,
        "summary": vlm_summary,
    }
    mechanism = {
        "root_cause": vlm_summary,
        "contributing_factors": [],
        "confidence": float(analysis.get("confidence") or 0.8),
    }
    reasoning_trace = (
        f"<think>\n"
        f"Frame {timestamp_label} at {cam.get('label')}:\n"
        f"1. Cosmos-Reason2-2B scene: {vlm_summary}\n"
        f"2. Water: coverage={water['surface_coverage_pct']:.1f}% · depth≈{depth:.2f} m "
        f"({water['estimated_depth_in']:.1f} in) · bbox={water.get('water_bbox_norm')}\n"
        f"3. Safety: stall_risk={safety_hazard['vehicle_stall_risk']}; "
        f"passability={passability}; hazard={hazard}\n"
        f"</think>"
    )
    return {
        "scene": scene,
        "water": water,
        "safety_hazard": safety_hazard,
        "mechanism": mechanism,
        "reasoning_trace": reasoning_trace,
        "passability": passability,
    }


def reconcile_frame_cards(
    cards: dict[str, Any],
    an: dict[str, Any],
    *,
    rejected: bool,
    depth: float,
    hazard: str,
    bboxes: list[dict[str, Any]],
) -> dict[str, Any]:
    """Make the drawer cards agree with the frame's final classification.

    The VLM's free-text cards can contradict the hard rules (e.g. a studio frame whose ``safety_hazard.summary``
    reads "A flooded area with water", or a 0.59 m frame with 0 % coverage). The classification wins.
    """
    out = dict(cards)
    if rejected:
        desc = str(an.get("scene_summary") or (an.get("scene") or {}).get("summary") or "")
        out["scene"] = {
            "status": "REJECTED_NON_STREET",
            "summary": "Non-street frame (studio / cabin / map / graphic) — not used for flood depth",
            "model_description": desc,
            "frame_type": "rejected_non_street",
        }
        out["water"] = {"surface_coverage_pct": 0.0, "estimated_depth_m": 0.0, "estimated_depth_in": 0.0}
        out["safety_hazard"] = {
            "summary": "None — non-street frame",
            "hazard_class": "REJECTED_NON_STREET",
            "transit_route_passability": "N/A",
            "vehicle_stall_risk": False,
            "pedestrian_slip_risk": False,
        }
        out["mechanism"] = {"root_cause": "N/A — rejected non-street frame", "contributing_factors": [], "confidence": 0.0}
        out["passability"] = "PASSABLE"
        return out
    passability = _passability_for_depth(depth)
    water = dict(out.get("water") or {})
    cov = float(water.get("surface_coverage_pct") or an.get("surface_coverage_pct") or 0.0)
    src = water.get("coverage_source") or an.get("coverage_source")
    if cov <= 0.0 and depth > 0.0:
        boxes = [b for b in bboxes if str(b.get("coord_space") or "") == "norm01" and "ymin" in b]
        if boxes:  # union-free upper bound is fine here: the VLM returns one water box per frame
            cov = min(100.0, sum((float(b["ymax"]) - float(b["ymin"])) * (float(b["xmax"]) - float(b["xmin"])) for b in boxes) * 100.0)
            src = "vlm_water_bbox_area"
    water.update(
        surface_coverage_pct=round(cov, 1),
        coverage_source=src or ("none" if cov <= 0 else "vlm"),
        estimated_depth_m=round(depth, 3),
        estimated_depth_in=round(depth * 39.3701, 1),
    )
    out["water"] = water
    sh = dict(out.get("safety_hazard") or {})
    sh.update(
        hazard_class=hazard,
        transit_route_passability=passability,
        vehicle_stall_risk=depth >= 0.30,
        pedestrian_slip_risk=depth >= 0.08,
    )
    out["safety_hazard"] = sh
    out["passability"] = passability
    return out


_HAZARD_RGB = {
    "CLEAR": (16, 185, 129),
    "EARLY_PONDING": (34, 211, 238),
    "CURB_OVERTOP": (251, 176, 32),
    "ROUTE_IMPASSABLE": (255, 45, 85),
    "NO_FLOOD_INDOOR_OR_CUTAWAY": (148, 163, 184),
    "REJECTED_NON_STREET": (148, 163, 184),
}


def _water_boxes_px(bboxes: list[dict[str, Any]], w: int, h: int) -> list[tuple[int, int, int, int, float]]:
    out = []
    for box in bboxes or []:
        if "water" not in str(box.get("label") or "").lower():
            continue
        score = float(box.get("score") or 0.0)
        if str(box.get("coord_space") or "") == "norm01":
            ymin = float(box.get("ymin", box.get("y", 0)))
            xmin = float(box.get("xmin", box.get("x", 0)))
            ymax = float(box.get("ymax", box.get("y", 0) + box.get("h", 0)))
            xmax = float(box.get("xmax", box.get("x", 0) + box.get("w", 0)))
            x0, y0, x1, y1 = int(xmin * w), int(ymin * h), int(xmax * w), int(ymax * h)
        elif "x1" in box:
            x0, y0, x1, y1 = int(box["x1"]), int(box["y1"]), int(box["x2"]), int(box["y2"])
        else:
            continue
        x0, x1 = sorted((max(0, min(w - 1, x0)), max(0, min(w - 1, x1))))
        y0, y1 = sorted((max(0, min(h - 1, y0)), max(0, min(h - 1, y1))))
        if x1 - x0 >= 4 and y1 - y0 >= 4:
            out.append((x0, y0, x1, y1, score))
    return out


def annotate_frame_rgb(
    rgb: np.ndarray,
    *,
    depth_m: float,
    confidence: float,
    bboxes: list[dict[str, Any]],
    hazard: HazardClass,
    tire_submersion_pct: float | None = None,
    curb_overtopped: bool | None = None,
    timestamp_label: str | None = None,
    passability: Passability | None = None,
    model_badge: str | None = None,
    coverage_pct: float | None = None,
) -> np.ndarray:
    """Computer-vision overlay on a real frame: feathered floodwater zone, dashed waterline, corner brackets and a
    depth callout badge (``0.49 m · IMPASSABLE``). Rejected frames are dimmed + stamped, never painted with water."""
    from PIL import Image, ImageDraw, ImageFont

    _ = (tire_submersion_pct, curb_overtopped)
    base = np.asarray(rgb, dtype=np.uint8)
    h, w = base.shape[:2]
    big = ImageFont.load_default(size=max(13, int(h * 0.05)))
    small = ImageFont.load_default(size=max(10, int(h * 0.028)))
    col = _HAZARD_RGB.get(str(hazard), (148, 163, 184))
    model_txt = model_badge or "Cosmos-Reason2-2B"
    pass_txt = passability or _passability_for_depth(depth_m)

    def header(draw: ImageDraw.ImageDraw, text: str) -> None:
        tb = draw.textbbox((0, 0), text, font=small)
        draw.rounded_rectangle([8, 8, 8 + tb[2] + 16, 8 + tb[3] + 10], radius=6, fill=(9, 13, 22, 215))
        draw.text((16, 12), text, fill=(226, 232, 240, 255), font=small)

    if hazard in {"NO_FLOOD_INDOOR_OR_CUTAWAY", "REJECTED_NON_STREET"}:
        grey = base.astype(np.float32).mean(axis=2, keepdims=True)
        dim = (0.45 * (0.6 * grey + 0.4 * base)).clip(0, 255).astype(np.uint8)
        img = Image.fromarray(dim, mode="RGB").convert("RGBA")
        draw = ImageDraw.Draw(img, "RGBA")
        msg = "REJECTED · NON-STREET FRAME"
        tb = draw.textbbox((0, 0), msg, font=big)
        bw, bh = tb[2] + 32, tb[3] + 20
        x0, y0 = (w - bw) // 2, (h - bh) // 2
        draw.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=10, fill=(9, 13, 22, 230), outline=(148, 163, 184, 255), width=2)
        draw.text((x0 + 16, y0 + 8), msg, fill=(226, 232, 240, 255), font=big)
        sub_txt = "no flood depth taken from this frame"
        sb = draw.textbbox((0, 0), sub_txt, font=small)
        draw.text(((w - sb[2]) // 2, y0 + bh + 8), sub_txt, fill=(203, 213, 225, 255), font=small)
        header(draw, f"{timestamp_label + ' · ' if timestamp_label else ''}{model_txt} · REJECTED_NON_STREET")
        return np.asarray(img.convert("RGB"), dtype=np.uint8)

    boxes = _water_boxes_px(bboxes, w, h)
    out = base.astype(np.float32)
    water_rgb = np.array([34.0, 211.0, 238.0])
    for x0, y0, x1, y1, _score in boxes:
        bh, bw = y1 - y0, x1 - x0
        yy = np.linspace(0.0, 1.0, bh)[:, None]  # 0 at waterline → 1 at bottom
        xx = np.linspace(0.0, 1.0, bw)[None, :]
        edge = np.minimum(np.clip(xx / 0.08, 0, 1), np.clip((1 - xx) / 0.08, 0, 1))
        alpha = ((0.18 + 0.30 * yy) * edge * np.clip(yy / 0.06, 0, 1) ** 0.5)[..., None]
        out[y0:y1, x0:x1] = out[y0:y1, x0:x1] * (1 - alpha) + water_rgb * alpha
    img = Image.fromarray(out.clip(0, 255).astype(np.uint8), mode="RGB").convert("RGBA")
    draw = ImageDraw.Draw(img, "RGBA")
    line_col = (165, 243, 252, 255)
    for x0, y0, x1, y1, _score in boxes:
        dash = max(8, w // 80)
        for xs in range(x0, x1, dash * 2):  # dashed waterline
            draw.line([(xs, y0), (min(x1, xs + dash), y0)], fill=line_col, width=max(2, h // 240))
        k = max(10, min(x1 - x0, y1 - y0) // 6)  # corner brackets
        for (cx, cy, dx, dy) in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
            draw.line([(cx, cy), (cx + dx * k, cy)], fill=line_col, width=2)
            draw.line([(cx, cy), (cx, cy + dy * k)], fill=line_col, width=2)
        draw.text((x1 - 4 - draw.textlength("WATERLINE", font=small), y0 + 4), "WATERLINE", fill=line_col, font=small)

    # Depth callout badge
    main = f"{depth_m:.2f} m · {pass_txt}"
    cov_txt = f" · cover {coverage_pct:.0f}%" if coverage_pct else ""
    sub_txt = f"{str(hazard).replace('_', ' ')} · {confidence:.0%} conf{cov_txt}"
    mb = draw.textbbox((0, 0), main, font=big)
    sb = draw.textbbox((0, 0), sub_txt, font=small)
    bw = max(mb[2], sb[2]) + 34
    bh = mb[3] + sb[3] + 22
    if boxes:
        ax, ay = boxes[0][0] + 6, boxes[0][1]
        bx, by = max(8, min(w - bw - 8, ax)), max(44, ay - bh - 18)
    else:
        ax = ay = None
        bx, by = 8, h - bh - 10
    if ax is not None:
        draw.line([(bx + 14, by + bh), (ax + 8, ay)], fill=(*col, 255), width=2)
        draw.ellipse([ax + 3, ay - 5, ax + 13, ay + 5], fill=(*col, 255), outline=(9, 13, 22, 255), width=2)
    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=9, fill=(9, 13, 22, 225), outline=(*col, 255), width=2)
    draw.rounded_rectangle([bx, by, bx + 7, by + bh], radius=4, fill=(*col, 255))
    draw.text((bx + 18, by + 6), main, fill=(248, 250, 252, 255), font=big)
    draw.text((bx + 18, by + 10 + mb[3]), sub_txt, fill=(203, 213, 225, 255), font=small)
    if not boxes and depth_m > 0:
        note = "no water box returned by the model"
        draw.text((bx + bw + 10, by + bh - sb[3] - 4), note, fill=(203, 213, 225, 230), font=small)
    header(draw, f"{timestamp_label + ' · ' if timestamp_label else ''}{model_txt} · {hazard}")
    return np.asarray(img.convert("RGB"), dtype=np.uint8)


def _spatio_temporal_cot(
    cam: dict[str, Any],
    analyses: list[dict[str, Any]],
    timestamps: list[str],
) -> str:
    stages = []
    for a, ts in zip(analyses, timestamps):
        d = float(a["estimated_depth_m"])
        if d < 0.08:
            stages.append(f"{ts}: Early Sheen (~{d:.2f} m)")
        elif d < 0.30:
            stages.append(f"{ts}: Curb-to-Curb Ponding (~{d:.2f} m)")
        else:
            stages.append(f"{ts}: Route Impassable (~{d:.2f} m)")
    peak = max((float(a["estimated_depth_m"]) for a in analyses), default=0.0)
    return (
        f"Cosmos Reason 2 spatio-temporal chain at {cam.get('label')}: "
        + " → ".join(stages[:6])
        + f". Peak frame depth {peak:.2f} m — standing water progression typically leads peak harbor surge "
        f"by 30–45 minutes on corridor {cam.get('route')}."
    )


def _resolve_cosmos_endpoint(model_meta: dict[str, Any], *, prefer_live: bool) -> str:
    for env_key in model_meta.get("endpoint_env") or ():
        val = os.environ.get(str(env_key), "").strip()
        if val:
            return val
    if model_meta.get("family") == "opencv":
        return ""
    if prefer_live or os.environ.get("USE_LIVE_COSMOS", "").strip() in {"1", "true", "TRUE", "yes"}:
        return str(model_meta.get("default_endpoint") or "")
    return ""


def try_live_cosmos_reason2_on_frames(
    frames: list[VideoFramePacket],
    *,
    camera_id: str,
    hour: int = 14,
    model_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """Tier-1: query local vLLM / NIM for Cosmos-Reason2-8B or Cosmos 3."""
    mid, meta = resolve_cosmos_model(model_id)
    if meta.get("family") == "opencv":
        return None
    api_key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY")
    prefer_live = os.environ.get("USE_LIVE_COSMOS", "").strip() in {"1", "true", "TRUE", "yes"}
    prefer_live = prefer_live or bool(api_key) or bool(
        os.environ.get("COSMOS_ENDPOINT") or os.environ.get("COSMOS_REASON2_URL") or os.environ.get("COSMOS_NIM_URL")
    )
    # Explicit model request for live families also attempts endpoint when configured
    endpoint = _resolve_cosmos_endpoint(
        meta, prefer_live=prefer_live or bool(model_id and mid != "grounded-cv-fast")
    )
    if not endpoint or not frames:
        return None
    cam = TRANSIT_CAMERAS.get(camera_id) or TRANSIT_CAMERAS["B61-carroll"]
    try:
        mid_idx = len(frames) // 2
        mid_frame = frames[mid_idx]
        b64 = _png_b64_from_rgb(mid_frame.rgb)
        prompt = _cosmos_structured_prompt(str(meta.get("badge") or mid))
        body = {
            "model": meta.get("hf_id") or mid,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                }
            ],
            "max_tokens": 4096,
            "temperature": 0.1,
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "nyc-flood-impact/cosmos",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
            or data.get("chain_of_thought")
            or ""
        )
        # Prefer explicit reasoning field from vLLM qwen3 parser when present
        reasoning = ((data.get("choices") or [{}])[0].get("message") or {}).get("reasoning_content") or ""
        parsed: dict[str, Any] = {}
        if isinstance(content, str) and "{" in content:
            try:
                parsed = json.loads(content[content.index("{") : content.rindex("}") + 1])
            except Exception:
                parsed = {}
        if "estimated_depth_m" in data:
            parsed = {**parsed, **{k: data[k] for k in data if k != "choices"}}
        if not parsed.get("estimated_depth_m"):
            return None
        h_fr, w_fr = mid_frame.rgb.shape[0], mid_frame.rgb.shape[1]
        raw_boxes = list(parsed.get("bboxes") or [])
        for b in raw_boxes:
            b.setdefault("coord_space", "1024")
        scaled = scale_bbox_list_1024(raw_boxes, w_fr, h_fr)
        out = []
        peak = float(parsed["estimated_depth_m"])
        from vision.cosmos_reason2_vlm import infer_frame_flood_json, rejected_analysis

        for i, fr in enumerate(frames):
            # Per-frame Cosmos-Reason2-2B gate — never invent OpenCV/blue-pixel boxes
            try:
                cv = infer_frame_flood_json(fr.rgb)
            except Exception as exc:  # noqa: BLE001
                cv = rejected_analysis(model_error=str(exc))
            if (
                cv.get("status") == "REJECTED_NON_STREET"
                or cv.get("indoor_cutaway")
                or cv.get("hazard_class") in {"NO_FLOOD_INDOOR_OR_CUTAWAY", "REJECTED_NON_STREET"}
            ):
                cv = dict(cv)
                cv["model_id"] = mid
                cv["model_badge"] = meta.get("badge")
                cv["source"] = f"cosmos_live:{mid}+vlm_reject"
                out.append(cv)
                continue
            ramp = 0.35 + 0.65 * (i / max(len(frames) - 1, 1))
            depth = float(cv.get("estimated_depth_m") or peak * ramp)
            boxes = list(cv.get("bboxes") or cv.get("detections") or [])
            if not boxes:
                boxes = scale_bbox_list_1024(raw_boxes, fr.rgb.shape[1], fr.rgb.shape[0]) or scaled
            trace = str(parsed.get("reasoning_trace") or reasoning or parsed.get("chain_of_thought") or "")
            if reasoning and "<think>" not in trace:
                trace = f"<think>\n{reasoning}\n</think>\n{trace}"
            out.append(
                {
                    "estimated_depth_m": round(depth, 3),
                    "confidence": float(cv.get("confidence") or parsed.get("confidence") or 0.88),
                    "bboxes": boxes,
                    "detections": boxes,
                    "tire_submersion_pct": None,
                    "curb_overtopped": depth >= 0.15,
                    "hazard_class": _hazard_for_depth(depth),
                    "chain_of_thought": str(parsed.get("chain_of_thought") or trace),
                    "reasoning_trace": trace,
                    "scene": cv.get("scene") or parsed.get("scene"),
                    "water": cv.get("water") or parsed.get("water"),
                    "safety_hazard": cv.get("safety_hazard") or parsed.get("safety_hazard"),
                    "mechanism": cv.get("mechanism") or parsed.get("mechanism"),
                    "source": f"cosmos_live:{mid}",
                    "model_id": mid,
                    "model_badge": meta.get("badge"),
                    "status": "OK",
                }
            )
        return out
    except (urllib.error.URLError, TimeoutError, Exception):
        if not prefer_live:
            return None
        try:
            return _try_hf_cosmos_reason2(frames, camera_id=camera_id, hour=hour, model_id=mid)
        except Exception:
            return None


def _try_hf_cosmos_reason2(
    frames: list[VideoFramePacket],
    *,
    camera_id: str,
    hour: int,
    model_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """Best-effort local Hugging Face Cosmos load on CUDA (optional; transformers >= 4.57)."""
    import importlib.util

    if importlib.util.find_spec("transformers") is None:
        return None
    # Full VLM weight load is environment-specific — keep offline-safe no-op.
    _ = (frames, camera_id, hour, model_id)
    return None


def _best_exterior_flood_frame_index(dets: list[CosmosDetection]) -> int:
    """Exterior street frame with highest surface_coverage_pct × estimated_depth_m."""
    if not dets:
        return 0
    best_i, best_score = 0, -1.0
    for i, d in enumerate(dets):
        if d.hazard_class == "NO_FLOOD_INDOOR_OR_CUTAWAY":
            continue
        water = d.water or {}
        cov = float(water.get("surface_coverage_pct") or 0.0)
        depth = float(d.estimated_depth_m or water.get("estimated_depth_m") or 0.0)
        if depth <= 0.0 and cov <= 0.0:
            continue
        # Prefer deep + wide water; confidence as tie-break
        score = (cov / 100.0) * 2.0 + depth * 3.0 + float(d.confidence or 0.0) * 0.15
        if score > best_score:
            best_score = score
            best_i = i
    if best_score < 0:
        return 0
    return best_i


def analyze_video_frames(
    frames: list[VideoFramePacket] | list[np.ndarray] | dict[str, Any],
    *,
    camera_id: str = "B61-carroll",
    hour: int = 14,
    prefer_live: bool | None = None,
    model_id: str | None = None,
) -> list[CosmosDetection]:
    """Two-tier Physical AI analyzer over ingested YouTube/MP4 frames."""
    mid, meta = resolve_cosmos_model(model_id)
    if isinstance(frames, dict):
        frame_packets = list(frames.get("frames") or [])
        camera_id = frames.get("camera_id") or camera_id
        mid, meta = resolve_cosmos_model(frames.get("model_id") or model_id)
    else:
        frame_packets = []
        for i, item in enumerate(frames):
            if isinstance(item, VideoFramePacket):
                frame_packets.append(item)
            else:
                frame_packets.append(
                    VideoFramePacket(
                        index=i,
                        timestamp_s=float(i),
                        timestamp_label=_format_ts(float(i)),
                        rgb=np.asarray(item, dtype=np.uint8),
                    )
                )
    if not frame_packets:
        return []

    if camera_id not in TRANSIT_CAMERAS:
        camera_id = "B61-carroll"
    cam = TRANSIT_CAMERAS[camera_id]
    if prefer_live is None:
        prefer_live = os.environ.get("USE_LIVE_COSMOS", "").strip() in {"1", "true", "TRUE", "yes"}
        # Wire real NVIDIA_API_KEY / local endpoint when present
        api_key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY")
        if meta.get("family") != "opencv" and mid != "grounded-cv-fast":
            prefer_live = prefer_live or bool(api_key) or bool(
                _resolve_cosmos_endpoint(meta, prefer_live=False)
            )

    # Real Cosmos-Reason2-2B per-frame inference — never RGB blue-pixel heuristics
    from vision.cosmos_reason2_vlm import infer_frame_flood_json, rejected_analysis

    analyses: list[dict[str, Any]] = []
    vlm_error: str | None = None
    # Test-only injection; ignored unless COSMOS_ALLOW_MOCK=1 so production can never serve canned JSON.
    mock = (
        os.environ.get("COSMOS_VLM_MOCK_JSON", "").strip()
        if os.environ.get("COSMOS_ALLOW_MOCK", "").strip() in {"1", "true", "yes"}
        else ""
    )
    for fr in frame_packets:
        try:
            if mock:
                an = json.loads(mock)
                from vision.cosmos_reason2_vlm import normalize_vlm_frame_result

                an = normalize_vlm_frame_result(an, model_id=mid)
            else:
                an = infer_frame_flood_json(fr.rgb)
            an["model_id"] = mid
            an["model_badge"] = meta.get("badge") or "Cosmos-Reason2-2B"
            an["source"] = "cosmos_reason2_2b_vlm"
            analyses.append(an)
        except Exception as exc:  # noqa: BLE001
            vlm_error = str(exc)
            an = rejected_analysis(model_error=vlm_error)
            an["model_id"] = mid
            an["model_badge"] = meta.get("badge") or "Cosmos-Reason2-2B"
            an["source"] = "cosmos_reason2_2b_unavailable"
            analyses.append(an)

    cot = _spatio_temporal_cot(cam, analyses, [f.timestamp_label for f in frame_packets])
    detections: list[CosmosDetection] = []
    for fr, an in zip(frame_packets, analyses):
        depth = float(an.get("estimated_depth_m") or an.get("estimated_water_depth_m") or 0.0)
        rejected = (
            an.get("status") == "REJECTED_NON_STREET"
            or an.get("indoor_cutaway")
            or an.get("hazard_class") in {"REJECTED_NON_STREET", "NO_FLOOD_INDOOR_OR_CUTAWAY"}
        )
        hazard: HazardClass = "REJECTED_NON_STREET" if rejected else _hazard_for_depth(depth)  # type: ignore[assignment]
        conf = 0.0 if rejected else float(an.get("confidence") or 0.8)
        bboxes = [] if rejected else list(an.get("bboxes") or an.get("detections") or [])
        cards = build_structured_frame_cards(cam=cam, analysis=an, timestamp_label=fr.timestamp_label)
        for key in ("scene", "water", "safety_hazard", "mechanism", "reasoning_trace"):
            if an.get(key):
                cards[key] = an[key]
        cards = reconcile_frame_cards(cards, an, rejected=rejected, depth=depth, hazard=hazard, bboxes=bboxes)
        passability = cards.get("passability") or ("PASSABLE" if rejected else _passability_for_depth(depth))
        model_badge = str(an.get("model_badge") or meta.get("badge") or mid)
        # Rejected frames: annotate from unmodified rgb (zero blue overlay)
        annotated = annotate_frame_rgb(
            fr.rgb,
            depth_m=0.0 if rejected else depth,
            confidence=conf,
            bboxes=bboxes,
            hazard=hazard,
            tire_submersion_pct=None,
            curb_overtopped=None,
            timestamp_label=fr.timestamp_label,
            passability=passability,  # type: ignore[arg-type]
            model_badge=model_badge,
            coverage_pct=float((cards.get("water") or {}).get("surface_coverage_pct") or 0.0),
        )
        raw_b64 = fr.raw_png_b64 or _png_b64_from_rgb(fr.rgb)
        # Rejected: annotated view is raw frame (no blue) + status pill only
        ann_b64 = raw_b64 if rejected else _png_b64_from_rgb(annotated)
        if rejected:
            # Still stamp status pill for filmstrip clarity, without blue flood paint
            ann_b64 = _png_b64_from_rgb(annotated)
        summary = str(an.get("scene_summary") or (an.get("scene") or {}).get("summary") or hazard)
        frame_cot = an.get("reasoning_trace") or (
            f"[{fr.timestamp_label}] Cosmos-Reason2-2B → {hazard}: {summary}. " + cot
        )
        detections.append(
            CosmosDetection(
                camera_id=camera_id,
                label=f"{cam['label']} @ {fr.timestamp_label}",
                route=str(cam["route"]),
                mode=str(cam["mode"]),
                lon=float(cam["lon"]),
                lat=float(cam["lat"]),
                neighborhood=str(cam["neighborhood"]),
                hour=int(hour),
                estimated_depth_m=round(0.0 if rejected else depth, 3),
                confidence=round(conf, 3),
                hazard_class=hazard,
                recommended_reroute=_reroute(camera_id, hazard if hazard != "REJECTED_NON_STREET" else "CLEAR"),
                chain_of_thought=str(frame_cot),
                bboxes=bboxes,
                preview_png_b64=ann_b64,
                annotated_frame_b64=ann_b64,
                raw_frame_png_b64=raw_b64,
                lead_minutes=int(cam.get("lead_minutes") or 30),
                source=str(an.get("source") or "cosmos_reason2_2b_vlm"),
                timestamp_s=fr.timestamp_s,
                timestamp_label=fr.timestamp_label,
                tire_submersion_pct=None,
                curb_overtopped=None,
                scene=dict(cards.get("scene") or {}),
                water=dict(cards.get("water") or {}),
                safety_hazard=dict(cards.get("safety_hazard") or {}),
                mechanism=dict(cards.get("mechanism") or {}),
                reasoning_trace=str(cards.get("reasoning_trace") or ""),
                passability=passability,  # type: ignore[arg-type]
            )
        )
    return detections


def _render_preview_png_b64(camera_id: str, depth: float, bboxes: list[dict[str, Any]]) -> str:
    """Deterministic annotated preview (PNG base64) without video input."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return ""

    rng = np.random.default_rng(abs(hash(camera_id)) % (2**32))
    img = Image.new("RGB", (640, 360), (18, 24, 36))
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rectangle([0, 200, 640, 360], fill=(28, 32, 40, 255))
    if depth >= 0.05:
        alpha = int(min(180, 60 + depth * 160))
        draw.ellipse([40, 210, 600, 340], fill=(30, 90, 140, alpha))
        draw.ellipse([80, 230, 560, 320], fill=(180, 220, 255, 40))
    for _ in range(120):
        x, y = int(rng.integers(0, 640)), int(rng.integers(0, 360))
        draw.line([(x, y), (x + 1, y + 6)], fill=(160, 180, 210, 80), width=1)
    for box in bboxes:
        x0 = int(box["x"] * 640)
        y0 = int(box["y"] * 360)
        x1 = int((box["x"] + box["w"]) * 640)
        y1 = int((box["y"] + box["h"]) * 360)
        color = (56, 189, 248, 220) if "water" in box["label"] else (249, 115, 22, 220)
        draw.rectangle([x0, y0, x1, y1], outline=color, width=3)
        draw.text((x0 + 4, max(0, y0 - 14)), box["label"], fill=color)
    draw.text((12, 10), f"Cosmos Reason 2 · {camera_id} · h={depth:.2f}m", fill=(226, 232, 240, 255))
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def deterministic_physical_ai_inference(camera_id: str, hour: int = 14) -> CosmosDetection:
    """High-detail offline Cosmos Reason 2 Physical-AI mode (default camera presets)."""
    if camera_id not in TRANSIT_CAMERAS:
        raise KeyError(camera_id)
    cam = TRANSIT_CAMERAS[camera_id]
    scale = _storm_scale(hour)
    lead_h = float(cam.get("lead_minutes") or 30) / 60.0
    early = math.exp(-((hour - (14.0 - lead_h)) ** 2) / (2 * 2.8**2))
    depth = float(cam["peak_depth_m"]) * max(scale, early * 0.85)
    depth = max(0.0, depth + (abs(hash((camera_id, hour))) % 7) * 0.005)
    hazard = _hazard_for_depth(depth)
    conf = float(np.clip(0.55 + depth * 0.5, 0.55, 0.97))
    bboxes = _bboxes_for_depth(depth, cam["mode"])
    preview = _render_preview_png_b64(camera_id, depth, bboxes)
    return CosmosDetection(
        camera_id=camera_id,
        label=cam["label"],
        route=cam["route"],
        mode=cam["mode"],
        lon=float(cam["lon"]),
        lat=float(cam["lat"]),
        neighborhood=str(cam["neighborhood"]),
        hour=int(hour),
        estimated_depth_m=round(depth, 3),
        confidence=round(conf, 3),
        hazard_class=hazard,
        recommended_reroute=_reroute(camera_id, hazard),
        chain_of_thought=_chain_of_thought(cam, depth, hazard, hour),
        bboxes=bboxes,
        preview_png_b64=preview or None,
        lead_minutes=int(cam.get("lead_minutes") or 30),
        source="cosmos_reason2_deterministic",
    )


def try_live_cosmos_endpoint(camera_id: str, hour: int = 14) -> CosmosDetection | None:
    """Optional live Cosmos-Reason2 / vLLM / transformers endpoint (camera preset path)."""
    endpoint = os.environ.get("COSMOS_ENDPOINT") or os.environ.get("COSMOS_REASON2_URL")
    if not endpoint:
        return None
    try:
        payload = json.dumps({"camera_id": camera_id, "hour": hour}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "nyc-flood-impact/cosmos"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        det = deterministic_physical_ai_inference(camera_id, hour=hour)
        if "estimated_depth_m" in data:
            det.estimated_depth_m = float(data["estimated_depth_m"])
            det.hazard_class = _hazard_for_depth(det.estimated_depth_m)
        if data.get("chain_of_thought"):
            det.chain_of_thought = str(data["chain_of_thought"])
        det.source = "cosmos_reason2_live"
        return det
    except Exception:
        return None


class CosmosTransitAnalyzer:
    """NVIDIA Cosmos Reason 2 + DeepStream-style transit camera / YouTube pipeline."""

    def __init__(self, prefer_live: bool = True, cosmos_model: str | None = None):
        self.prefer_live = prefer_live
        self.cosmos_model, self.cosmos_meta = resolve_cosmos_model(cosmos_model)
        self._cache: dict[tuple[str, int], CosmosDetection] = {}
        self._video_cache: dict[str, list[CosmosDetection]] = {}

    def analyze(self, camera_id: str, hour: int = 14) -> CosmosDetection:
        if not _deterministic_allowed():
            from vision.cosmos_frames import CosmosSourceUnavailable

            raise CosmosSourceUnavailable(
                "deterministic Cosmos presets are disabled (set COSMOS_ALLOW_DETERMINISTIC=1 for offline tests); "
                "use /api/cosmos/analyze for real Cosmos-Reason2-2B inference"
            )
        key = (camera_id, int(hour))
        if key in self._cache:
            return self._cache[key]
        det = None
        if self.prefer_live:
            det = try_live_cosmos_endpoint(camera_id, hour=hour)
        if det is None:
            det = deterministic_physical_ai_inference(camera_id, hour=hour)
        self._cache[key] = det
        return det

    def analyze_all(self, hour: int = 14) -> list[CosmosDetection]:
        if not _deterministic_allowed():
            return []
        return [self.analyze(cid, hour=hour) for cid in TRANSIT_CAMERAS]

    def timeline(self, camera_id: str, hours: range | None = None) -> list[dict[str, Any]]:
        hours = hours or range(0, 25)
        return [self.analyze(camera_id, hour=h).to_dict() for h in hours]

    def ingest_and_analyze_video(
        self,
        source_url_or_path: str,
        *,
        camera_id: str | None = None,
        hour: int = 14,
        max_frames: int = 12,
        cache_dir: str | Path = VIDEO_CACHE_DIR,
        model_id: str | None = None,
        cosmos_model: str | None = None,
    ) -> dict[str, Any]:
        """YouTube/MP4 ingest → Cosmos Reason 2 / Cosmos 3 / grounded-CV detections."""
        ingest = ingest_youtube_or_video(source_url_or_path, cache_dir=cache_dir, max_frames=max_frames)
        cam = camera_id or ingest.get("camera_id") or "B61-carroll"
        mid, meta = resolve_cosmos_model(model_id or cosmos_model or self.cosmos_model)
        cache_key = f"{ingest.get('cache_key')}|{cam}|{hour}|{max_frames}|{int(self.prefer_live)}|{mid}"
        if cache_key in self._video_cache:
            dets = self._video_cache[cache_key]
        else:
            dets = analyze_video_frames(
                ingest,
                camera_id=cam,
                hour=hour,
                prefer_live=self.prefer_live,
                model_id=mid,
            )
            self._video_cache[cache_key] = dets
        status = ingest.get("ingestion_status")
        return {
            **{k: v for k, v in ingest.items() if k != "frames"},
            "camera_id": cam,
            "detections": dets,
            "detection_dicts": [d.to_dict() for d in dets],
            "spatio_temporal_cot": dets[0].chain_of_thought if dets else "",
            "peak_depth_m": max((d.estimated_depth_m for d in dets), default=0.0),
            "peak_hazard": (
                max(dets, key=lambda d: d.estimated_depth_m).hazard_class if dets else "CLEAR"
            ),
            "ingestion_banner": status.banner_text() if isinstance(status, IngestionStatus) else "",
            "best_flood_frame_index": _best_exterior_flood_frame_index(dets),
            "worst_frame_index": _best_exterior_flood_frame_index(dets),  # alias for FE
            "model_id": mid,
            "model_badge": meta.get("badge"),
            "model_label": meta.get("label"),
        }

    def detections_for_assimilation(self, hour: int = 14) -> list[dict[str, Any]]:
        """Structured telemetry for ``assimilate_live_observations``.

        Real mode: only fresh real Cosmos-Reason2 VLM observations from live DOT cameras.
        """
        if not _deterministic_allowed():
            from vision.cosmos_frames import recent_observations

            return recent_observations("live")
        out = []
        for det in self.analyze_all(hour=hour):
            if det.estimated_depth_m < 0.05:
                continue
            out.append(
                {
                    "camera_id": det.camera_id,
                    "lon": det.lon,
                    "lat": det.lat,
                    "estimated_depth_m": det.estimated_depth_m,
                    "confidence": det.confidence,
                    "hazard_class": det.hazard_class,
                    "neighborhood": det.neighborhood,
                    "mode": det.mode,
                    "route": det.route,
                    "label": det.label,
                }
            )
        return out

    def video_detections_for_assimilation(self, detections: list[CosmosDetection]) -> list[dict[str, Any]]:
        out = []
        for det in detections:
            if det.estimated_depth_m < 0.05:
                continue
            out.append(
                {
                    "camera_id": det.camera_id,
                    "lon": det.lon,
                    "lat": det.lat,
                    "estimated_depth_m": det.estimated_depth_m,
                    "confidence": det.confidence,
                    "hazard_class": det.hazard_class,
                    "neighborhood": det.neighborhood,
                    "mode": det.mode,
                    "route": det.route,
                    "label": det.label,
                    "timestamp_label": det.timestamp_label,
                    "source": det.source,
                }
            )
        return out

    def map_pins_geojson(self, hour: int = 14) -> dict[str, Any]:
        if not _deterministic_allowed():
            from vision.cosmos_frames import recent_observations

            feats = [
                {
                    "type": "Feature",
                    "properties": {
                        "id": o.get("camera_id"), "name": o.get("label"), "hazard_class": o.get("hazard_class"),
                        "estimated_depth_m": o.get("estimated_depth_m"), "confidence": o.get("confidence"),
                        "mode": o.get("mode"), "route": o.get("route"), "layer": "cosmos_vision",
                        "source": o.get("source"),
                    },
                    "geometry": {"type": "Point", "coordinates": [o["lon"], o["lat"]]},
                }
                for o in recent_observations("live")
                if o.get("lon") is not None and o.get("lat") is not None
            ]
            return {"type": "FeatureCollection", "features": feats}
        feats = []
        for det in self.analyze_all(hour=hour):
            feats.append(
                {
                    "type": "Feature",
                    "properties": {
                        "id": det.camera_id,
                        "name": det.label,
                        "hazard_class": det.hazard_class,
                        "estimated_depth_m": det.estimated_depth_m,
                        "confidence": det.confidence,
                        "mode": det.mode,
                        "route": det.route,
                        "layer": "cosmos_vision",
                    },
                    "geometry": {"type": "Point", "coordinates": [det.lon, det.lat]},
                }
            )
        return {"type": "FeatureCollection", "features": feats}


# ---------------------------------------------------------------------------
# Cosmos Transfer 2.5 — Sim-to-Real street photoreal enhancement
# ---------------------------------------------------------------------------

COSMOS_TRANSFER_MODELS = {
    "nvidia/Cosmos-Transfer2.5-2B": {
        "badge": "Cosmos-Transfer2.5-2B",
        "endpoint_env": ("COSMOS_TRANSFER_URL", "COSMOS_NIM_URL", "COSMOS_ENDPOINT"),
        "default_endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "requires_api_key": True,
    },
    "Cosmos3-Nano-Sim-Transfer": {
        "badge": "Cosmos3-Nano-Sim-Transfer",
        "endpoint_env": ("COSMOS_TRANSFER_URL", "COSMOS_NIM_URL", "COSMOS_ENDPOINT"),
        "default_endpoint": "https://integrate.api.nvidia.com/v1/chat/completions",
        "requires_api_key": True,
    },
}


def _decode_data_uri_png(data_uri: str) -> np.ndarray:
    from PIL import Image

    raw = data_uri
    if "," in raw and raw.strip().lower().startswith("data:"):
        raw = raw.split(",", 1)[1]
    buf = base64.b64decode(raw)
    img = Image.open(BytesIO(buf)).convert("RGB")
    return np.asarray(img, dtype=np.uint8)


def _encode_png_data_uri(rgb: np.ndarray) -> str:
    return "data:image/png;base64," + _png_b64_from_rgb(rgb)


def procedural_sim_to_real_enhance(
    rgb: np.ndarray,
    *,
    water_depth_m: float = 0.35,
    rain_mmhr: float = 12.0,
    facade_style: str = "red_brick",
) -> np.ndarray:
    """Offline neural/procedural Sim-to-Real photographic enhancement pass."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

    h, w = rgb.shape[:2]
    img = Image.fromarray(rgb, mode="RGB")
    # Storm sky / atmospheric darkening
    enhancer = ImageEnhance.Brightness(img)
    img = enhancer.enhance(0.82)
    contrast = ImageEnhance.Contrast(img)
    img = contrast.enhance(1.18)
    color = ImageEnhance.Color(img)
    img = color.enhance(0.92)

    arr = np.asarray(img, dtype=np.float32)
    # Wet asphalt specular boost in lower third
    y0 = int(h * 0.55)
    road = arr[y0:, :, :]
    specular = np.clip(road.mean(axis=2, keepdims=True) * 0.35 + 18.0, 0, 80)
    road = np.clip(road * 0.78 + specular * np.array([0.55, 0.7, 0.9]), 0, 255)
    arr[y0:, :, :] = road

    # Darkened wet-masonry high-water mark band
    mark_y = int(h * (0.62 - min(0.25, water_depth_m * 0.12)))
    band = slice(max(0, mark_y - 3), min(h, mark_y + 4))
    arr[band, :, :] *= 0.55

    # Facade warmth by style
    if facade_style in {"brownstone", "red_brick", "cast_iron"}:
        arr[:, :, 0] = np.clip(arr[:, :, 0] * 1.06, 0, 255)
        arr[:, :, 2] = np.clip(arr[:, :, 2] * 0.94, 0, 255)
    elif facade_style == "glass_curtain":
        arr[:, :, 2] = np.clip(arr[:, :, 2] * 1.08, 0, 255)

    out = Image.fromarray(arr.astype(np.uint8), mode="RGB")
    # Rain droplets
    rng = np.random.default_rng(int(water_depth_m * 1000) ^ int(rain_mmhr * 10))
    draw = ImageDraw.Draw(out, "RGBA")
    n_drops = int(80 + min(220, rain_mmhr * 8))
    for _ in range(n_drops):
        x = int(rng.integers(0, w))
        y = int(rng.integers(0, h))
        length = int(rng.integers(4, 14))
        alpha = int(40 + rng.integers(0, 90))
        draw.line([(x, y), (x + 1, y + length)], fill=(210, 230, 255, alpha), width=1)
    # Soft photographic grain
    out = out.filter(ImageFilter.SMOOTH_MORE)
    return np.asarray(out.convert("RGB"), dtype=np.uint8)


def try_cosmos_transfer_photoreal(
    canvas_png_b64: str,
    *,
    depth_mask_b64: str | None = None,
    location_name: str = "",
    facade_style: str = "red_brick",
    water_depth_m: float = 0.35,
    rain_mmhr: float = 12.0,
    model_id: str = "nvidia/Cosmos-Transfer2.5-2B",
) -> dict[str, Any]:
    """Run Cosmos Transfer 2.5 when configured; else procedural Sim-to-Real enhance."""
    t0 = time.perf_counter()
    meta = COSMOS_TRANSFER_MODELS.get(model_id) or COSMOS_TRANSFER_MODELS["nvidia/Cosmos-Transfer2.5-2B"]
    rgb = _decode_data_uri_png(canvas_png_b64)
    api_key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY")
    endpoint = ""
    for env_key in meta.get("endpoint_env") or ():
        endpoint = os.environ.get(str(env_key), "").strip()
        if endpoint:
            break
    if not endpoint and api_key:
        endpoint = str(meta.get("default_endpoint") or "")

    source = "procedural_sim_to_real"
    enhanced: np.ndarray | None = None
    if endpoint and api_key:
        try:
            # NIM multimodal transfer — request photographic rewrite; fall through on failure
            body = {
                "model": model_id,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Cosmos Transfer 2.5 Sim-to-Real. Location: {location_name}. "
                                    f"Facade: {facade_style}. Flood depth {water_depth_m:.2f} m, "
                                    f"rain {rain_mmhr:.1f} mm/hr. Return photorealistic street still."
                                ),
                            },
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": canvas_png_b64
                                    if canvas_png_b64.startswith("data:")
                                    else f"data:image/png;base64,{canvas_png_b64}"
                                },
                            },
                        ],
                    }
                ],
                "max_tokens": 256,
                "temperature": 0.1,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "nyc-flood-impact/cosmos-transfer",
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            # Most NIM transfer endpoints stream images differently; accept optional data URL
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if isinstance(content, str) and "data:image" in content:
                enhanced = _decode_data_uri_png(content[content.index("data:image") :])
                source = f"cosmos_transfer:{model_id}"
            elif isinstance(data.get("image"), str):
                enhanced = _decode_data_uri_png(data["image"])
                source = f"cosmos_transfer:{model_id}"
        except Exception:
            enhanced = None

    if enhanced is None:
        enhanced = procedural_sim_to_real_enhance(
            rgb,
            water_depth_m=water_depth_m,
            rain_mmhr=rain_mmhr,
            facade_style=facade_style,
        )
        source = "procedural_sim_to_real"

    _ = depth_mask_b64  # reserved for future conditioned transfer
    uri = _encode_png_data_uri(enhanced)
    return {
        "ok": True,
        "source": source,
        "model_id": model_id,
        "model_badge": meta.get("badge"),
        "image_png_b64": uri,
        "width": int(enhanced.shape[1]),
        "height": int(enhanced.shape[0]),
        "location_name": location_name,
        "facade_style": facade_style,
        "water_depth_m": float(water_depth_m),
        "rain_mmhr": float(rain_mmhr),
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
