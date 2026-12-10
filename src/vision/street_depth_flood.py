"""Street-level photo + Depth Anything V2 flood compositing for Street View.

Primary imagery: NYC DOT Live Traffic Cameras (nyctmc) — genuine outdoor NYC
street intersections nearest to the click. Depth Anything V2 (when available)
plus a ground-plane / sky / façade mask ensures floodwater paints only the
horizontal roadway/sidewalk — never sky or upper building walls.
"""

from __future__ import annotations

import base64
import io
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

UA = "nyc-flood-impact/1.0 (+Street Depth Flood Twin)"
WIKI_GEO = "https://commons.wikimedia.org/w/api.php"
NYCTMC_CAMERAS_URL = "https://webcams.nyctmc.org/api/cameras"
DEPTH_MODEL_ID = "depth-anything/Depth-Anything-V2-Small-hf"
REPO_ROOT = Path(__file__).resolve().parents[2]
CAMERA_CACHE = REPO_ROOT / "outputs" / "cache" / "nyctmc_cameras.json"

# Reject indoor / non-street Wikimedia hits if we ever fall back.
_BAD_TITLE_TOKENS = (
    "subway",
    "platform",
    "underground",
    "station interior",
    "indoor",
    "interior of",
    "escalator",
    "mezzanine",
    "snowstorm",
    "blizzard",
    "snow storm",
    "museum",
    "lobby",
    "basement",
    "tunnel",
    "ceiling",
)
_GOOD_TITLE_TOKENS = (
    "street",
    "avenue",
    "ave",
    "blvd",
    "boulevard",
    "road",
    "intersection",
    "broadway",
    "sidewalk",
    "crosswalk",
    "manhattan",
    "brooklyn",
    "queens",
    "bronx",
    "staten",
)


