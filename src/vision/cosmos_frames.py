"""Real frame acquisition + observation store for Cosmos-Reason2-2B.

Live  → NYC DOT traffic-camera snapshots (webcams.nyctmc.org), several frames a few seconds apart.
Historical → locally archived real Hurricane Ida footage (``data/raw/cosmos/ida_footage.json``).
No synthetic MP4, no canned preset URL: when no real frame can be had, ``CosmosSourceUnavailable``.
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
OBS_DIR = REPO_ROOT / "outputs" / "cache" / "cosmos_obs"
FOOTAGE_MANIFEST = REPO_ROOT / "data" / "raw" / "cosmos" / "ida_footage.json"
DOT_API = "https://webcams.nyctmc.org/api/cameras"
OBS_MAX_AGE_S = 30 * 60

_DOT_CACHE: dict[str, Any] = {"t": 0.0, "cams": []}


class CosmosSourceUnavailable(RuntimeError):
    """No real video/image frames could be acquired (never silently replaced by synthetic ones)."""


class CosmosModelError(RuntimeError):
    """Cosmos-Reason2-2B could not run (weights/GPU)."""


def _http_bytes(url: str, timeout: float = 12.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "nyc-flood-impact-cosmos/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def dot_cameras(max_age_s: float = 900.0) -> list[dict[str, Any]]:
    if _DOT_CACHE["cams"] and time.time() - _DOT_CACHE["t"] < max_age_s:
        return _DOT_CACHE["cams"]
    try:
        cams = json.loads(_http_bytes(DOT_API, timeout=15.0))
    except Exception as exc:  # noqa: BLE001
        if _DOT_CACHE["cams"]:
            return _DOT_CACHE["cams"]
        raise CosmosSourceUnavailable(f"NYC DOT camera directory unreachable: {type(exc).__name__}: {exc}") from exc
    _DOT_CACHE.update(t=time.time(), cams=[c for c in cams if str(c.get("isOnline")).lower() == "true"])
    return _DOT_CACHE["cams"]


def nearest_dot_camera(lat: float, lon: float, max_km: float = 1.0) -> dict[str, Any]:
    best, bd = None, 1e9
    for c in dot_cameras():
        d = 111.0 * math.hypot(c["latitude"] - lat, (c["longitude"] - lon) * math.cos(math.radians(lat)))
        if d < bd:
            best, bd = c, d
    if best is None or bd > max_km:
        raise CosmosSourceUnavailable(f"no online NYC DOT camera within {max_km} km of ({lat:.4f}, {lon:.4f})")
    return {**best, "distance_km": round(bd, 3)}


def fetch_dot_frames(cam: dict[str, Any], n: int = 4, gap_s: float = 2.0):
    """``n`` real JPEG snapshots from one DOT camera → ``VideoFramePacket`` list."""
    import cv2

    from vision.cosmos_transit_monitor import VideoFramePacket, _png_b64_from_rgb

    frames = []
    t_first = time.time()
    for i in range(n):
        if i:
            time.sleep(gap_s)
        raw = _http_bytes(cam["imageUrl"])
        bgr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if bgr is None:
            continue
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        ts = datetime.fromtimestamp(time.time(), timezone.utc)
        frames.append(
            VideoFramePacket(
                index=i,
                timestamp_s=round(time.time() - t_first, 2),
                timestamp_label=ts.strftime("%H:%M:%SZ"),
                rgb=rgb,
                path_hint=cam["imageUrl"],
                raw_png_b64=_png_b64_from_rgb(rgb),
            )
        )
    if not frames:
        raise CosmosSourceUnavailable(f"DOT camera {cam['name']!r} returned no decodable frames")
    return frames


def ida_clips() -> list[dict[str, Any]]:
    if not FOOTAGE_MANIFEST.exists():
        return []
    clips = json.loads(FOOTAGE_MANIFEST.read_text(encoding="utf-8")).get("clips") or []
    out = []
    for c in clips:
        p = Path(c["path"])
        p = p if p.is_absolute() else REPO_ROOT / p
        if p.exists() and p.stat().st_size > 10_000:
            out.append({**c, "abs_path": str(p)})
    return out


def acquire_frames(
    *, mode: str, camera_id: str, source_url: str | None, max_frames: int
) -> dict[str, Any]:
    """Return ``{frames, source_type, source_label, ...}`` or raise ``CosmosSourceUnavailable``."""
    from vision.cosmos_transit_monitor import (
        TRANSIT_CAMERAS,
        extract_video_frames,
        ingest_youtube_or_video,
    )

    t0 = time.perf_counter()
    cam = TRANSIT_CAMERAS.get(camera_id)
    url = (source_url or "").strip()
    if url.startswith("preset-"):
        url = ""  # legacy canned presets are not real footage; fall through to mode logic
    if url:
        ing = ingest_youtube_or_video(url, max_frames=max_frames, allow_synthetic=False)
        return {
            "frames": ing["frames"],
            "source_type": ing["source_type"],
            "source_label": ing["video_title"],
            "source_ref": url,
            "ingestion": ing["ingestion"],
            "acquire_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    if mode == "live":
        if cam is None:
            raise CosmosSourceUnavailable(f"unknown camera {camera_id!r}")
        if cam.get("mode") == "subway":
            raise CosmosSourceUnavailable("no public live subway CCTV feed; choose a street camera")
        dot = nearest_dot_camera(float(cam["lat"]), float(cam["lon"]))
        frames = fetch_dot_frames(dot, n=int(max(2, min(max_frames, 6))))
        return {
            "frames": frames,
            "source_type": "nyc_dot_live_camera",
            "source_label": f"NYC DOT · {dot['name']} ({dot['distance_km']} km from {cam['label']})",
            "source_ref": dot["imageUrl"],
            "dot_camera": {k: dot[k] for k in ("id", "name", "latitude", "longitude", "distance_km")},
            "acquire_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    clips = ida_clips()
    if not clips:
        raise CosmosSourceUnavailable(
            "no archived Hurricane Ida footage on disk (see data/raw/cosmos/ida_footage.json)"
        )
    clip = clips[0]
    frames = extract_video_frames(clip["abs_path"], max_frames=max(4, min(max_frames, 12)), burn_timestamp=True)
    if not frames:
        raise CosmosSourceUnavailable(f"could not decode frames from {clip['abs_path']}")
    return {
        "frames": frames,
        "source_type": "archived_ida_footage",
        "source_label": clip["title"],
        "source_ref": clip.get("source_url") or clip["abs_path"],
        "geotagged": bool(clip.get("geotagged")),
        "acquire_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


# ── observation store (real VLM detections only) ─────────────────────────────


def record_observations(mode: str, dets: list[dict[str, Any]]) -> None:
    """Merge per-camera observations (latest wins per ``camera_id``); each carries its own timestamp."""
    OBS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    keep = {o.get("camera_id"): o for o in recent_observations(mode)}
    for d in dets:
        keep[d.get("camera_id")] = {**d, "t": now}
    (OBS_DIR / f"{mode}.json").write_text(
        json.dumps({"t": now, "mode": mode, "observations": list(keep.values())}, default=str), encoding="utf-8"
    )


def recent_observations(mode: str, max_age_s: float = OBS_MAX_AGE_S) -> list[dict[str, Any]]:
    p = OBS_DIR / f"{mode}.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    now = time.time()
    file_t = float(d.get("t") or 0)
    return [o for o in d.get("observations") or [] if now - float(o.get("t") or file_t) <= max_age_s]
