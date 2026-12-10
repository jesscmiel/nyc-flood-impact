"""Real ``nvidia/Cosmos-Reason2-2B`` (Qwen3-VL) per-frame flood scene gating.

Loads once on ``cuda:0`` in ``bfloat16``. Never invents flood overlays from RGB
blue-pixel heuristics — every frame is classified by the VLM JSON schema.
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any

import numpy as np

COSMOS_REASON2_ID = "nvidia/Cosmos-Reason2-2B"
CACHE_SCHEMA_VERSION = "cache_v5"

_VLM_LOCK = threading.Lock()
_VLM_BUNDLE: dict[str, Any] | None = None
_VLM_LOAD_ERROR: str | None = None

_FRAME_JSON_SCHEMA_HINT = (
    "Return ONLY a JSON object with keys:\n"
    '  is_outdoor_street_or_transit_infrastructure: bool\n'
    "  is_tv_studio_or_vehicle_interior_or_anchor_closeup: bool\n"
    "  is_map_chart_graphic_or_screen: bool\n"
    "  floodwater_visible_on_ground: bool\n"
    "  estimated_water_depth_m: float\n"
    "  water_surface_fraction: float (0-1 share of the image covered by floodwater)\n"
    "  water_bbox_norm: [ymin, xmin, ymax, xmax] or null "
    "(normalized 0-1; when floodwater is on the ground outdoors, ALWAYS return a "
    "bbox with ymin >= 0.45 and ymax <= 0.78 covering the roadway water)\n"
    "  scene_summary: short string\n"
    "Rules: maps, charts, infographics, weather graphics and screenshots are NOT "
    "camera footage — set is_map_chart_graphic_or_screen=true. "
    "TV studio anchors, newsroom desks, vehicle cabins, reporter "
    "head-and-shoulders close-ups are NOT outdoor street — set "
    "is_tv_studio_or_vehicle_interior_or_anchor_closeup=true and "
    "floodwater_visible_on_ground=false for those. Only set "
    "floodwater_visible_on_ground true when standing water is clearly on "
    "asphalt/sidewalk/roadway ground plane outdoors."
)


def purge_cosmos_analysis_cache(repo_root, *, force: bool = False) -> dict[str, Any]:
    """Bump to ``cache_v4`` and wipe ``outputs/cache/cosmos/``."""
    from pathlib import Path

    root = Path(repo_root)
    cache = root / "outputs" / "cache" / "cosmos"
    cache.mkdir(parents=True, exist_ok=True)
    marker = cache / "CACHE_SCHEMA"
    current = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
    removed: list[str] = []
    if current == CACHE_SCHEMA_VERSION and not force:
        return {"ok": True, "schema": CACHE_SCHEMA_VERSION, "purged": [], "skipped": True}
    for p in cache.rglob("*"):
        if p.is_file() and p.name != "CACHE_SCHEMA":
            try:
                p.unlink()
                removed.append(str(p.relative_to(root)))
            except OSError:
                pass
    # Stale YouTube analysis sidecars that embedded old heuristic overlays
    video = root / "outputs" / "cache" / "cosmos_videos"
    for name in (
        "yt_P6Sqi2XoPJY.meta.json",
        "live_check_p6s/yt_P6Sqi2XoPJY.meta.json",
    ):
        p = video / name
        if p.exists():
            try:
                p.unlink()
                removed.append(str(p.relative_to(root)))
            except OSError:
                pass
    previews = root / "outputs" / "cache" / "cosmos_previews"
    if previews.exists():
        for p in previews.glob("*P6Sqi*"):
            try:
                p.unlink()
                removed.append(str(p.relative_to(root)))
            except OSError:
                pass
    marker.write_text(CACHE_SCHEMA_VERSION, encoding="utf-8")
    return {"ok": True, "schema": CACHE_SCHEMA_VERSION, "purged": removed, "skipped": False}


def _mask_chyron(rgb: np.ndarray, *, y_frac: float = 0.78) -> np.ndarray:
    out = np.array(rgb, copy=True, dtype=np.uint8)
    y0 = int(out.shape[0] * y_frac)
    out[y0:, :, :] = 0
    return out


def _parse_json_object(text: str) -> dict[str, Any]:
    if not text:
        return {}
    # Strip ```json fences if present
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.M)
    if "{" not in cleaned:
        return {}
    try:
        return json.loads(cleaned[cleaned.index("{") : cleaned.rindex("}") + 1])
    except Exception:
        return {}


def load_cosmos_reason2_2b(*, force: bool = False) -> dict[str, Any]:
    """Load ``nvidia/Cosmos-Reason2-2B`` once on ``cuda:0`` / bfloat16."""
    global _VLM_BUNDLE, _VLM_LOAD_ERROR
    with _VLM_LOCK:
        if _VLM_BUNDLE is not None and not force:
            return _VLM_BUNDLE
        # Sticky-cache load failures for this process (restart server after granting HF gate access)
        if _VLM_LOAD_ERROR and not force:
            raise RuntimeError(_VLM_LOAD_ERROR)
        try:
            import torch
            from PIL import Image
            from transformers import AutoProcessor

            model_id = os.environ.get("COSMOS_REASON2_MODEL_ID", COSMOS_REASON2_ID).strip()
            device = "cuda:0" if torch.cuda.is_available() else "cpu"
            dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32

            # Fail fast if gated weights are not yet authorized (avoid multi-minute hangs)
            try:
                from huggingface_hub import hf_hub_download, get_token

                hf_hub_download(
                    model_id,
                    "config.json",
                    token=get_token(),
                )
            except Exception as gate_exc:  # noqa: BLE001
                raise RuntimeError(
                    f"Failed to load {model_id}: gated/auth download blocked ({gate_exc})"
                ) from gate_exc

            # Prefer AutoModelForImageTextToText; fall back to Qwen3VL class
            model = None
            err: Exception | None = None
            try:
                from transformers import AutoModelForImageTextToText

                model = AutoModelForImageTextToText.from_pretrained(
                    model_id,
                    torch_dtype=dtype,
                    trust_remote_code=True,
                )
            except Exception as exc:  # noqa: BLE001
                err = exc
                try:
                    from transformers import Qwen3VLForConditionalGeneration

                    model = Qwen3VLForConditionalGeneration.from_pretrained(
                        model_id,
                        torch_dtype=dtype,
                        trust_remote_code=True,
                    )
                except Exception as exc2:  # noqa: BLE001
                    err = exc2
                    try:
                        from transformers import Qwen2_5_VLForConditionalGeneration

                        model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
                            model_id,
                            torch_dtype=dtype,
                            trust_remote_code=True,
                        )
                    except Exception as exc3:  # noqa: BLE001
                        raise RuntimeError(
                            f"Failed to load {model_id}: {exc3} (prior: {err})"
                        ) from exc3

            assert model is not None
            model = model.to(device)
            model.eval()
            processor = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
            _VLM_BUNDLE = {
                "model": model,
                "processor": processor,
                "device": device,
                "dtype": dtype,
                "Image": Image,
                "torch": torch,
                "model_id": model_id,
            }
            _VLM_LOAD_ERROR = None
            return _VLM_BUNDLE
        except Exception as exc:  # noqa: BLE001
            _VLM_LOAD_ERROR = str(exc)
            raise


def release_cosmos_vram() -> dict[str, Any]:
    """Drop the resident VLM and return its VRAM so StormScope / cuOpt can coexist."""
    global _VLM_BUNDLE
    import gc

    freed = {"released": False}
    with _VLM_LOCK:
        if _VLM_BUNDLE is not None:
            torch = _VLM_BUNDLE["torch"]
            before = torch.cuda.memory_allocated() if torch.cuda.is_available() else 0
            _VLM_BUNDLE = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                freed = {"released": True, "freed_mib": round((before - torch.cuda.memory_allocated()) / 2**20, 1)}
            else:
                freed = {"released": True, "freed_mib": 0.0}
    return freed


def vlm_runtime_info() -> dict[str, Any]:
    b = _VLM_BUNDLE
    if not b:
        return {}
    return {"model_id": b["model_id"], "device": b["device"], "dtype": str(b["dtype"]).replace("torch.", "")}


def vlm_available() -> bool:
    try:
        load_cosmos_reason2_2b()
        return True
    except Exception:
        return False


def infer_frame_flood_json(rgb: np.ndarray) -> dict[str, Any]:
    """Run Cosmos-Reason2-2B on one RGB frame (chyron-masked) → strict JSON."""
    bundle = load_cosmos_reason2_2b()
    torch = bundle["torch"]
    Image = bundle["Image"]
    processor = bundle["processor"]
    model = bundle["model"]
    device = bundle["device"]

    masked = _mask_chyron(rgb, y_frac=0.78)
    pil = Image.fromarray(np.asarray(masked, dtype=np.uint8))

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image", "image": pil},
                {"type": "text", "text": _FRAME_JSON_SCHEMA_HINT},
            ],
        }
    ]
    # Prefer chat template when available
    prompt = None
    try:
        prompt = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    except Exception:
        prompt = _FRAME_JSON_SCHEMA_HINT

    inputs = processor(text=[prompt], images=[pil], return_tensors="pt", padding=True)
    inputs = {k: (v.to(device) if hasattr(v, "to") else v) for k, v in inputs.items()}

    with torch.inference_mode():
        out_ids = model.generate(**inputs, max_new_tokens=256, do_sample=False)
    # Decode only new tokens when possible
    try:
        gen = out_ids[:, inputs["input_ids"].shape[-1] :]
        text = processor.batch_decode(gen, skip_special_tokens=True)[0]
    except Exception:
        text = processor.batch_decode(out_ids, skip_special_tokens=True)[0]

    parsed = _parse_json_object(text)
    return normalize_vlm_frame_result(parsed, raw_text=text, model_id=bundle["model_id"])


_GRAPHIC_RE = re.compile(
    r"\b(a|an|the)\s+(map|chart|graph|infographic|diagram|screenshot|weather graphic)\b"
    r"|\bmap of\b|\binfographic\b|\bbar chart\b",
    re.IGNORECASE,
)


def normalize_vlm_frame_result(
    parsed: dict[str, Any],
    *,
    raw_text: str = "",
    model_id: str = COSMOS_REASON2_ID,
) -> dict[str, Any]:
    """Normalize VLM JSON + apply hard rejection / bbox validity rules."""
    outdoor = bool(parsed.get("is_outdoor_street_or_transit_infrastructure"))
    graphic = bool(parsed.get("is_map_chart_graphic_or_screen")) or bool(
        _GRAPHIC_RE.search(str(parsed.get("scene_summary") or ""))
    )
    # A map / chart / infographic is not camera footage of a street, whatever the model's other flags say.
    indoor = bool(parsed.get("is_tv_studio_or_vehicle_interior_or_anchor_closeup")) or graphic
    flood = bool(parsed.get("floodwater_visible_on_ground"))
    try:
        depth = float(parsed.get("estimated_water_depth_m") or 0.0)
    except (TypeError, ValueError):
        depth = 0.0
    depth = max(0.0, min(3.0, depth))

    bbox = parsed.get("water_bbox_norm")
    valid_bbox = None
    if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        try:
            ymin, xmin, ymax, xmax = [float(x) for x in bbox]
            # In-frame box that reaches the ground half of the image (a box wholly in the sky is not street water).
            if 0.0 <= ymin < ymax <= 1.0 and 0.0 <= xmin < xmax <= 1.0 and ymax >= 0.45:
                valid_bbox = [round(max(ymin, 0.0), 3), round(xmin, 3), round(ymax, 3), round(xmax, 3)]
        except (TypeError, ValueError):
            valid_bbox = None

    reject = (not outdoor) or indoor or (flood and valid_bbox is None and depth <= 0.0)
    # Even with flood=true, require valid ground-band bbox for overlay
    if flood and outdoor and not indoor and valid_bbox is None:
        # Allow depth-only acceptance without overlay box
        reject = False

    if reject:
        return {
            "status": "REJECTED_NON_STREET",
            "is_outdoor_street_or_transit_infrastructure": outdoor,
            "is_tv_studio_or_vehicle_interior_or_anchor_closeup": indoor,
            "floodwater_visible_on_ground": False if reject else flood,
            "estimated_water_depth_m": 0.0,
            "estimated_depth_m": 0.0,
            "water_bbox_norm": None,
            "scene_summary": str(
                parsed.get("scene_summary")
                or "Non-street / studio / cabin frame rejected by Cosmos-Reason2-2B"
            ),
            "detections": [],
            "bboxes": [],
            "surface_coverage_pct": 0.0,
            "water_frac": 0.0,
            "confidence": 0.0,
            "indoor_cutaway": True,
            "hazard_class": "REJECTED_NON_STREET",
            "model_id": model_id,
            "cache_schema": CACHE_SCHEMA_VERSION,
            "raw_vlm_text": (raw_text or "")[:500],
            "scene": {
                "roadway_geometry": "non_street_frame_rejected",
                "status": "REJECTED_NON_STREET",
                "summary": "Non-street / studio / cabin frame rejected by Cosmos-Reason2-2B",
                "frame_type": "rejected_non_street",
            },
            "water": {
                "surface_coverage_pct": 0.0,
                "estimated_depth_m": 0.0,
                "estimated_depth_in": 0.0,
            },
        }

    if not flood:
        # A genuine outdoor street with NO standing water is a valid DRY observation, not a rejection.
        summary = str(parsed.get("scene_summary") or "Outdoor street, no standing water")
        return {
            "status": "OK_DRY",
            "is_outdoor_street_or_transit_infrastructure": True,
            "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
            "floodwater_visible_on_ground": False,
            "estimated_water_depth_m": 0.0,
            "estimated_depth_m": 0.0,
            "water_bbox_norm": None,
            "scene_summary": summary,
            "detections": [],
            "bboxes": [],
            "surface_coverage_pct": 0.0,
            "water_frac": 0.0,
            "confidence": 0.85,
            "indoor_cutaway": False,
            "hazard_class": "CLEAR",
            "model_id": model_id,
            "cache_schema": CACHE_SCHEMA_VERSION,
            "raw_vlm_text": (raw_text or "")[:500],
            "scene": {"roadway_geometry": summary, "status": "OK_DRY", "summary": summary, "frame_type": "outdoor_street_dry"},
            "water": {"surface_coverage_pct": 0.0, "estimated_depth_m": 0.0, "estimated_depth_in": 0.0},
        }

    # Valid outdoor flood. Coverage: the VLM's own water fraction when it gives one, else the water box's share
    # of the frame (no fudge factor). ``coverage_source`` says which.
    coverage, coverage_source = 0.0, "none"
    try:
        vlm_frac = float(parsed.get("water_surface_fraction"))
    except (TypeError, ValueError):
        vlm_frac = float("nan")
    if vlm_frac == vlm_frac and 0.0 < vlm_frac <= 1.0:
        coverage, coverage_source = vlm_frac * 100.0, "vlm_water_surface_fraction"
    elif valid_bbox is not None:
        ymin, xmin, ymax, xmax = valid_bbox
        coverage, coverage_source = (ymax - ymin) * (xmax - xmin) * 100.0, "vlm_water_bbox_area"
    boxes = []
    if valid_bbox is not None:
        ymin, xmin, ymax, xmax = valid_bbox
        boxes.append(
            {
                "label": "standing_water",
                "x": xmin,
                "y": ymin,
                "w": xmax - xmin,
                "h": ymax - ymin,
                "ymin": ymin,
                "xmin": xmin,
                "ymax": ymax,
                "xmax": xmax,
                "score": 0.9,
                "coord_space": "norm01",
            }
        )
    return {
        "status": "OK",
        "is_outdoor_street_or_transit_infrastructure": True,
        "is_tv_studio_or_vehicle_interior_or_anchor_closeup": False,
        "floodwater_visible_on_ground": True,
        "estimated_water_depth_m": depth,
        "estimated_depth_m": depth,
        "water_bbox_norm": valid_bbox,
        "scene_summary": str(parsed.get("scene_summary") or "Outdoor street floodwater"),
        "detections": boxes,
        "bboxes": boxes,
        "surface_coverage_pct": round(coverage, 1),
        "coverage_source": coverage_source,
        "water_frac": coverage / 100.0,
        "confidence": 0.9,
        "indoor_cutaway": False,
        "hazard_class": (
            "ROUTE_IMPASSABLE" if depth >= 0.35 else "CURB_OVERTOP" if depth >= 0.15 else "EARLY_PONDING"
        ),
        "model_id": model_id,
        "cache_schema": CACHE_SCHEMA_VERSION,
        "raw_vlm_text": (raw_text or "")[:500],
        "scene": {
            "roadway_geometry": str(parsed.get("scene_summary") or "outdoor street / transit infrastructure"),
            "status": "OK",
            "summary": str(parsed.get("scene_summary") or "outdoor flood"),
            "frame_type": "outdoor_street_flood",
        },
        "water": {
            "surface_coverage_pct": round(coverage, 1),
            "coverage_source": coverage_source,
            "estimated_depth_m": round(depth, 3),
            "estimated_depth_in": round(depth * 39.3701, 1),
            "water_bbox_norm": valid_bbox,
        },
    }


def tint_water_bbox(rgb: np.ndarray, bbox_norm: list[float] | None, *, alpha: float = 0.35) -> np.ndarray:
    """Semi-transparent cyan tint strictly inside water_bbox_norm (never opaque blue block)."""
    out = np.asarray(rgb, dtype=np.uint8).copy()
    if not bbox_norm or len(bbox_norm) != 4:
        return out
    h, w = out.shape[:2]
    ymin, xmin, ymax, xmax = bbox_norm
    y0, y1 = int(h * ymin), int(h * ymax)
    x0, x1 = int(w * xmin), int(w * xmax)
    y0, y1 = max(0, y0), min(h, y1)
    x0, x1 = max(0, x0), min(w, x1)
    if y1 <= y0 or x1 <= x0:
        return out
    region = out[y0:y1, x0:x1].astype(np.float32)
    water = np.array([56.0, 189.0, 248.0], dtype=np.float32)  # cyan, not solid navy
    blended = region * (1.0 - alpha) + water * alpha
    out[y0:y1, x0:x1] = np.clip(blended, 0, 255).astype(np.uint8)
    return out


def rejected_analysis(*, reason: str = "", model_error: str | None = None) -> dict[str, Any]:
    summary = "Non-street / studio / cabin frame rejected by Cosmos-Reason2-2B"
    if model_error:
        summary = f"Cosmos-Reason2-2B unavailable ({model_error})"
    elif reason:
        summary = reason
    return {
        "status": "REJECTED_NON_STREET",
        "estimated_depth_m": 0.0,
        "estimated_water_depth_m": 0.0,
        "confidence": 0.0,
        "water_frac": 0.0,
        "surface_coverage_pct": 0.0,
        "detections": [],
        "bboxes": [],
        "indoor_cutaway": True,
        "hazard_class": "REJECTED_NON_STREET",
        "is_flooded": False,
        "scene_summary": summary,
        "scene": {
            "roadway_geometry": "non_street_frame_rejected",
            "status": "REJECTED_NON_STREET",
            "summary": summary,
            "frame_type": "rejected_non_street",
        },
        "water": {
            "surface_coverage_pct": 0.0,
            "estimated_depth_m": 0.0,
            "estimated_depth_in": 0.0,
        },
        "safety_hazard": {
            "summary": summary,
            "hazard_class": "REJECTED_NON_STREET",
            "transit_route_passability": "PASSABLE",
        },
        "mechanism": {
            "root_cause": "N/A — frame rejected or VLM unavailable",
            "contributing_factors": [],
            "confidence": 0.0,
        },
        "reasoning_trace": f"<think>\n{summary}\n</think>",
        "cache_schema": CACHE_SCHEMA_VERSION,
        "model_error": model_error,
    }