def _http_bytes(url: str, *, timeout: float = 8.0) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _http_json(url: str, *, timeout: float = 6.0) -> dict[str, Any] | list[Any] | None:
    raw = _http_bytes(url, timeout=timeout)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _load_nyctmc_cameras(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Load NYC DOT traffic cameras; cache locally for offline/nearest lookups."""
    CAMERA_CACHE.parent.mkdir(parents=True, exist_ok=True)
    if CAMERA_CACHE.exists() and not force_refresh:
        try:
            cached = json.loads(CAMERA_CACHE.read_text(encoding="utf-8"))
            cams = cached.get("cameras") if isinstance(cached, dict) else cached
            if isinstance(cams, list) and cams:
                return cams
        except Exception:
            pass

    data = _http_json(NYCTMC_CAMERAS_URL, timeout=12.0)
    cams: list[dict[str, Any]] = []
    if isinstance(data, list):
        cams = [c for c in data if isinstance(c, dict)]
    elif isinstance(data, dict):
        for key in ("cameras", "data", "items", "results"):
            if isinstance(data.get(key), list):
                cams = [c for c in data[key] if isinstance(c, dict)]
                break

    if cams:
        payload = {"source": NYCTMC_CAMERAS_URL, "n": len(cams), "cameras": cams}
        try:
            CAMERA_CACHE.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass
        return cams

    # Stale cache last resort
    if CAMERA_CACHE.exists():
        try:
            cached = json.loads(CAMERA_CACHE.read_text(encoding="utf-8"))
            cams = cached.get("cameras") if isinstance(cached, dict) else cached
            if isinstance(cams, list):
                return cams
        except Exception:
            pass
    return []


def _camera_online(cam: dict[str, Any]) -> bool:
    v = cam.get("isOnline", cam.get("online", True))
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in {"1", "true", "yes", "online", "active"}


def fetch_nearest_nyctmc_street_photo(lon: float, lat: float) -> dict[str, Any]:
    """Nearest active outdoor NYC DOT traffic camera still to (lat, lon)."""
    cams = _load_nyctmc_cameras()
    if not cams:
        return {"ok": False, "error": "nyctmc camera list unavailable"}

    ranked: list[tuple[float, dict[str, Any]]] = []
    for cam in cams:
        try:
            clat = float(cam.get("latitude") if cam.get("latitude") is not None else cam.get("lat"))
            clon = float(
                cam.get("longitude")
                if cam.get("longitude") is not None
                else (cam.get("lon") if cam.get("lon") is not None else cam.get("lng"))
            )
        except (TypeError, ValueError):
            continue
        if not _camera_online(cam):
            continue
        dist = _haversine_m(lat, lon, clat, clon)
        ranked.append((dist, cam))
    ranked.sort(key=lambda t: t[0])
    if not ranked:
        # Retry with offline cameras if none marked online
        for cam in cams:
            try:
                clat = float(cam.get("latitude") if cam.get("latitude") is not None else cam.get("lat"))
                clon = float(
                    cam.get("longitude")
                    if cam.get("longitude") is not None
                    else (cam.get("lon") if cam.get("lon") is not None else cam.get("lng"))
                )
            except (TypeError, ValueError):
                continue
            ranked.append((_haversine_m(lat, lon, clat, clon), cam))
        ranked.sort(key=lambda t: t[0])

    for dist, cam in ranked[:12]:
        image_url = str(
            cam.get("imageUrl")
            or cam.get("image_url")
            or (
                f"https://webcams.nyctmc.org/api/cameras/{cam.get('id')}/image"
                if cam.get("id")
                else ""
            )
        )
        if not image_url:
            continue
        raw = _http_bytes(image_url, timeout=10.0)
        if not raw or len(raw) < 800:
            continue
        # Basic JPEG/PNG sniff — reject HTML error pages
        if raw[:3] != b"\xff\xd8\xff" and raw[:8] != b"\x89PNG\r\n\x1a\n":
            # Some feeds are JPEG without strict SOI; try PIL later
            if b"<html" in raw[:200].lower():
                continue
        name = str(cam.get("name") or cam.get("id") or "NYC DOT camera")
        return {
            "ok": True,
            "source": "nyctmc_dot_traffic_camera",
            "title": name,
            "image_bytes": raw,
            "url": image_url,
            "camera_id": cam.get("id"),
            "distance_m": round(dist, 1),
            "camera_lat": float(cam.get("latitude") or cam.get("lat") or lat),
            "camera_lon": float(cam.get("longitude") or cam.get("lon") or cam.get("lng") or lon),
        }
    return {"ok": False, "error": "no nyctmc camera image could be fetched"}


def _title_is_outdoor_street(title: str) -> bool:
    t = title.lower()
    if any(tok in t for tok in _BAD_TITLE_TOKENS):
        return False
    return any(tok in t for tok in _GOOD_TITLE_TOKENS)


def fetch_wikimedia_street_photo(lon: float, lat: float) -> dict[str, Any]:
    """Secondary outdoor-street Wikimedia Commons geosearch (strict filters)."""
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "list": "geosearch",
            "gscoord": f"{lat}|{lon}",
            "gsradius": "800",
            "gslimit": "20",
            "gsnamespace": "6",
            "format": "json",
        }
    )
    data = _http_json(f"{WIKI_GEO}?{params}")
    titles: list[str] = []
    if isinstance(data, dict):
        for row in (data.get("query") or {}).get("geosearch") or []:
            title = row.get("title")
            if title and _title_is_outdoor_street(str(title)):
                titles.append(str(title))

    for title in titles:
        info = _http_json(
            f"{WIKI_GEO}?"
            + urllib.parse.urlencode(
                {
                    "action": "query",
                    "titles": title,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "iiurlwidth": "1280",
                    "format": "json",
                }
            )
        )
        if not isinstance(info, dict):
            continue
        pages = (info.get("query") or {}).get("pages") or {}
        for page in pages.values():
            ii = (page.get("imageinfo") or [{}])[0]
            mime = str(ii.get("mime") or "")
            if not mime.startswith("image/"):
                continue
            if "svg" in mime:
                continue
            image_url = ii.get("thumburl") or ii.get("url")
            if not image_url:
                continue
            raw = _http_bytes(str(image_url), timeout=10.0)
            if not raw or len(raw) < 800:
                continue
            return {
                "ok": True,
                "source": "wikimedia_commons_outdoor",
                "title": title,
                "image_bytes": raw,
                "url": image_url,
            }
    return {"ok": False, "error": "no outdoor street Wikimedia photo"}


def fetch_nearest_street_photo(lon: float, lat: float) -> dict[str, Any]:
    """Prefer NYC DOT outdoor cams; never return a cartoon/SVG procedural still."""
    primary = fetch_nearest_nyctmc_street_photo(lon, lat)
    if primary.get("ok"):
        return primary
    secondary = fetch_wikimedia_street_photo(lon, lat)
    if secondary.get("ok"):
        return secondary
    return {
        "ok": False,
        "error": primary.get("error")
        or secondary.get("error")
        or "no outdoor NYC street imagery available",
    }


def _depth_with_transformers(rgb: np.ndarray) -> np.ndarray | None:
    try:
        import torch
        from transformers import AutoImageProcessor, AutoModelForDepthEstimation
    except Exception:
        return None
    try:
        from PIL import Image

        device = "cuda:0" if torch.cuda.is_available() else "cpu"
        processor = AutoImageProcessor.from_pretrained(DEPTH_MODEL_ID)
        model = AutoModelForDepthEstimation.from_pretrained(DEPTH_MODEL_ID).to(device)
        model.eval()
        pil = Image.fromarray(rgb)
        inputs = processor(images=pil, return_tensors="pt")
        inputs = {k: v.to(device) for k, v in inputs.items()}
        with torch.no_grad():
            out = model(**inputs)
            pred = out.predicted_depth
        pred = torch.nn.functional.interpolate(
            pred.unsqueeze(1),
            size=rgb.shape[:2],
            mode="bicubic",
            align_corners=False,
        ).squeeze()
        depth = pred.detach().float().cpu().numpy()
        d = depth.astype(np.float32)
        d = (d - d.min()) / max(1e-6, float(d.max() - d.min()))
        return d
    except Exception:
        return None


def _depth_fallback(rgb: np.ndarray) -> np.ndarray:
    """Fast monocular prior when Depth Anything weights are unavailable."""
    gray = rgb.astype(np.float32).mean(axis=2)
    gy, gx = np.gradient(gray)
    edge = np.hypot(gx, gy)
    h, _w = gray.shape
    yy = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    # Lower image = nearer curb; edges push depth discontinuities
    depth = 0.15 + 0.85 * yy + 0.08 * (edge / (edge.max() + 1e-6))
    return np.clip(depth, 0.0, 1.0).astype(np.float32)


def _ground_plane_mask(
    depth01: np.ndarray,
    rgb: np.ndarray | None = None,
    *,
    horizon_y: float | None = None,
) -> np.ndarray:
    """Keep only horizontal roadway/sidewalk below the horizon.

    Combines relative depth with a perspective ground-plane prior:
    ``y_norm > horizon_y`` AND ``surface_normal_y > 0.65``.
    """
    h, w = depth01.shape
    if horizon_y is None:
        horizon_y = 0.52
    horizon_y = float(np.clip(horizon_y, 0.45, 0.62))

    yy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    y_norm = np.broadcast_to(yy, (h, w))

    # Smooth depth before normals so façade edges don't create false flat patches
    d = depth01.astype(np.float32)
    try:
        from PIL import Image, ImageFilter

        d_img = Image.fromarray(np.clip(d * 255.0, 0, 255).astype(np.uint8))
        d = np.asarray(d_img.filter(ImageFilter.GaussianBlur(radius=1.5)), dtype=np.float32) / 255.0
    except Exception:
        pass

    dz_dy, dz_dx = np.gradient(d)
    # Unnormalized normal ~ (-dz_dx, 1, -dz_dy); y dominates on flat ground.
    nx = -dz_dx * 4.0
    ny = np.ones_like(d, dtype=np.float32)
    nz = -dz_dy * 4.0
    norm = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-6
    surface_normal_y = ny / norm

    # Reject steep depth slopes (vertical walls / vehicles / bridge piers)
    grad_mag = np.hypot(dz_dx, dz_dy)
    flat = grad_mag < float(np.percentile(grad_mag[int(h * 0.55) :], 70) + 1e-4)

    ground = (y_norm > horizon_y) & (surface_normal_y > 0.65) & flat

    if rgb is not None:
        # Prefer darker asphalt / roadway; drop bright concrete pillars & sky reflections
        gray = rgb.astype(np.float32).mean(axis=2)
        gy, gx = np.gradient(gray)
        edge = np.hypot(gx, gy)
        edge_n = edge / (float(edge.max()) + 1e-6)
        asphalt = gray < float(np.percentile(gray[int(h * 0.55) :], 72))
        ground &= asphalt | (y_norm > 0.78)
        # Drop strong vertical-edge pixels in the mid band (pillars, façades)
        ground &= ~((edge_n > 0.22) & (y_norm < 0.85) & (y_norm > horizon_y))

    return ground


def _composite_flood(
    rgb: np.ndarray,
    depth01: np.ndarray,
    *,
    water_depth_m: float,
    curb_height_m: float = 0.15,
) -> np.ndarray:
    """Paint translucent floodwater only on the horizontal ground plane."""
    h, w = depth01.shape
    # Calibrate: bottom roadway band ≈ ground plane depth
    ground_band = depth01[int(h * 0.70) :, int(w * 0.15) : int(w * 0.85)]
    ground_depth = float(np.median(ground_band)) if ground_band.size else 0.55
    rise = max(0.0, float(water_depth_m) - float(curb_height_m) * 0.25)
    # Keep water on near/mid roadway depths close to the ground-band median
    slack = 0.10 + min(0.22, rise * 0.25)
    depth_ok = np.abs(depth01 - ground_depth) <= slack

    horizon_y = 0.52 + min(0.06, rise * 0.03)
    plane = _ground_plane_mask(depth01, rgb, horizon_y=horizon_y)
    mask = plane & depth_ok

    # Hard bans: sky / upper façades / very top of frame
    mask[: int(h * 0.55), :] = False
    # Never paint bright / saturated façade & sky pixels even in lower band
    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    b = rgb[:, :, 2].astype(np.float32)
    bright = (r + g + b) / 3.0 > 140
    blueish_wall = (b > r + 15) & (b > g + 10) & (b > 90)
    mask &= ~(bright | blueish_wall)
    # Perspective wedge — flood widens toward the bottom of the frame
    xs = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    wedge = np.abs(xs) < (0.15 + 0.85 * np.clip((ys - 0.55) / 0.45, 0, 1))
    mask &= wedge

    out = rgb.astype(np.float32).copy()
    water = np.array([18.0, 110.0, 170.0], dtype=np.float32)
    alpha = np.clip(0.28 + rise * 0.32, 0.24, 0.68)

    from PIL import Image, ImageFilter

    m_img = Image.fromarray((mask.astype(np.uint8) * 255))
    m_img = m_img.filter(ImageFilter.GaussianBlur(radius=1.2))
    soft = np.asarray(m_img, dtype=np.float32) / 255.0
    soft = soft[..., None]
    out = out * (1.0 - soft * alpha) + water * (soft * alpha)
    band = (np.abs(depth01 - ground_depth) < 0.03) & (soft[..., 0] > 0.25) & plane
    out[band] = out[band] * 0.45 + np.array([180.0, 220.0, 255.0]) * 0.55
    return np.clip(out, 0, 255).astype(np.uint8)


def render_street_depth_flood(
    *,
    lon: float,
    lat: float,
    water_depth_m: float = 0.35,
    curb_height_m: float = 0.15,
    location_name: str = "",
) -> dict[str, Any]:
    """End-to-end: NYC DOT street cam → depth → ground-masked flood → PNG data URI."""
    from PIL import Image

    photo = fetch_nearest_street_photo(lon, lat)
    if not photo.get("ok"):
        return {"ok": False, "error": photo.get("error") or "no outdoor street photo"}

    try:
        img = Image.open(io.BytesIO(photo["image_bytes"])).convert("RGB")
    except Exception as exc:
        return {"ok": False, "error": f"invalid street image bytes: {exc}"}

    img = img.resize((960, 540), Image.Resampling.LANCZOS)
    rgb = np.asarray(img)
    depth = _depth_with_transformers(rgb)
    engine = DEPTH_MODEL_ID if depth is not None else "monocular_fallback"
    if depth is None:
        depth = _depth_fallback(rgb)
    composited = _composite_flood(
        rgb, depth, water_depth_m=water_depth_m, curb_height_m=curb_height_m
    )
    out = Image.fromarray(composited)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return {
        "ok": True,
        "source": photo.get("source"),
        "photo_title": photo.get("title") or location_name,
        "photo_url": photo.get("url"),
        "depth_engine": engine,
        "water_depth_m": round(float(water_depth_m), 3),
        "image_png_b64": f"data:image/png;base64,{b64}",
        "width": out.width,
        "height": out.height,
        "lon": lon,
        "lat": lat,
        "camera_distance_m": photo.get("distance_m"),
        "camera_id": photo.get("camera_id"),
    }
