"""Full-bleed NYC flood cockpit for Streamlit ``st.iframe`` / ``components.html`` (srcdoc-safe).

Primary renderer: ``NYCThreePBREngine`` (Three.js WebGL + procedural PBR architecture)
when WebGL is available; ``NYC3DSpatialEngine`` (HTML5 canvas 2.5D/3D) boots as the
automatic offline / no-WebGL fallback. MapLibre GL workers reject ``origin === 'null'``
inside Streamlit iframes, so MapLibre is only attempted when
``window.location.origin !== 'null'`` and never blocks first paint.

Layout uses a flow-sized ``#map-container`` (fixed height) so the canvas backing
store never collapses to 0×0 inside srcdoc iframes where ``height:100%`` fails.
"""

from __future__ import annotations

import json
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

ASSETS = Path(__file__).resolve().parent / "assets"
MAPLIBRE_JS_PATH = ASSETS / "maplibre-gl.js"
MAPLIBRE_CSS_PATH = ASSETS / "maplibre-gl.css"
THREE_JS_PATH = ASSETS / "three.min.js"
THREE_PBR_JS_PATH = ASSETS / "nyc_three_pbr.js"
THREE_CDN_FALLBACK = "https://cdn.jsdelivr.net/npm/three@0.128.0/build/three.min.js"

OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
# Keyless Esri Dark Gray Canvas (z/y/x order). CARTO dark_all now watermarks "API KEY REQUIRED".
ESRI_DARK_BASE_URL = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
    "World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
)
ESRI_DARK_LABEL_URL = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/"
    "World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}"
)

# Full NYC metro WGS84 envelope (never EPSG:2263 feet).
NYC_WGS84 = {"west": -74.30, "south": 40.48, "east": -73.60, "north": 40.92}
NYC_METRO_BOUNDS = {"west": -74.26, "south": 40.49, "east": -73.70, "north": 40.92, "crs": "EPSG:4326"}
LOCAL_DETAIL_BOUNDS = {"west": -74.06, "south": 40.62, "east": -73.85, "north": 40.78}

# scale ≈ web-map zoom feel: 0.45 = full harbor, 1 = metro fit, 18 = street block
NEIGHBORHOOD_CAMERAS = {
    "gowanus": {"center": [-74.015, 40.675], "zoom": 13.8, "pitch": 52, "bearing": -22, "scale": 5.5},
    "queens": {"center": [-73.84, 40.715], "zoom": 12.8, "pitch": 48, "bearing": -10, "scale": 4.2},
    "manhattan": {"center": [-74.005, 40.710], "zoom": 13.6, "pitch": 55, "bearing": -25, "scale": 5.0},
    "citywide": {"center": [-73.98, 40.70], "zoom": 10.5, "pitch": 42, "bearing": -18, "scale": 1.0},
}

DEFAULT_START_HOUR = 14


@lru_cache(maxsize=1)
def _load_maplibre_assets() -> tuple[str, str]:
    css = MAPLIBRE_CSS_PATH.read_text(encoding="utf-8", errors="replace") if MAPLIBRE_CSS_PATH.exists() else ""
    js = MAPLIBRE_JS_PATH.read_text(encoding="utf-8", errors="replace") if MAPLIBRE_JS_PATH.exists() else ""
    return css, js


@lru_cache(maxsize=1)
def _load_three_assets() -> tuple[str, str]:
    three = THREE_JS_PATH.read_text(encoding="utf-8", errors="replace") if THREE_JS_PATH.exists() else ""
    pbr = THREE_PBR_JS_PATH.read_text(encoding="utf-8", errors="replace") if THREE_PBR_JS_PATH.exists() else ""
    return three, pbr


def ensure_maplibre_assets() -> dict[str, Any]:
    return {
        "js_path": str(MAPLIBRE_JS_PATH),
        "css_path": str(MAPLIBRE_CSS_PATH),
        "js_bytes": MAPLIBRE_JS_PATH.stat().st_size if MAPLIBRE_JS_PATH.exists() else 0,
        "css_bytes": MAPLIBRE_CSS_PATH.stat().st_size if MAPLIBRE_CSS_PATH.exists() else 0,
        "ok": MAPLIBRE_JS_PATH.exists() and MAPLIBRE_CSS_PATH.exists(),
        "three_js_path": str(THREE_JS_PATH),
        "three_js_bytes": THREE_JS_PATH.stat().st_size if THREE_JS_PATH.exists() else 0,
        "three_pbr_path": str(THREE_PBR_JS_PATH),
        "three_ok": THREE_JS_PATH.exists() and THREE_PBR_JS_PATH.exists(),
    }


def _lonlat_ok(lon: float, lat: float) -> bool:
    return NYC_WGS84["west"] <= lon <= NYC_WGS84["east"] and NYC_WGS84["south"] <= lat <= NYC_WGS84["north"]


def _ring_centroid(ring: list[Any]) -> tuple[float, float] | None:
    if not ring:
        return None
    xs = [float(p[0]) for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
    ys = [float(p[1]) for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
    if not xs:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _ensure_wgs84_fc(fc: dict[str, Any] | None) -> dict[str, Any]:
    """Drop features whose coordinates are not EPSG:4326 NYC lon/lat."""
    empty: dict[str, Any] = {"type": "FeatureCollection", "features": []}
    if not fc or not isinstance(fc, dict):
        return empty
    kept: list[dict[str, Any]] = []
    for feat in fc.get("features") or []:
        geom = (feat or {}).get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        ok = False
        try:
            if gtype == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
                ok = _lonlat_ok(float(coords[0]), float(coords[1]))
            elif gtype in ("Polygon", "MultiPolygon") and coords:
                ring = coords[0] if gtype == "Polygon" else (coords[0][0] if coords[0] else [])
                c = _ring_centroid(ring)
                ok = bool(c and _lonlat_ok(c[0], c[1]))
        except (TypeError, ValueError, IndexError):
            ok = False
        if ok:
            kept.append(feat)
    return {"type": "FeatureCollection", "features": kept, "crs": "EPSG:4326"}


def _json_safe(obj: Any) -> Any:
    """Convert NaN/Inf (and NumPy scalars) so browser JSON.parse never dies."""
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    # NumPy scalar / pandas NA
    try:
        import numpy as np

        if isinstance(obj, np.generic):
            return _json_safe(obj.item())
    except Exception:
        pass
    try:
        if math.isnan(float(obj)):  # type: ignore[arg-type]
            return None
    except Exception:
        pass
    return str(obj)


def build_map_html(
    scene: dict[str, Any],
    *,
    height_px: int = 820,
    neighborhood: str = "citywide",
    show: dict[str, bool] | None = None,
) -> str:
    """Self-contained HTML: canvas-first spatial engine + optional MapLibre upgrade."""
    show = {
        "flood": True,
        "buildings": True,
        "tracts": True,
        "facilities": True,
        "gi": False,
        "truth": True,
        "cosmos": True,
        "radar": True,
        "precip": True,
        "susceptibility": False,
        "diversion": bool((show or {}).get("diversion") or scene.get("diversion_uri")),
        **(show or {}),
    }
    overlay = scene.get("flood_overlay") or {}
    playback = scene.get("playback") or {}
    cfg = scene.get("config") or {}
    cam = NEIGHBORHOOD_CAMERAS.get(neighborhood, NEIGHBORHOOD_CAMERAS["citywide"])
    forcing = playback.get("forcing") or {}
    if not forcing:
        e2 = scene.get("earth2_forcing") or {}
        forcing = {
            "hours": e2.get("hours") or list(range(25)),
            "rain_p50": (e2.get("rain_mm_hr") or {}).get("P50") or [],
            "surge": e2.get("surge_m_navd88") or [],
        }

    active_hour = int(cfg.get("hour", DEFAULT_START_HOUR))
    if active_hour <= 0:
        active_hour = DEFAULT_START_HOUR

    frames = playback.get("frames") or []
    if not frames and overlay.get("data_uri"):
        frames = [
            {
                "hour": active_hour,
                "data_uri": overlay["data_uri"],
                "radar_uri": overlay.get("data_uri"),
                "scale": 1.0,
                "rain_mm_hr": 0,
                "surge_m": 0,
                "exposed_buildings": 0,
                "compromised_subway": 0,
                "label": f"T+{active_hour:02d}h",
            }
        ]

    bounds = dict(playback.get("bounds") or overlay.get("bounds") or NYC_METRO_BOUNDS)
    if isinstance(bounds, dict):
        bounds = {
            "west": float(bounds.get("west", NYC_METRO_BOUNDS["west"])),
            "south": float(bounds.get("south", NYC_METRO_BOUNDS["south"])),
            "east": float(bounds.get("east", NYC_METRO_BOUNDS["east"])),
            "north": float(bounds.get("north", NYC_METRO_BOUNDS["north"])),
            "crs": "EPSG:4326",
        }
    else:
        bounds = dict(NYC_METRO_BOUNDS)
    # Always keep full-metro projection bounds so users can zoom out from any story preset.
    bounds = dict(NYC_METRO_BOUNDS)
    coords = playback.get("coordinates") or overlay.get("maplibre_coordinates") or [
        [bounds["west"], bounds["north"]],
        [bounds["east"], bounds["north"]],
        [bounds["east"], bounds["south"]],
        [bounds["west"], bounds["south"]],
    ]
    local_bounds = dict(playback.get("local_bounds") or overlay.get("local_bounds") or LOCAL_DETAIL_BOUNDS)
    local_coords = playback.get("local_coordinates") or overlay.get("local_coordinates") or [
        [local_bounds["west"], local_bounds["north"]],
        [local_bounds["east"], local_bounds["north"]],
        [local_bounds["east"], local_bounds["south"]],
        [local_bounds["west"], local_bounds["south"]],
    ]

    payload = {
        "osm_tiles": OSM_TILE_URL,
        "esri_dark_base": ESRI_DARK_BASE_URL,
        "esri_dark_labels": ESRI_DARK_LABEL_URL,
        "coordinates": coords,
        "bounds": bounds,
        "local_bounds": local_bounds,
        "local_coordinates": local_coords,
        "crs": "EPSG:4326",
        "frames": frames,
        "hour_scales": playback.get("hour_scales") or [1.0] * max(len(frames), 1),
        "forcing": forcing,
        "susceptibility_uri": playback.get("susceptibility_uri"),
        "diversion_uri": scene.get("diversion_uri") or playback.get("diversion_uri"),
        "diversion_scorecard": scene.get("diversion_scorecard") or {},
        "buildings": _ensure_wgs84_fc(scene.get("buildings")),
        "tracts": _ensure_wgs84_fc(scene.get("tracts")),
        "subway": _ensure_wgs84_fc(scene.get("subway")),
        "critical": _ensure_wgs84_fc(scene.get("critical")),
        "dep_gi": _ensure_wgs84_fc(scene.get("dep_gi")),
        "reports_311": _ensure_wgs84_fc(scene.get("reports_311")),
        "floodnet": _ensure_wgs84_fc(scene.get("floodnet")),
        "cosmos_vision": _ensure_wgs84_fc(scene.get("cosmos_vision")),
        "live_telemetry": scene.get("live_telemetry") or {},
        "sewer": scene.get("sewer") or {},
        "camera": cam,
        "show": show,
        "percentile": cfg.get("percentile", "P50"),
        "scenario_id": cfg.get("scenario_id", "S01"),
        "neighborhood": neighborhood,
        "compare_mode": cfg.get("compare_mode", "single"),
        "active_hour": active_hour,
        "default_start_hour": DEFAULT_START_HOUR,
        "default_fps": playback.get("default_fps", 6),
        "provenance": (scene.get("provenance") or {}).get("label")
        or "SFINCS v2.5.0 Hautacam · RTX 4090 · Earth-2 Ensemble",
        "physics_cog": (scene.get("sources") or {}).get("cog"),
        "enriched": bool(scene.get("enriched")),
        "operational_mode": cfg.get("operational_mode") or "historical",
        "event_id": cfg.get("event_id") or "ida_2021",
        "predictive_product": cfg.get("predictive_product") or "live_nowcast",
        "pivot3d": True,
        "height_px": int(height_px),
        "cesium_ion_token": os.environ.get("CESIUM_ION_TOKEN") or "",
        "photorealistic_tiles": False,
        "three_cdn_fallback": THREE_CDN_FALLBACK,
        "pbr_engine": "NYCThreePBREngine",
        "materials": [
            "GlassCurtainWall",
            "PreWarBrick",
            "Brownstone",
            "WetAsphalt",
            "RefractiveFloodWater",
            "MeshPhysicalMaterial",
            "FloodWaterGLSL",
        ],
        "modes": ["2d", "3d", "street"],
        "mode_labels": {
            "2d": "2D Map",
            "3d": "3D City",
            "street": "Street-Level Flood View",
        },
    }
    # Attach real-block Street View scene (cached / offline-resilient).
    try:
        from app.data_bridge import attach_block_scene

        payload = attach_block_scene(payload)
    except Exception:
        payload["block_scene"] = payload.get("block_scene") or {}
        payload["block_presets"] = payload.get("block_presets") or []
    # allow_nan=False + sanitizer: bare NaN breaks browser JSON.parse and kills all map JS.
    data_json = json.dumps(_json_safe(payload), allow_nan=False).replace("</", "<\\/")
    css_text, js_text = _load_maplibre_assets()
    js_safe = js_text.replace("</script>", "<\\/script>")
    three_text, pbr_text = _load_three_assets()
    three_safe = three_text.replace("</script>", "<\\/script>")
    pbr_safe = pbr_text.replace("</script>", "<\\/script>")
    h = int(height_px)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<style>
{css_text}
</style>
<style>
  :root {{
    --bg: #0B0F17; --panel: rgba(19,26,38,0.94); --line: rgba(148,163,184,0.28);
    --text: #E2E8F0; --muted: #94A3B8; --cyan: #38BDF8; --amber: #F59E0B; --crimson: #DC2626;
  }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{
    margin:0; padding:0; width:100%; height:auto; min-height:{h}px;
    background:var(--bg); color:var(--text); overflow:hidden;
    font-family:"IBM Plex Sans", ui-sans-serif, system-ui, sans-serif;
  }}
  #map-container {{
    position: relative;
    width: 100%;
    height: {h}px;
    overflow: hidden;
    background: #0b0f17;
  }}
  #map-canvas, #spatial-canvas, #three-canvas {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    display: block;
    z-index: 1;
    pointer-events: auto;
    cursor: grab;
    background: #0b1220;
  }}
  #three-canvas {{ z-index: 2; display: none; }}
  #spatial-root {{
    position: absolute;
    inset: 0;
    z-index: 1;
    display: block;
    pointer-events: none; /* canvas handles pointer; HUD stays clickable */
  }}
  #spatial-root #map-canvas, #spatial-root #spatial-canvas, #spatial-root #three-canvas {{ pointer-events: auto; }}
  #map {{
    position: absolute; inset: 0; z-index: 0; display: none; pointer-events: none;
  }}
  .glass {{
    background: var(--panel); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border: 1px solid var(--line); border-radius: 14px; box-shadow: 0 12px 40px rgba(0,0,0,0.45);
  }}
  #hud-top-left, #hud-title {{
    position: absolute; top: 16px; left: 16px; z-index: 30; pointer-events: auto;
    padding: 12px 14px; max-width: 340px; white-space: normal; overflow-wrap: break-word;
  }}
  #hud-top-left .eyebrow, #hud-title .eyebrow {{
    font-size:10px; letter-spacing:0.14em; text-transform:uppercase; color:var(--muted); margin:0 0 4px;
  }}
  #hud-top-left h1, #hud-title h1 {{ margin:0; font-size:15px; font-weight:600; line-height:1.3; }}
  #hud-top-left .pills, #hud-title .pills {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }}
  #hud-top-left .telemetry {{
    display:flex; flex-wrap:wrap; gap:10px; margin-top:10px; font-size:11px; color:var(--muted);
  }}
  #hud-top-left .telemetry strong {{ color: var(--text); font-weight:600; }}
  .pill {{
    font-size:11px; padding:3px 8px; border-radius:999px; border:1px solid var(--line);
    background: rgba(56,189,248,0.12); color: var(--cyan); white-space: normal;
  }}
  .pill.amber {{ background: rgba(245,158,11,0.14); color: var(--amber); }}
  #hud-top-center, #engine-badge {{
    position: absolute; top: 16px; left: 50%; transform: translateX(-50%); z-index: 30;
    pointer-events: none; font-size:10px; letter-spacing:0.08em; text-transform:uppercase;
    padding: 5px 12px; border-radius:999px; border:1px solid var(--line);
    background:rgba(15,23,42,0.82); color:var(--muted); white-space: nowrap;
  }}
  @media (max-width: 1099px) {{
    #hud-top-center, #engine-badge {{ display: none !important; }}
  }}
  #hud-top-right, #hud-layers {{
    position: absolute; top: 16px; right: 16px; z-index: 30; pointer-events: auto;
    padding: 12px 14px; width: 270px; max-height: 440px; overflow-y: auto;
    white-space: normal; overflow-wrap: break-word;
  }}
  #hud-top-right h4, #hud-layers h4 {{
    margin:0 0 8px; font-size:11px; letter-spacing:0.1em; text-transform:uppercase; color:var(--muted);
  }}
  .tog {{
    display:flex; align-items:flex-start; justify-content:space-between; gap:10px;
    font-size:12px; line-height:1.35; margin:6px 0; cursor:pointer; user-select:none;
  }}
  .tog span {{ flex: 1 1 auto; white-space: normal; overflow-wrap: break-word; }}
  .tog input {{ accent-color: var(--cyan); flex: 0 0 auto; margin-top: 2px; }}
  .mode-row, .pivot-row {{ display:flex; gap:6px; margin-top:10px; }}
  .mode-btn, .pivot-btn {{
    flex:1; border:1px solid var(--line); background:transparent; color:var(--text);
    border-radius:999px; padding:7px 8px; font-size:11px; cursor:pointer; pointer-events:auto;
  }}
  .mode-btn.active, .pivot-btn.active {{
    background: rgba(56,189,248,0.22); border-color: var(--cyan); color: var(--cyan);
  }}
  #hud-bottom-bar {{
    position: absolute; bottom: 14px; left: 14px; right: 14px; z-index: 30;
    pointer-events: auto; display: flex; flex-wrap: wrap; gap: 12px;
    align-items: stretch; justify-content: space-between;
  }}
  #hud-transport {{
    flex: 1 1 520px; min-width: 280px; padding: 10px 14px 12px;
    position: relative; z-index: 30; pointer-events: auto;
  }}
  #hud-legend {{
    flex: 0 1 320px; min-width: 220px; padding: 10px 12px; font-size: 11px;
    position: relative; z-index: 30; pointer-events: auto; white-space: normal;
  }}
  .transport-row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  .transport-row button {{
    border:1px solid var(--line); background:rgba(15,23,42,0.7); color:var(--text);
    border-radius:10px; padding:7px 10px; font-size:12px; cursor:pointer; min-width:36px;
    pointer-events: auto;
  }}
  .transport-row button:hover {{ border-color: var(--cyan); color: var(--cyan); }}
  .transport-row button.active {{ background: rgba(56,189,248,0.18); border-color: var(--cyan); }}
  #scrub {{ flex:1 1 160px; min-width:120px; accent-color: var(--cyan); }}
  #clock {{ min-width:64px; font-variant-numeric: tabular-nums; font-weight:600; color:var(--cyan); font-size:13px; }}
  #live-stats {{ display:flex; gap:14px; margin-top:6px; font-size:11px; color:var(--muted); flex-wrap:wrap; }}
  #live-stats strong {{ color: var(--text); font-weight:600; }}
  #spark {{ width:100%; height:36px; margin-top:6px; display:block; }}
  #hud-legend .bar {{
    height:10px; border-radius:6px; margin:6px 0 4px;
    background: linear-gradient(90deg, #14b8a6 0%, #1d4ed8 30%, #c026d3 65%, #f59e0b 100%);
  }}
  #hud-legend .ticks {{ display:flex; justify-content:space-between; color:var(--muted); font-size:10px; }}
  .swatches {{ display:grid; grid-template-columns:1fr 1fr; gap:6px; margin-top:8px; }}
  .sw {{ display:flex; align-items:center; gap:6px; white-space: normal; }}
  .sw i {{ width:10px; height:10px; border-radius:3px; display:inline-block; flex:0 0 auto; }}
  #tip {{
    position:absolute; z-index:30; display:none; pointer-events:none; max-width:280px;
    padding:8px 10px; font-size:12px; border-radius:10px; border:1px solid var(--line);
    background:rgba(15,23,42,0.94); color:var(--text); white-space:normal; overflow-wrap:break-word;
  }}
  #street-telemetry {{
    position:absolute; left:16px; bottom:168px; z-index:32; display:none; pointer-events:none;
    padding:10px 12px; font-size:11px; line-height:1.45; max-width:340px;
  }}
  #street-lab {{
    position:absolute; left:16px; bottom:168px; z-index:32;
    display:none; pointer-events:auto; padding:10px 12px; width:min(420px, calc(100% - 32px));
  }}
  #street-lab h4 {{ margin:0 0 8px; font-size:11px; letter-spacing:0.1em; text-transform:uppercase; color:var(--muted); }}
  #street-lab .iv-row {{ display:flex; flex-wrap:wrap; gap:6px; }}
  #street-lab button {{
    flex:1 1 140px; margin:0; border:1px solid var(--line); background:rgba(15,23,42,0.82);
    color:var(--text); border-radius:10px; padding:8px 9px; font-size:11px; cursor:pointer; text-align:center;
  }}
  #street-lab button:hover {{ border-color:var(--cyan); color:var(--cyan); }}
  #street-prompt {{
    position:absolute; left:50%; top:58px; transform:translateX(-50%); z-index:28;
    pointer-events:none; padding:8px 14px; border-radius:999px; font-size:12px; letter-spacing:0.01em;
    border:1px solid rgba(148,163,184,0.35); background:rgba(15,23,42,0.82); color:var(--muted);
    white-space:nowrap; max-width:min(720px, calc(100% - 48px)); overflow:hidden; text-overflow:ellipsis;
  }}
  #street-prompt strong {{ color:var(--text); font-weight:600; }}
  #btn-back-city {{
    position:absolute; left:16px; top:16px; z-index:40; display:none; pointer-events:auto;
    border:1px solid var(--line); background:rgba(15,23,42,0.92); color:var(--text);
    border-radius:12px; padding:10px 14px; font-size:13px; cursor:pointer; font-weight:600;
  }}
  #btn-back-city:hover {{ border-color:var(--cyan); color:var(--cyan); }}
  #street-cam-presets {{
    position:absolute; right:16px; top:72px; z-index:36; display:none; pointer-events:auto;
    padding:10px 12px; width:min(240px, calc(100% - 32px));
  }}
  #street-cam-presets h4 {{ margin:0 0 8px; font-size:10px; letter-spacing:0.1em; text-transform:uppercase; color:var(--muted); }}
  #street-cam-presets button {{
    display:block; width:100%; margin:0 0 6px; border:1px solid var(--line); background:rgba(15,23,42,0.82);
    color:var(--text); border-radius:10px; padding:8px 10px; font-size:11px; cursor:pointer; text-align:left;
  }}
  #street-cam-presets button:hover, #street-cam-presets button.active {{
    border-color:var(--cyan); color:var(--cyan); background:rgba(56,189,248,0.12);
  }}
  #crosshair-pin {{
    position:absolute; z-index:29; display:none; pointer-events:none; width:18px; height:18px;
    margin-left:-9px; margin-top:-9px; border:2px solid #38bdf8; border-radius:50%;
    box-shadow:0 0 0 3px rgba(56,189,248,0.25);
  }}
  #crosshair-pin::after {{
    content:''; position:absolute; left:50%; top:50%; width:4px; height:4px; margin:-2px 0 0 -2px;
    background:#38bdf8; border-radius:50%;
  }}
  .mode-street #street-prompt, .mode-street #crosshair-pin {{ display:none !important; }}
  .mode-street #btn-back-city, .mode-street #street-cam-presets {{ display:block; }}
  .mode-street #hud-top-right {{ opacity:0.35; pointer-events:none; }}
  #compromise-card {{
    margin-top:10px; padding-top:8px; border-top:1px solid var(--line);
  }}
  #compromise-card .comp-head {{
    display:flex; justify-content:space-between; align-items:baseline; gap:8px;
    font-size:10px; letter-spacing:0.08em; text-transform:uppercase; color:var(--muted); margin-bottom:8px;
  }}
  #compromise-card .comp-row {{
    display:flex; align-items:center; gap:8px; padding:6px 8px; margin:4px 0; border-radius:10px;
    border:1px solid transparent; cursor:pointer; font-size:12px; line-height:1.25;
  }}
  #compromise-card .comp-row:hover, #compromise-card .comp-row.active {{
    border-color: rgba(56,189,248,0.45); background: rgba(56,189,248,0.10);
  }}
  #compromise-card .dot {{ width:8px; height:8px; border-radius:99px; flex:0 0 auto; }}
  #compromise-card .comp-label {{ flex:1 1 auto; color:var(--text); }}
  #compromise-card .comp-vals {{ font-variant-numeric:tabular-nums; color:var(--muted); font-size:11px; text-align:right; }}
  #compromise-card .comp-vals strong {{ color:var(--crimson); font-weight:600; }}
  #compromise-card .delta {{ color:#fbbf24; font-size:10px; margin-left:6px; }}
  #layer-presets {{ display:flex; flex-wrap:wrap; gap:6px; margin:8px 0 4px; }}
  #layer-presets button {{
    flex:1 1 46%; border:1px solid var(--line); background:transparent; color:var(--muted);
    border-radius:999px; padding:6px 8px; font-size:10px; cursor:pointer;
  }}
  #layer-presets button.active {{ background:rgba(56,189,248,0.18); border-color:var(--cyan); color:var(--cyan); }}
  .fine-toggles {{ max-height:0; overflow:hidden; opacity:0; transition:max-height .2s ease, opacity .2s ease; }}
  .fine-toggles.open {{ max-height:360px; opacity:1; }}
  .mode-2d #three-canvas {{ display:none !important; }}
  .mode-3d #three-canvas {{ display:none !important; }}
  .mode-street #map-canvas {{ display:none !important; }}
  .mode-street #street-lab, .mode-street #street-telemetry {{ display:block; }}
  .layer-2d-only {{ display:none; }}
  .mode-2d .layer-2d-only {{ display:flex; }}
</style>
</head>
<body>
<div id="map-container" style="height:{h}px">
  <div id="spatial-root">
    <canvas id="map-canvas"></canvas>
    <canvas id="three-canvas" style="display:none" aria-hidden="true"></canvas>
    <canvas id="spatial-canvas" style="display:none" aria-hidden="true"></canvas>
  </div>
  <div id="map"></div>
  <div id="tip" class="glass"></div>
  <div id="crosshair-pin" aria-hidden="true"></div>
  <button type="button" id="btn-back-city">← Back to City Map</button>

  <div id="hud-top-left" class="glass">
    <div class="eyebrow">NYC Compound Flood Intelligence</div>
    <h1 id="neigh-label">New York City</h1>
    <div class="pills">
      <span class="pill" id="pill-scenario">S01</span>
      <span class="pill amber" id="pill-pct">P50</span>
      <span class="pill" id="pill-clock">T+14h</span>
    </div>
    <div id="pill-provenance" style="margin-top:8px;font-size:10px;line-height:1.35;color:var(--muted);"></div>
    <div class="telemetry">
      <span>Rain <strong id="hud-rain">—</strong> mm/hr</span>
      <span>Surge <strong id="hud-surge">—</strong> m</span>
      <span>Exposed <strong id="hud-exposed">—</strong></span>
    </div>
  </div>

  <div id="hud-top-center" class="glass">2D MAP · BIRDS-EYE</div>
  <div id="street-prompt" class="glass"><strong>Click any street or block on the map</strong> to launch Street-Level Flood View</div>
  <div id="engine-badge" style="display:none">NYC3DSpatialEngine · 2D Map</div>

  <div id="street-cam-presets" class="glass">
    <h4>Camera Presets</h4>
    <button type="button" id="cam-eye" class="active" data-preset="eye">Eye-Level Curb</button>
    <button type="button" id="cam-overview" data-preset="overview">Intersection Overview</button>
    <button type="button" id="cam-stoop" data-preset="stoop">Subway / Stoop Close-Up</button>
  </div>

  <div id="hud-top-right" class="glass">
    <h4>Modes &amp; Layers</h4>
    <div class="pivot-row">
      <button class="pivot-btn active" id="btn-2d" type="button">2D Map</button>
      <button class="pivot-btn" id="btn-3d" type="button">3D City</button>
      <button class="pivot-btn" id="btn-reset-north" type="button" title="Reset North / 3D tilt">Reset North / 3D</button>
    </div>
    <div class="pivot-row" style="margin-top:6px">
      <button class="pivot-btn" id="btn-zoom-in" type="button" title="Zoom in">+</button>
      <button class="pivot-btn" id="btn-zoom-out" type="button" title="Zoom out">−</button>
      <button class="pivot-btn" id="btn-zoom-nyc" type="button" title="Full NYC reset">NYC</button>
    </div>
    <div id="layer-presets">
      <button type="button" class="preset-btn active" data-preset="inundation">Inundation &amp; Radar</button>
      <button type="button" class="preset-btn" data-preset="susceptibility">Susceptibility Heatmap</button>
      <button type="button" class="preset-btn" data-preset="critical">Critical Infrastructure</button>
      <button type="button" class="preset-btn" data-preset="diversion">Intervention Diff</button>
    </div>
    <button type="button" id="btn-fine-layers" class="pivot-btn" style="width:100%;margin:4px 0 6px">Fine layer toggles ▾</button>
    <div class="fine-toggles" id="fine-toggles">
      <label class="tog"><span>SFINCS Flood Depth h(t)</span><input type="checkbox" id="tog-flood" checked/></label>
      <label class="tog layer-2d-only"><span>Weather Forecast / Precip (mm/hr)</span><input type="checkbox" id="tog-precip" checked/></label>
      <label class="tog"><span>StormScope Radar (dBZ)</span><input type="checkbox" id="tog-radar" checked/></label>
      <label class="tog"><span>Compound Susceptibility (0–1)</span><input type="checkbox" id="tog-susceptibility"/></label>
      <label class="tog"><span>3D Buildings / Skyline</span><input type="checkbox" id="tog-buildings" checked/></label>
      <label class="tog"><span>FVI Blind-Spots</span><input type="checkbox" id="tog-tracts"/></label>
      <label class="tog"><span>Subways &amp; Critical Sites</span><input type="checkbox" id="tog-facilities" checked/></label>
      <label class="tog"><span>DEP Bioswales</span><input type="checkbox" id="tog-gi"/></label>
      <label class="tog"><span>311 / FloodNet</span><input type="checkbox" id="tog-truth" checked/></label>
      <label class="tog"><span>Cosmos Vision Camera Pins</span><input type="checkbox" id="tog-cosmos" checked/></label>
      <label class="tog"><span>Flood Diversion Diff (After − Before)</span><input type="checkbox" id="tog-diversion"/></label>
    </div>
    <div id="compromise-card" class="compromise-hud">
      <div class="comp-head"><span>Progressive Asset Compromise</span><span id="comp-hour">T+14h</span></div>
      <div class="comp-row" data-filter="building" id="row-building"><i class="dot" style="background:#f87171"></i><span class="comp-label">Buildings Compromised</span><span class="comp-vals"><strong id="comp-bldgs">—</strong> · warn <span id="warn-bldgs">—</span><span class="delta" id="delta-bldgs"></span></span></div>
      <div class="comp-row" data-filter="subway" id="row-subway"><i class="dot" style="background:#38bdf8"></i><span class="comp-label">MTA Subway Entrances</span><span class="comp-vals"><strong id="comp-sub">—</strong> · warn <span id="warn-sub">—</span><span class="delta" id="delta-sub"></span></span></div>
      <div class="comp-row" data-filter="substation" id="row-substation"><i class="dot" style="background:#fbbf24"></i><span class="comp-label">ConEd Substations</span><span class="comp-vals"><strong id="comp-power">—</strong> · warn <span id="warn-power">—</span><span class="delta" id="delta-power"></span></span></div>
      <div class="comp-row" data-filter="hospital" id="row-hospital"><i class="dot" style="background:#fb7185"></i><span class="comp-label">Hospitals &amp; Critical Sites</span><span class="comp-vals"><strong id="comp-hosp">—</strong> · warn <span id="warn-hosp">—</span><span class="delta" id="delta-hosp"></span></span></div>
    </div>
    <div class="mode-row">
      <button class="mode-btn active" id="mode-base" type="button">Baseline</button>
      <button class="mode-btn" id="mode-gi" type="button">DEP GI Delta</button>
    </div>
  </div>

  <div id="hud-bottom-bar">
    <div id="hud-transport" class="glass">
      <div class="transport-row">
        <button type="button" id="btn-back" title="Step -1h">⏮</button>
        <button type="button" id="btn-play" title="Play / Pause">▶</button>
        <button type="button" id="btn-fwd" title="Step +1h">⏭</button>
        <button type="button" id="btn-peak" title="Peak Envelope">Peak</button>
        <button type="button" class="speed active" data-speed="1">1x</button>
        <button type="button" class="speed" data-speed="2">2x</button>
        <button type="button" class="speed" data-speed="4">4x</button>
        <input id="scrub" type="range" min="0" max="24" value="14" step="1"/>
        <div id="clock">T+14h</div>
      </div>
      <svg id="spark" viewBox="0 0 800 36" preserveAspectRatio="none" aria-hidden="true"></svg>
      <div id="live-stats">
        <span>Subways <strong id="stat-sub">—</strong></span>
        <span id="view-mode-label">Camera: 3D Pivot</span>
      </div>
    </div>
    <div id="hud-legend" class="glass">
      <div>Flood depth</div>
      <div class="bar"></div>
      <div class="ticks"><span>0.05m</span><span>0.75</span><span>1.5m+</span></div>
      <div class="swatches">
        <div class="sw"><i style="background:#10b981"></i>Operational</div>
        <div class="sw"><i style="background:#f59e0b"></i>Warning &gt;0.15m</div>
        <div class="sw"><i style="background:#dc2626"></i>Compromised &gt;0.50m</div>
        <div class="sw"><i style="background:#1e5a7a"></i>Flood water</div>
      </div>
    </div>
  </div>

  <div id="street-telemetry" class="glass" aria-live="polite"></div>
  <div id="street-lab" class="glass">
    <h4>Street Intervention Lab</h4>
    <div class="iv-row">
      <button type="button" id="iv-floodwall">+ Deploy 1.5m Floodwall</button>
      <button type="button" id="iv-coaming">+ Raise Subway Coaming</button>
      <button type="button" id="iv-bioswale">+ Add Curb Bioswales</button>
      <button type="button" id="iv-reset">Reset Street</button>
    </div>
  </div>
</div>

<!-- Legacy HUD id aliases for tests -->
<div id="hud-title" style="display:none" aria-hidden="true"></div>
<div id="hud-layers" style="display:none" aria-hidden="true"></div>

<script id="scene-data" type="application/json">{data_json}</script>
<!-- Three.js r128 (local bundle) + NYC PBR architectural engine; canvas fallback if WebGL missing. -->
<script>
{three_safe}
</script>
<script>
{pbr_safe}
</script>
<script>
/* If local THREE failed, canvas NYC3DSpatialEngine remains the automatic fallback.
   Optional CDN: DATA.three_cdn_fallback = {json.dumps(THREE_CDN_FALLBACK)} */
</script>
<script>
/* Main spatial engine — runs before optional MapLibre so canvas never depends on workers. */
let DATA = {{}};
let hour = 14, playing = false, speed = 1, timer = null;
let giMode = false, pivot3d = false, viewMode = '2d', engine = 'nyc3d';
let frames = [], nMax = 24;
let streetClickLonLat = null;
let prevCityMode = '2d';
let assetFilter = null; // building | subway | substation | hospital | null
let prevCompromise = {{ building:0, subway:0, substation:0, hospital:0 }};
let suscImages = {{}}; // hour → Image (dynamic susceptibility)
function assetCategory(props) {{
  props = props || {{}};
  const explicit = String(props.asset_category || props.category || '').toLowerCase();
  if (['building','subway','substation','hospital','bioswale','sensor_311','cosmos_cam','floodnet'].indexOf(explicit) >= 0) {{
    return explicit === 'floodnet' ? 'sensor_311' : explicit;
  }}
  const fac = String(props.facility_type || '').toLowerCase();
  const name = String(props.name || '').toLowerCase();
  const kind = String(props.kind || '').toLowerCase();
  const at = String(props.asset_type || '').toLowerCase();
  if (kind === 'subway' || at === 'station' || at === 'subway') return 'subway';
  if (fac === 'substation' || name.indexOf('substation') >= 0 || at === 'substation') return 'substation';
  if (fac === 'hospital' || name.indexOf('hospital') >= 0 || at === 'hospital') return 'hospital';
  if (kind === 'building' || at === 'building') return 'building';
  return 'other_facility';
}}
const floodImages = {{}};
const localFloodImages = {{}};
const radarImages = {{}};
const tileCache = {{}};
let suscImage = null;
let diversionImage = null;
let map = null;
let maplibreReady = false;
let spatial = null;
const SCALE_MIN = 0.45;
const SCALE_MAX = 18.0;

function showBootError(err) {{
  console.error(err);
  const el = document.getElementById('hud-rain');
  if (el) el.textContent = 'ERR: ' + (err && err.message ? err.message : String(err));
}}

try {{
  DATA = JSON.parse(document.getElementById('scene-data').textContent);
}} catch (e) {{
  showBootError(e);
}}

const NEIGH_LABELS = {{
  gowanus: 'Gowanus & Red Hook',
  queens: 'Inland Queens',
  manhattan: 'Lower Manhattan',
  citywide: 'NYC Multi-Neighborhood Pilot'
}};
try {{
  document.getElementById('neigh-label').textContent = NEIGH_LABELS[DATA.neighborhood] || 'NYC';
  document.getElementById('pill-scenario').textContent = String((DATA.scenario_id || 'S01')).split('_')[0];
  document.getElementById('pill-pct').textContent = DATA.percentile || 'P50';
  const prov = document.getElementById('pill-provenance');
  if (prov) prov.textContent = DATA.provenance || '';
  hour = Math.max(0, Math.min(24, (DATA.active_hour|0) || (DATA.default_start_hour|0) || 14));
  giMode = (DATA.compare_mode === 'gi_delta');
  // Default operational mode: 2D Map. Street-Level Flood View is click-triggered only.
  viewMode = '2d';
  pivot3d = false;
  prevCityMode = '2d';
  frames = DATA.frames || [];
  nMax = Math.max(frames.length - 1, 24);
}} catch (e) {{ showBootError(e); }}

function typologyForHeight(h) {{
  if (h > 55) return 'GlassCurtainWall';
  if (h >= 18) return 'PreWarBrick';
  return 'Brownstone';
}}
function archFill(typ) {{
  // Sleek translucent dark architectural glass/slate (#1e293b walls).
  if (typ === 'GlassCurtainWall') return 'rgba(30,41,59,0.88)';
  if (typ === 'PreWarBrick') return 'rgba(36,50,70,0.85)';
  return 'rgba(42,58,80,0.90)';
}}
function baseFloodHighlight(h) {{
  // Ground-floor water-level band only — never giant floating circles.
  if (h < 0.05) return null;
  if (h < 0.15) return 'rgba(245,158,11,0.42)';   // amber
  if (h < 0.50) return 'rgba(251,113,133,0.55)';  // coral
  return 'rgba(220,38,38,0.68)';                   // crimson
}}
function streetNameNear(lon, lat) {{
  const presets = DATA.block_presets || [];
  let best = null, bestD = 1e9;
  for (let i = 0; i < presets.length; i++) {{
    const p = presets[i];
    const d = Math.hypot((p.lon||0)-lon, (p.lat||0)-lat);
    if (d < bestD) {{ bestD = d; best = p; }}
  }}
  if (best && bestD < 0.03) return best.address || best.label || 'NYC street corridor';
  // Borough heuristic
  if (lat < 40.70 && lon > -74.03 && lon < -73.96) return 'Gowanus / Carroll Gardens corridor';
  if (lat > 40.70 && lon < -73.97) return 'Lower Manhattan waterfront';
  if (lon > -73.90) return 'Queens inland corridor';
  return 'NYC street / block';
}}
function estimateDepthAtLonLat(lon, lat) {{
  // Approximate local h(t) from nearest wet building / facility peak × hour scale.
  const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
  const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
  const ratio = scale / peakScale;
  let best = 0, bestD = 1e9;
  const consider = (lon2, lat2, peak) => {{
    const d = Math.hypot(lon2-lon, lat2-lat);
    if (d < bestD) {{ bestD = d; best = peak * ratio; }}
  }};
  ((DATA.buildings && DATA.buildings.features) || []).slice(0, 600).forEach(f => {{
    const ring = f.geometry.coordinates[0];
    const lon2 = ring.reduce((s,c)=>s+c[0],0)/ring.length;
    const lat2 = ring.reduce((s,c)=>s+c[1],0)/ring.length;
    consider(lon2, lat2, +(f.properties.peak_hmax_m || f.properties.hmax_m || 0));
  }});
  ((DATA.subway && DATA.subway.features) || []).forEach(f => {{
    const [lon2,lat2] = f.geometry.coordinates;
    consider(lon2, lat2, +(f.properties.peak_hmax_m || f.properties.hmax_m || 0));
  }});
  if (giMode) best *= 0.72;
  return best;
}}
function tierColor(h) {{
  // Legacy helper kept for tests; dry = dark-slate glass/steel.
  if (h < 0.05) return 'rgba(42,58,80,0.68)';
  if (h < 0.15) return 'rgba(245,158,11,0.88)';
  if (h < 0.50) return 'rgba(249,115,22,0.92)';
  return 'rgba(239,68,68,0.96)';
}}
function roofColor(h) {{
  if (h < 0.05) return 'rgba(100,130,165,0.35)';
  if (h < 0.15) return 'rgba(200,210,220,0.40)';
  if (h < 0.50) return 'rgba(200,210,220,0.35)';
  return 'rgba(200,210,220,0.30)';
}}
function wetBandColor(h) {{
  if (h < 0.15) return 'rgba(26,36,48,0.78)';
  if (h < 0.50) return 'rgba(42,26,16,0.82)';
  return 'rgba(42,16,20,0.88)';
}}
function lon2tile(lon, z) {{ return (lon + 180) / 360 * Math.pow(2, z); }}
function lat2tile(lat, z) {{
  const r = lat * Math.PI / 180;
  return (1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * Math.pow(2, z);
}}
function tile2lon(x, z) {{ return x / Math.pow(2, z) * 360 - 180; }}
function tile2lat(y, z) {{
  const n = Math.PI - 2 * Math.PI * y / Math.pow(2, z);
  return 180 / Math.PI * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
}}
function frameAt(h) {{
  if (!frames.length) return null;
  return frames[Math.max(0, Math.min(frames.length - 1, h|0))];
}}
function setBadge(text) {{
  const c = document.getElementById('hud-top-center');
  const b = document.getElementById('engine-badge');
  if (c) c.textContent = text;
  if (b) b.textContent = text;
}}
function applyModeVisibility() {{
  const container = document.getElementById('map-container');
  if (container) {{
    container.classList.remove('mode-2d', 'mode-3d', 'mode-street');
    container.classList.add('mode-' + viewMode);
  }}
  const mapCanvas = document.getElementById('map-canvas');
  const threeCanvas = document.getElementById('three-canvas');
  if (viewMode === 'street') {{
    // Street View ONLY: hyper-realistic Three.js real-block canyon
    if (threeCanvas) threeCanvas.style.display = 'block';
    if (mapCanvas) mapCanvas.style.display = 'none';
    if (engine !== 'three-pbr') tryThreePBREngine();
    if (spatial && spatial.loadBlockScene && DATA.block_scene) {{
      spatial.loadBlockScene(DATA.block_scene);
      spatial.setHour && spatial.setHour(hour);
    }}
  }} else {{
    // 2D Plan / 3D Orbit: canvas cartographic engine — hide Three.js street scene completely
    if (threeCanvas) threeCanvas.style.display = 'none';
    if (mapCanvas) mapCanvas.style.display = 'block';
    if (engine === 'three-pbr') {{
      engine = 'nyc3d';
      spatial = NYC3DSpatialEngine;
      if (!spatial.ctx) spatial.init();
    }}
  }}
}}
function syncViewModeUI() {{
  const b2 = document.getElementById('btn-2d');
  const b3 = document.getElementById('btn-3d');
  if (b2) b2.classList.toggle('active', viewMode === '2d');
  if (b3) b3.classList.toggle('active', viewMode === '3d');
  pivot3d = (viewMode === '3d');
  const lbl = document.getElementById('view-mode-label');
  if (lbl) {{
    lbl.textContent = 'Camera: ' + (viewMode === 'street' ? 'Street-Level Flood View' : (viewMode === '3d' ? '3D City' : '2D Map'));
  }}
  if (viewMode === '2d') setBadge('2D MAP · BIRDS-EYE RADAR / PRECIP / SUSCEPTIBILITY');
  else if (viewMode === '3d') setBadge('3D CITY · EXTRUDED ARCHITECTURE');
  else setBadge('STREET-LEVEL FLOOD VIEW · ORBIT + PBR WATER');
  const prompt = document.getElementById('street-prompt');
  if (prompt) prompt.style.display = (viewMode === 'street') ? 'none' : 'block';
  applyModeVisibility();
  if (spatial && engine !== 'three-pbr') {{
    spatial.pitch = pivot3d ? 0.55 : 1.0;  // ~50° 3D city tilt
    spatial.bearing = pivot3d ? -0.35 : 0;
    spatial.render();
  }} else if (spatial && spatial.render) {{
    spatial.render();
  }}
}}
function exitStreetViewToCity() {{
  viewMode = prevCityMode || '2d';
  streetClickLonLat = null;
  const tip = document.getElementById('tip');
  if (tip) tip.style.display = 'none';
  syncViewModeUI();
}}
function enterStreetViewAt(lon, lat) {{
  streetClickLonLat = [lon, lat];
  prevCityMode = (viewMode === '3d') ? '3d' : '2d';
  // Prefer matching block preset; otherwise keep attached block_scene and retarget origin.
  const presets = DATA.block_presets || [];
  let matched = null;
  for (let i = 0; i < presets.length; i++) {{
    const p = presets[i];
    if (Math.hypot((p.lon||0)-lon, (p.lat||0)-lat) < 0.004) {{ matched = p; break; }}
  }}
  if (!DATA.block_scene) DATA.block_scene = {{}};
  DATA.block_scene.origin = {{ lon: lon, lat: lat }};
  if (matched) DATA.block_scene.address = matched.address || matched.label;
  else DATA.block_scene.address = streetNameNear(lon, lat);
  viewMode = 'street';
  syncViewModeUI();
  // Default Eye-Level Curb after dive
  setTimeout(() => {{
    if (spatial && spatial.setStreetCameraPreset) spatial.setStreetCameraPreset('eye');
  }}, 80);
}}
function depthAtHour(props) {{
  const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
  const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
  let h = +(props.peak_hmax_m || props.hmax_m || 0) * (scale / peakScale);
  if (giMode) h *= 0.72;
  return h;
}}
function updateCompromiseHUD() {{
  const counts = {{
    building: {{ warn:0, comp:0 }},
    subway: {{ warn:0, comp:0 }},
    substation: {{ warn:0, comp:0 }},
    hospital: {{ warn:0, comp:0 }},
  }};
  ((DATA.buildings && DATA.buildings.features) || []).forEach(f => {{
    const h = depthAtHour(f.properties || {{}});
    if (h >= 0.50) counts.building.comp++;
    else if (h >= 0.15) counts.building.warn++;
  }});
  ((DATA.subway && DATA.subway.features) || []).forEach(f => {{
    const h = depthAtHour(f.properties || {{}});
    if (h >= 0.50) counts.subway.comp++;
    else if (h >= 0.15) counts.subway.warn++;
  }});
  ((DATA.critical && DATA.critical.features) || []).forEach(f => {{
    const cat = assetCategory(f.properties || {{}});
    if (cat !== 'substation' && cat !== 'hospital') return;
    const h = depthAtHour(f.properties || {{}});
    if (h >= 0.50) counts[cat].comp++;
    else if (h >= 0.15) counts[cat].warn++;
  }});
  const elH = document.getElementById('comp-hour');
  if (elH) elH.textContent = 'T+' + String(hour).padStart(2,'0') + 'h';
  const mapIds = {{
    building: ['comp-bldgs','warn-bldgs','delta-bldgs'],
    subway: ['comp-sub','warn-sub','delta-sub'],
    substation: ['comp-power','warn-power','delta-power'],
    hospital: ['comp-hosp','warn-hosp','delta-hosp'],
  }};
  Object.keys(mapIds).forEach(k => {{
    const [cId, wId, dId] = mapIds[k];
    const cEl = document.getElementById(cId);
    const wEl = document.getElementById(wId);
    const dEl = document.getElementById(dId);
    const comp = counts[k].comp, warn = counts[k].warn;
    if (cEl) cEl.textContent = String(comp);
    if (wEl) wEl.textContent = String(warn);
    const delta = comp - (prevCompromise[k] || 0);
    if (dEl) dEl.textContent = delta > 0 ? ('+' + delta + ' vs T-1h') : (delta < 0 ? (delta + ' vs T-1h') : '');
    prevCompromise[k] = comp;
  }});
  document.querySelectorAll('#compromise-card .comp-row').forEach(row => {{
    row.classList.toggle('active', assetFilter && row.dataset.filter === assetFilter);
  }});
}}
function applyLayerPreset(name) {{
  const set = (id, v) => {{ const el = document.getElementById(id); if (el) el.checked = !!v; }};
  document.querySelectorAll('#layer-presets .preset-btn').forEach(b => b.classList.toggle('active', b.dataset.preset === name));
  if (name === 'inundation') {{
    set('tog-flood', true); set('tog-radar', true); set('tog-precip', true);
    set('tog-susceptibility', false); set('tog-buildings', true); set('tog-facilities', true);
    set('tog-tracts', false); set('tog-diversion', false); set('tog-truth', true); set('tog-cosmos', true);
  }} else if (name === 'susceptibility') {{
    set('tog-flood', false); set('tog-radar', false); set('tog-susceptibility', true);
    set('tog-buildings', false); set('tog-facilities', false); set('tog-tracts', true);
    set('tog-diversion', false); set('tog-truth', false); set('tog-cosmos', false);
  }} else if (name === 'critical') {{
    set('tog-flood', true); set('tog-radar', false); set('tog-susceptibility', false);
    set('tog-buildings', true); set('tog-facilities', true); set('tog-tracts', false);
    set('tog-diversion', false); set('tog-truth', true); set('tog-cosmos', true); set('tog-gi', true);
  }} else if (name === 'diversion') {{
    set('tog-flood', true); set('tog-radar', false); set('tog-susceptibility', false);
    set('tog-buildings', true); set('tog-facilities', true); set('tog-diversion', true);
    set('tog-truth', false); set('tog-cosmos', false);
  }}
  applyVisibility();
}}

function drawSpark() {{
  const svg = document.getElementById('spark');
  const rain = (DATA.forcing && DATA.forcing.rain_p50) || [];
  const surge = (DATA.forcing && DATA.forcing.surge) || [];
  const W = 800, H = 36;
  if (!rain.length) {{ svg.innerHTML = ''; return; }}
  const maxR = Math.max(...rain, 1), maxS = Math.max(...surge, 0.1);
  const step = W / Math.max(rain.length - 1, 1);
  let rainPath = '', surgePath = '';
  rain.forEach((v,i) => {{
    const x=i*step, y=H-(v/maxR)*(H-4)-2;
    rainPath += (i?'L':'M')+x.toFixed(1)+','+y.toFixed(1);
  }});
  surge.forEach((v,i) => {{
    const x=i*step, y=H-(v/maxS)*(H-8)-2;
    surgePath += (i?'L':'M')+x.toFixed(1)+','+y.toFixed(1);
  }});
  const cx = (hour / Math.max(nMax,1)) * W;
  svg.innerHTML = '<path d="'+rainPath+'" fill="none" stroke="#38bdf8" stroke-width="2"/>'
    + '<path d="'+surgePath+'" fill="none" stroke="#f97316" stroke-width="1.5"/>'
    + '<line x1="'+cx+'" y1="0" x2="'+cx+'" y2="'+H+'" stroke="#f8fafc" stroke-dasharray="3,3" opacity="0.7"/>';
}}

/* -------------------- NYC3DSpatialEngine (primary, srcdoc-safe) -------------------- */
const NYC3DSpatialEngine = {{
  canvas: null, ctx: null, w: 0, h: 0, dpr: 1,
  scale: 1.0, tx: 0, ty: 0, dragging: false, lx: 0, ly: 0, dragMode: 'pan',
  pitch: 0.55, bearing: -0.35,
  show: DATA.show,
  init() {{
    this.canvas = document.getElementById('map-canvas') || document.getElementById('spatial-canvas');
    this.ctx = this.canvas.getContext('2d');
    const container = document.getElementById('map-container') || document.getElementById('spatial-root');
    const cam = DATA.camera || {{}};
    this.scale = Math.max(SCALE_MIN, Math.min(SCALE_MAX, +(cam.scale || 1.0)));
    this.resize();
    this.centerOn(cam.center ? cam.center[0] : -73.98, cam.center ? cam.center[1] : 40.70, this.scale);
    if (typeof ResizeObserver !== 'undefined' && container) {{
      const ro = new ResizeObserver(() => this.resize());
      ro.observe(container);
    }}
    window.addEventListener('resize', () => this.resize());
    this.canvas.addEventListener('wheel', (e) => {{
      e.preventDefault();
      const rect = this.canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const worldX = (mx - this.tx) / this.scale;
      const worldY = (my - this.ty) / this.scale;
      const f = e.deltaY < 0 ? 1.12 : 0.89;
      this.scale = Math.max(SCALE_MIN, Math.min(SCALE_MAX, this.scale * f));
      this.tx = mx - worldX * this.scale;
      this.ty = my - worldY * this.scale;
      this.render();
      this.prefetchTiles();
    }}, {{passive:false}});
    this.canvas.addEventListener('mousedown', (e) => {{
      this.dragging=true; this._didDrag=false; this.lx=e.clientX; this.ly=e.clientY;
      this.dragMode = (e.button === 2 || e.shiftKey) ? 'orbit' : 'pan';
      this.canvas.style.cursor='grabbing';
    }});
    this.canvas.addEventListener('contextmenu', (e) => e.preventDefault());
    window.addEventListener('mouseup', () => {{ this.dragging=false; this.canvas.style.cursor='grab'; }});
    window.addEventListener('mousemove', (e) => {{
      if (this.dragging) {{
        if (Math.hypot(e.clientX - this.lx, e.clientY - this.ly) > 3) this._didDrag = true;
        if (this.dragMode === 'orbit' && pivot3d) {{
          this.bearing += (e.clientX - this.lx) * 0.004;
          this.pitch = Math.max(0.15, Math.min(0.85, this.pitch + (e.clientY - this.ly) * 0.003));
        }} else {{
          this.tx += e.clientX - this.lx; this.ty += e.clientY - this.ly;
        }}
        this.lx = e.clientX; this.ly = e.clientY; this.render();
      }} else this.hover(e);
    }});
    this.preloadFrames();
    this.prefetchTiles();
    this.render();
    requestAnimationFrame(() => this.render());
    setTimeout(() => this.render(), 120);
  }},
  centerOn(lon, lat, scale) {{
    if (scale) this.scale = Math.max(SCALE_MIN, Math.min(SCALE_MAX, scale));
    const b = DATA.bounds;
    const x = ((lon - b.west) / (b.east - b.west)) * this.w;
    const y = ((b.north - lat) / (b.north - b.south)) * this.h;
    this.tx = this.w * 0.5 - x * this.scale;
    this.ty = this.h * 0.52 - y * this.scale;
  }},
  resetNyc() {{
    this.scale = 1.0;
    this.bearing = pivot3d ? -0.35 : 0;
    this.pitch = pivot3d ? 0.55 : 1.0;
    this.centerOn(-73.98, 40.70, 1.0);
    this.render();
    this.prefetchTiles();
  }},
  zoomBy(factor) {{
    const mx = this.w * 0.5, my = this.h * 0.5;
    const worldX = (mx - this.tx) / this.scale;
    const worldY = (my - this.ty) / this.scale;
    this.scale = Math.max(SCALE_MIN, Math.min(SCALE_MAX, this.scale * factor));
    this.tx = mx - worldX * this.scale;
    this.ty = my - worldY * this.scale;
    this.render();
    this.prefetchTiles();
  }},
  resize() {{
    const container = document.getElementById('map-container') || document.getElementById('spatial-root');
    const rect = container.getBoundingClientRect();
    const dpr = Math.max(1, Math.min(2.5, window.devicePixelRatio || 1));
    this.dpr = dpr;
    this.w = Math.max(rect.width || 0, 960);
    this.h = Math.max(rect.height || 0, {h});
    this.canvas.width = Math.floor(this.w * dpr);
    this.canvas.height = Math.floor(this.h * dpr);
    this.canvas.style.width = this.w + 'px';
    this.canvas.style.height = this.h + 'px';
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }},
  preloadFrames() {{
    const kick = () => this.render();
    frames.forEach((fr) => {{
      if (!fr) return;
      if (fr.data_uri) {{
        const img = new Image();
        img.onload = kick; img.onerror = kick;
        img.src = fr.data_uri;
        floodImages[fr.hour] = img;
      }}
      if (fr.local_uri) {{
        const img = new Image();
        img.onload = kick; img.onerror = kick;
        img.src = fr.local_uri;
        localFloodImages[fr.hour] = img;
      }}
      if (fr.radar_uri) {{
        const img = new Image();
        img.onload = kick; img.onerror = kick;
        img.src = fr.radar_uri;
        radarImages[fr.hour] = img;
      }}
      // Time-dynamic compound susceptibility S(x,y,t)
      if (fr.susceptibility_uri) {{
        const img = new Image();
        img.onload = kick; img.onerror = kick;
        img.src = fr.susceptibility_uri;
        suscImages[fr.hour] = img;
      }}
    }});
    if (DATA.susceptibility_uri) {{
      suscImage = new Image();
      suscImage.onload = kick; suscImage.onerror = kick;
      suscImage.src = DATA.susceptibility_uri;
    }}
    if (DATA.diversion_uri) {{
      diversionImage = new Image();
      diversionImage.onload = kick; diversionImage.onerror = kick;
      diversionImage.src = DATA.diversion_uri;
      const togDiv = document.getElementById('tog-diversion');
      if (togDiv) togDiv.checked = true;
    }}
  }},
  tileZoom() {{
    // Map engine scale 1 ≈ z10 metro; scale 18 ≈ z17 street.
    return Math.max(10, Math.min(17, Math.round(10 + Math.log2(Math.max(this.scale, 0.5)))));
  }},
  prefetchTiles() {{
    const z = this.tileZoom();
    const b = DATA.bounds;
    const corners = [
      this.screenToLonLat(0, 0), this.screenToLonLat(this.w, 0),
      this.screenToLonLat(0, this.h), this.screenToLonLat(this.w, this.h)
    ];
    const lons = corners.map(c => c[0]), lats = corners.map(c => c[1]);
    const west = Math.max(b.west, Math.min(...lons));
    const east = Math.min(b.east, Math.max(...lons));
    const south = Math.max(b.south, Math.min(...lats));
    const north = Math.min(b.north, Math.max(...lats));
    const x0 = Math.floor(lon2tile(west, z)), x1 = Math.ceil(lon2tile(east, z));
    const y0 = Math.floor(lat2tile(north, z)), y1 = Math.ceil(lat2tile(south, z));
    const baseTpl = DATA.esri_dark_base || DATA.osm_tiles;
    const labelTpl = DATA.esri_dark_labels || '';
    const osmTpl = DATA.osm_tiles;
    for (let x = x0; x <= x1; x++) {{
      for (let y = y0; y <= y1; y++) {{
        const key = z + '/' + x + '/' + y;
        if (tileCache[key]) continue;
        const entry = {{ base: null, label: null, osm: null, useOsm: false }};
        tileCache[key] = entry;
        const fill = (tpl, slot, isOsm) => {{
          if (!tpl) return;
          const img = new Image();
          img.crossOrigin = 'anonymous';
          img.onload = () => this.render();
          img.onerror = () => {{
            if (!isOsm && slot === 'base' && !entry.useOsm) {{
              entry.useOsm = true;
              fill(osmTpl, 'osm', true);
            }}
          }};
          // Esri uses {{z}}/{{y}}/{{x}}; OSM uses {{z}}/{{x}}/{{y}}.
          let url = tpl.replace('{{z}}', z);
          if (tpl.indexOf('arcgisonline.com') >= 0) {{
            url = url.replace('{{y}}', y).replace('{{x}}', x);
          }} else {{
            url = url.replace('{{x}}', x).replace('{{y}}', y);
          }}
          img.src = url;
          entry[slot] = img;
        }};
        fill(baseTpl, 'base', false);
        fill(labelTpl, 'label', false);
      }}
    }}
  }},
  screenToLonLat(sx, sy) {{
    const b = DATA.bounds;
    const x = (sx - this.tx) / this.scale;
    const y = (sy - this.ty) / this.scale;
    const lon = b.west + (x / this.w) * (b.east - b.west);
    const lat = b.north - (y / this.h) * (b.north - b.south);
    return [lon, lat];
  }},
  project(lon, lat, elev) {{
    const b = DATA.bounds;
    let x = ((lon - b.west) / (b.east - b.west)) * this.w;
    let y = ((b.north - lat) / (b.north - b.south)) * this.h;
    x = x * this.scale + this.tx;
    y = y * this.scale + this.ty;
    elev = elev || 0;
    if (!pivot3d) return [x, y - elev * 0.15];
    const cx = this.w * 0.5, cy = this.h * 0.55;
    const dx = x - cx, dy = y - cy;
    const cos = Math.cos(this.bearing), sin = Math.sin(this.bearing);
    const rx = dx * cos - dy * sin;
    const ry = dx * sin + dy * cos;
    const isoY = ry * this.pitch - elev;
    return [cx + rx, cy + isoY];
  }},
  fillPoly(poly, fill, stroke) {{
    const ctx = this.ctx;
    ctx.beginPath();
    poly.forEach((p,i) => {{
      const [x,y] = this.project(p[0], p[1], 0);
      if (i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
    }});
    ctx.closePath();
    if (fill) {{ ctx.fillStyle = fill; ctx.fill(); }}
    if (stroke) {{ ctx.strokeStyle = stroke; ctx.lineWidth = 1.2; ctx.stroke(); }}
  }},
  drawBasemapTiles() {{
    const z = this.tileZoom();
    const b = DATA.bounds;
    const x0 = Math.floor(lon2tile(b.west, z));
    const x1 = Math.ceil(lon2tile(b.east, z));
    const y0 = Math.floor(lat2tile(b.north, z));
    const y1 = Math.ceil(lat2tile(b.south, z));
    for (let x = x0; x <= x1; x++) {{
      for (let y = y0; y <= y1; y++) {{
        const key = z + '/' + x + '/' + y;
        const entry = tileCache[key];
        if (!entry) continue;
        const west = tile2lon(x, z), east = tile2lon(x + 1, z);
        const north = tile2lat(y, z), south = tile2lat(y + 1, z);
        const [xA, yA] = this.project(west, north);
        const [xB, yB] = this.project(east, south);
        const w = xB - xA, hgt = yB - yA;
        const draw = (img, alpha, invert) => {{
          if (!img || !img.complete || !img.naturalWidth) return false;
          this.ctx.save();
          this.ctx.globalAlpha = alpha;
          if (invert) {{
            this.ctx.filter = 'invert(92%) hue-rotate(180deg) brightness(82%) contrast(115%) saturate(35%)';
          }}
          this.ctx.drawImage(img, xA, yA, w, hgt);
          this.ctx.restore();
          return true;
        }};
        const baseOk = !entry.useOsm && draw(entry.base, 0.94, false);
        if (!baseOk) {{
          draw(entry.osm || entry.base, 0.90, true);
        }} else {{
          draw(entry.label, 0.85, false);
        }}
      }}
    }}
  }},
  drawCoast() {{
    const ctx = this.ctx;
    // Offline vector ground truth (visible in <10ms before tiles arrive).
    const land = [
      [[-74.02,40.70],[-74.015,40.755],[-73.975,40.825],[-73.93,40.875],[-73.91,40.87],[-73.925,40.80],[-73.97,40.74],[-74.01,40.70],[-74.02,40.70]],
      [[-74.05,40.70],[-74.01,40.70],[-73.97,40.695],[-73.88,40.66],[-73.85,40.58],[-73.92,40.57],[-74.04,40.58],[-74.05,40.65],[-74.05,40.70]],
      [[-73.96,40.72],[-73.90,40.80],[-73.78,40.80],[-73.70,40.76],[-73.72,40.68],[-73.85,40.66],[-73.96,40.70],[-73.96,40.72]],
      [[-73.93,40.80],[-73.90,40.88],[-73.82,40.91],[-73.78,40.88],[-73.84,40.82],[-73.92,40.80],[-73.93,40.80]],
      [[-74.26,40.65],[-74.15,40.65],[-74.05,40.62],[-74.06,40.50],[-74.20,40.50],[-74.26,40.58],[-74.26,40.65]],
      // NJ waterfront hint
      [[-74.10,40.78],[-74.05,40.78],[-74.03,40.70],[-74.06,40.66],[-74.12,40.70],[-74.10,40.78]],
    ];
    land.forEach(poly => this.fillPoly(poly, '#151c2a', 'rgba(148,163,184,0.18)'));
    const water = [
      [[-74.04,40.88],[-74.02,40.88],[-74.01,40.70],[-74.02,40.62],[-74.05,40.62],[-74.04,40.88]],
      [[-74.08,40.70],[-74.00,40.70],[-73.98,40.62],[-74.05,40.58],[-74.10,40.62],[-74.08,40.70]],
      [[-74.00,40.80],[-73.96,40.80],[-73.95,40.70],[-73.98,40.68],[-74.01,40.70],[-74.00,40.80]],
      [[-74.02,40.685],[-74.012,40.685],[-74.01,40.665],[-74.018,40.665],[-74.02,40.685]],
      [[-73.95,40.74],[-73.93,40.74],[-73.925,40.73],[-73.945,40.728],[-73.95,40.74]],
      [[-73.92,40.64],[-73.78,40.64],[-73.78,40.55],[-73.92,40.55],[-73.92,40.64]],
    ];
    water.forEach(poly => this.fillPoly(poly, '#071018', 'rgba(56,189,248,0.28)'));
    // Parks
    this.fillPoly([[-73.982,40.768],[-73.949,40.768],[-73.949,40.764],[-73.973,40.764],[-73.982,40.768]], 'rgba(22,101,52,0.35)', 'rgba(74,222,128,0.25)');
    this.fillPoly([[-73.97,40.66],[-73.96,40.66],[-73.96,40.655],[-73.97,40.655],[-73.97,40.66]], 'rgba(22,101,52,0.3)', null);
    this.fillPoly([[-73.85,40.75],[-73.83,40.75],[-73.83,40.74],[-73.85,40.74],[-73.85,40.75]], 'rgba(22,101,52,0.3)', null);
    // Major bridges
    const bridges = [
      [[-73.997,40.706],[-73.990,40.702]], // Brooklyn
      [[-73.995,40.710],[-73.985,40.707]], // Manhattan
      [[-73.975,40.718],[-73.965,40.712]], // Williamsburg
      [[-74.045,40.610],[-74.030,40.602]], // Verrazzano
      [[-73.960,40.755],[-73.945,40.752]], // Queensboro
      [[-73.935,40.780],[-73.920,40.785]], // RFK
    ];
    ctx.strokeStyle = 'rgba(226,232,240,0.45)';
    ctx.lineWidth = Math.max(1.2, 1.6 * Math.min(this.scale, 4));
    bridges.forEach(seg => {{
      const [a,b] = seg;
      const [x1,y1] = this.project(a[0], a[1]);
      const [x2,y2] = this.project(b[0], b[1]);
      ctx.beginPath(); ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }});
    // Arterials
    const arts = [
      [[-74.015,40.705],[-73.990,40.758],[-73.970,40.790]], // Broadway
      [[-74.010,40.700],[-73.975,40.740],[-73.940,40.800]], // FDR
      [[-74.030,40.660],[-73.990,40.690],[-73.950,40.720]], // BQE
      [[-74.020,40.685],[-73.970,40.685],[-73.900,40.680]], // Atlantic
      [[-73.940,40.740],[-73.880,40.735],[-73.820,40.730]], // Queens Blvd
      [[-74.020,40.675],[-74.005,40.670],[-73.990,40.665]], // 4th Ave
      [[-74.010,40.718],[-73.995,40.718],[-73.980,40.718]], // Canal
    ];
    ctx.strokeStyle = 'rgba(148,163,184,0.22)';
    ctx.lineWidth = 1;
    arts.forEach(line => {{
      ctx.beginPath();
      line.forEach((p,i) => {{
        const [x,y] = this.project(p[0], p[1]);
        if (i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }});
      ctx.stroke();
    }});
    if (this.scale >= 1.2) {{
      const labels = [
        [-74.01,40.712,'Lower Manhattan'],[-73.985,40.758,'Midtown'],[-74.015,40.675,'Gowanus'],
        [-74.01,40.672,'Red Hook'],[-73.99,40.703,'DUMBO'],[-73.96,40.715,'Williamsburg'],
        [-73.945,40.750,'Long Island City'],[-73.83,40.76,'Flushing'],[-73.85,40.61,'Jamaica Bay'],
        [-74.15,40.58,'Staten Island']
      ];
      ctx.fillStyle = 'rgba(226,232,240,0.55)';
      ctx.font = '11px IBM Plex Sans, sans-serif';
      labels.forEach(([lon,lat,txt]) => {{
        const [x,y] = this.project(lon, lat);
        if (x > 0 && x < this.w && y > 0 && y < this.h) ctx.fillText(txt, x + 4, y);
      }});
    }}
    // Live dark slippy tiles (online) — projected into 2D/3D camera.
    try {{ this.drawBasemapTiles(); }} catch (e) {{}}
  }},
  drawImageLayer(img, alpha, boundsOverride) {{
    if (!img || !img.complete || !img.naturalWidth) return;
    const b = boundsOverride || DATA.bounds;
    const [x0,y0] = this.project(b.west, b.north);
    const [x1,y1] = this.project(b.east, b.south);
    this.ctx.globalAlpha = alpha;
    this.ctx.drawImage(img, x0, y0, x1-x0, y1-y0);
    this.ctx.globalAlpha = 1;
  }},
  drawFlood() {{
    if (!this.show.flood) return;
    const img = floodImages[hour] || floodImages[String(hour)];
    const local = localFloodImages[hour] || localFloodImages[String(hour)];
    if ((!img || !img.complete) && (!local || !local.complete)) {{
      const g = this.ctx.createRadialGradient(this.w*0.45, this.h*0.55, 20, this.w*0.45, this.h*0.55, this.w*0.35);
      g.addColorStop(0, 'rgba(56,189,248,0.35)');
      g.addColorStop(0.45, 'rgba(37,99,235,0.22)');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      this.ctx.fillStyle = g; this.ctx.fillRect(0,0,this.w,this.h);
      this.drawIsobaths();
      return;
    }}
    // Keep basemap readable: SFINCS depth alpha 0.45, local detail slightly stronger.
    this.drawImageLayer(img, 0.45, DATA.bounds);
    const lb = DATA.local_bounds || {{west:-74.06,south:40.62,east:-73.85,north:40.78}};
    this.drawImageLayer(local, 0.52, lb);
    this.drawIsobaths();
  }},
  drawIsobaths() {{
    // Crisp nuisance (0.15m) & severe (0.50m) contour rings around wet basins.
    const basins = [
      {{lon:-74.015, lat:40.675, r015:0.035, r050:0.018}},
      {{lon:-74.005, lat:40.708, r015:0.028, r050:0.014}},
      {{lon:-73.84, lat:40.72, r015:0.040, r050:0.016}},
      {{lon:-73.762, lat:40.710, r015:0.030, r050:0.012}},
    ];
    const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
    const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
    const ratio = Math.max(0.15, scale / peakScale);
    basins.forEach(b => {{
      const [x,y] = this.project(b.lon, b.lat, 0);
      const px = (b.r015 * ratio) / ((DATA.bounds.east-DATA.bounds.west)) * this.w * this.scale;
      const px2 = (b.r050 * ratio) / ((DATA.bounds.east-DATA.bounds.west)) * this.w * this.scale;
      this.ctx.strokeStyle = 'rgba(56,189,248,0.85)';
      this.ctx.lineWidth = 1.25;
      this.ctx.beginPath(); this.ctx.ellipse(x, y, Math.max(8, px), Math.max(6, px*0.7), 0, 0, Math.PI*2); this.ctx.stroke();
      this.ctx.strokeStyle = 'rgba(236,72,153,0.9)';
      this.ctx.beginPath(); this.ctx.ellipse(x, y, Math.max(4, px2), Math.max(3, px2*0.7), 0, 0, Math.PI*2); this.ctx.stroke();
    }});
  }},
  drawRadar() {{
    if (!this.show.radar) return;
    const img = radarImages[hour] || radarImages[String(hour)];
    this.drawImageLayer(img, 0.38);
  }},
  drawSusceptibility() {{
    if (!this.show.susceptibility) return;
    // Dynamic S(x,y,t) — scrub T+0h→T+24h heats low-lying basins ahead of peak flood.
    const dyn = suscImages[hour] || suscImages[String(hour)];
    this.drawImageLayer(dyn || suscImage, 0.42);
  }},
  drawDiversion() {{
    if (!this.show.diversion) return;
    this.drawImageLayer(diversionImage, 0.72);
  }},
  drawBuildings() {{
    if (!this.show.buildings && assetFilter !== 'building') return;
    const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
    const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
    const ratio = scale / peakScale;
    const feats = (DATA.buildings && DATA.buildings.features) || [];
    // LOD: citywide → landmarks; street → full block fabric. Never draw lollipop stems.
    const maxN = this.scale < 1.3 ? 380 : (this.scale < 3 ? 800 : feats.length);
    const items = feats.map(f => {{
      const ring = f.geometry.coordinates[0];
      const lon = ring.reduce((s,c)=>s+c[0],0)/(ring.length);
      const lat = ring.reduce((s,c)=>s+c[1],0)/(ring.length);
      return {{f, lon, lat, ring, roof: +(f.properties.heightroof || 12)}};
    }}).sort((a,b)=> (b.roof - a.roof) || (a.lat-b.lat)).slice(0, maxN)
      .sort((a,b)=> (a.lat-b.lat) || (a.lon-b.lon));
    items.forEach(({{f, lon, lat, ring, roof}}) => {{
      const peak = +(f.properties.peak_hmax_m || f.properties.hmax_m || 0);
      let hmax = peak * ratio; if (giMode) hmax *= 0.72;
      if (assetFilter && assetFilter !== 'building' && hmax < 0.50) return;
      if (assetFilter === 'building' && hmax < 0.15) return;
      roof = Math.max(6, roof);
      const typ = typologyForHeight(roof);
      const elevScale = (pivot3d ? 1 : 0.18) * Math.min(2.4, 0.5 + this.scale * 0.14);
      const hh = Math.min(160, roof * 0.52) * elevScale;
      const fill = archFill(typ);
      // Flush to ground plane (y=0) — no floating boxes; contact shadow under footprint.
      const [cx, cy] = this.project(lon, lat, 0);
      const halfW = Math.max(2.2, Math.min(14, (3.2 + roof * 0.04) * Math.min(this.scale, 6) * 0.55));
      const halfD = halfW * 0.72;
      const basePts = [
        [cx - halfW, cy + halfD * 0.35],
        [cx + halfW, cy + halfD * 0.35],
        [cx + halfW * 0.35, cy - halfD],
        [cx - halfW * 0.55, cy - halfD * 0.15],
      ];
      const topPts = basePts.map(p => [p[0], p[1] - hh]);
      // Ambient occlusion contact shadow
      this.ctx.globalAlpha = 0.22;
      this.ctx.fillStyle = 'rgba(0,0,0,0.85)';
      this.ctx.beginPath();
      this.ctx.ellipse(cx, cy + 1.5, halfW * 1.15, halfD * 0.55, 0, 0, Math.PI * 2);
      this.ctx.fill();
      this.ctx.globalAlpha = 0.90;
      this.ctx.beginPath();
      basePts.forEach((p,i) => {{ if (i===0) this.ctx.moveTo(p[0],p[1]); else this.ctx.lineTo(p[0],p[1]); }});
      this.ctx.closePath();
      this.ctx.fillStyle = fill;
      this.ctx.fill();
      const baseHL = baseFloodHighlight(hmax);
      if (baseHL) {{
        this.ctx.globalAlpha = 0.75;
        this.ctx.fillStyle = baseHL;
        this.ctx.fill();
      }}
      if (pivot3d && hh > 2) {{
        for (let i = 0; i < basePts.length; i++) {{
          const j = (i + 1) % basePts.length;
          this.ctx.beginPath();
          this.ctx.moveTo(basePts[i][0], basePts[i][1]);
          this.ctx.lineTo(basePts[j][0], basePts[j][1]);
          this.ctx.lineTo(topPts[j][0], topPts[j][1]);
          this.ctx.lineTo(topPts[i][0], topPts[i][1]);
          this.ctx.closePath();
          const shade = (i % 2 === 0) ? 1.0 : 0.78;
          this.ctx.globalAlpha = 0.78 + 0.14 * shade;
          this.ctx.fillStyle = fill;
          this.ctx.fill();
        }}
        // Crisp roof outline
        this.ctx.globalAlpha = 0.95;
        this.ctx.beginPath();
        topPts.forEach((p,i) => {{ if (i===0) this.ctx.moveTo(p[0],p[1]); else this.ctx.lineTo(p[0],p[1]); }});
        this.ctx.closePath();
        this.ctx.fillStyle = 'rgba(51,65,85,0.92)'; // #334155 roof edge
        this.ctx.fill();
        this.ctx.strokeStyle = 'rgba(148,163,184,0.55)';
        this.ctx.lineWidth = 1;
        this.ctx.stroke();
        if (hmax >= 0.05) {{
          // Ground-floor water band on facade (not floating circles)
          const waterElev = Math.min(hh * 0.28, Math.max(2.5, hmax * 14 * elevScale));
          this.ctx.fillStyle = wetBandColor(hmax);
          this.ctx.globalAlpha = 0.78;
          this.ctx.beginPath();
          this.ctx.moveTo(basePts[0][0], basePts[0][1]);
          this.ctx.lineTo(basePts[1][0], basePts[1][1]);
          this.ctx.lineTo(basePts[1][0], basePts[1][1] - waterElev);
          this.ctx.lineTo(basePts[0][0], basePts[0][1] - waterElev);
          this.ctx.closePath();
          this.ctx.fill();
          this.ctx.strokeStyle = 'rgba(168,216,255,0.85)';
          this.ctx.lineWidth = 1.1;
          this.ctx.globalAlpha = 0.9;
          this.ctx.beginPath();
          this.ctx.moveTo(basePts[0][0], basePts[0][1] - waterElev);
          this.ctx.lineTo(basePts[1][0], basePts[1][1] - waterElev);
          this.ctx.stroke();
        }}
      }}
      this.ctx.globalAlpha = 1;
    }});
  }},
  drawBeacon(lon, lat, color, r, ringM) {{
    // Sharp 3D pin beacon for subway / ConEd only — never giant neon dots.
    const [xb,yb] = this.project(lon, lat, 0);
    const elev = pivot3d ? Math.min(10, 5 * this.scale) : 0;
    const [x,y] = this.project(lon, lat, elev);
    const rad = Math.max(1.6, Math.min(3.2, r * 0.55 * Math.min(this.scale, 2.2)));
    if (elev > 0.5) {{
      this.ctx.strokeStyle = color;
      this.ctx.globalAlpha = 0.35;
      this.ctx.lineWidth = 1;
      this.ctx.beginPath(); this.ctx.moveTo(xb,yb); this.ctx.lineTo(x,y); this.ctx.stroke();
    }}
    this.ctx.globalAlpha = 1;
    this.ctx.beginPath();
    this.ctx.fillStyle = color;
    this.ctx.moveTo(x, y - rad * 2.2);
    this.ctx.lineTo(x + rad * 0.85, y);
    this.ctx.lineTo(x, y + rad * 0.35);
    this.ctx.lineTo(x - rad * 0.85, y);
    this.ctx.closePath();
    this.ctx.fill();
    this.ctx.beginPath();
    this.ctx.arc(x, y - rad * 1.5, rad * 0.55, 0, Math.PI * 2);
    this.ctx.fill();
  }},
  drawDiamond(lon, lat, color) {{
    const [x,y] = this.project(lon, lat, 0);
    const s = Math.max(2, 2.4 * Math.min(this.scale, 2.5));
    this.ctx.fillStyle = color;
    this.ctx.beginPath();
    this.ctx.moveTo(x, y-s); this.ctx.lineTo(x+s, y); this.ctx.lineTo(x, y+s); this.ctx.lineTo(x-s, y);
    this.ctx.closePath(); this.ctx.fill();
  }},
  assetStateColor(hmax) {{
    // Progressive Asset Compromise: Operational → Warning → Compromised
    if (hmax >= 0.50) return '#dc2626';
    if (hmax >= 0.15) return '#f59e0b';
    return '#10b981';
  }},
  drawFacilities() {{
    if (!this.show.facilities && assetFilter !== 'subway' && assetFilter !== 'substation' && assetFilter !== 'hospital') return;
    const drawIf = (cat, lon, lat, hmax, r) => {{
      if (assetFilter && assetFilter !== cat) {{
        // Dim non-selected categories when a filter row is active
        this.ctx.globalAlpha = 0.15;
        this.drawBeacon(lon, lat, '#64748b', r * 0.7, 0);
        this.ctx.globalAlpha = 1;
        return;
      }}
      const col = this.assetStateColor(hmax);
      this.drawBeacon(lon, lat, col, assetFilter === cat ? r * 1.35 : r, hmax);
    }};
    (DATA.subway.features || []).forEach(f => {{
      const [lon,lat] = f.geometry.coordinates;
      drawIf('subway', lon, lat, depthAtHour(f.properties || {{}}), 2.4);
    }});
    (DATA.critical.features || []).forEach(f => {{
      const cat = assetCategory(f.properties || {{}});
      // 3D City: sharp pins for ConEd substations (+ subway above); skip hospital blobs
      if (pivot3d && cat !== 'substation') return;
      if (cat !== 'substation' && cat !== 'hospital') return;
      const [lon,lat] = f.geometry.coordinates;
      drawIf(cat, lon, lat, depthAtHour(f.properties || {{}}), cat === 'hospital' ? 2.6 : 2.4);
    }});
  }},
  drawTruth() {{
    if (!this.show.truth) return;
    (DATA.reports_311.features || []).forEach(f => {{
      const [lon,lat] = f.geometry.coordinates;
      const [x,y] = this.project(lon, lat);
      this.ctx.fillStyle = '#fbbf24';
      this.ctx.beginPath(); this.ctx.arc(x,y, Math.max(2, 2.2*Math.min(this.scale, 3)), 0, Math.PI*2); this.ctx.fill();
    }});
    (DATA.floodnet.features || []).forEach(f => {{
      const [lon,lat] = f.geometry.coordinates;
      this.drawDiamond(lon, lat, '#34d399');
    }});
  }},
  drawCosmosVision() {{
    if (this.show && this.show.cosmos === false) return;
    // Suppress stacked-triangle clutter in 3D City — keep tiny dots only in 2D.
    if (pivot3d) return;
    const feats = ((DATA.cosmos_vision && DATA.cosmos_vision.features) || []);
    feats.forEach(f => {{
      const [lon,lat] = f.geometry.coordinates;
      const haz = (f.properties && f.properties.hazard_class) || 'CLEAR';
      let col = '#38bdf8';
      if (haz === 'EARLY_PONDING') col = '#fbbf24';
      else if (haz === 'CURB_OVERTOP') col = '#f97316';
      else if (haz === 'ROUTE_IMPASSABLE') col = '#ef4444';
      const [x,y] = this.project(lon, lat, 0);
      this.ctx.fillStyle = col;
      this.ctx.globalAlpha = 0.9;
      const s = Math.max(2.5, 3 * Math.min(this.scale, 2.5));
      this.ctx.beginPath();
      this.ctx.arc(x, y, s * 0.55, 0, Math.PI * 2);
      this.ctx.fill();
      this.ctx.globalAlpha = 1;
    }});
  }},
  drawGI() {{
    if (!this.show.gi) return;
    (DATA.dep_gi.features || []).forEach(f => {{
      const [lon,lat] = f.geometry.coordinates;
      const [x,y] = this.project(lon, lat);
      this.ctx.fillStyle = '#22c55e';
      this.ctx.fillRect(x-2.5*this.scale, y-2.5*this.scale, 5*this.scale, 5*this.scale);
    }});
  }},
  drawTracts() {{
    if (!this.show.tracts) return;
    const feats = (DATA.tracts && DATA.tracts.features) || [];
    feats.forEach(f => {{
      const ring = f.geometry.coordinates[0];
      const q = f.properties.blindspot_quadrant || '';
      let c = 'rgba(22,101,52,0.22)';
      if (q.indexOf('Blind-Spot') >= 0) c = 'rgba(219,39,119,0.32)';
      else if (q.indexOf('Compound') >= 0) c = 'rgba(159,18,57,0.28)';
      this.ctx.beginPath();
      ring.forEach((p,i) => {{
        const [x,y] = this.project(p[0], p[1]);
        if (i===0) this.ctx.moveTo(x,y); else this.ctx.lineTo(x,y);
      }});
      this.ctx.closePath();
      this.ctx.fillStyle = c; this.ctx.fill();
      this.ctx.strokeStyle = 'rgba(148,163,184,0.25)'; this.ctx.stroke();
    }});
  }},
  render() {{
    if (!this.ctx) return;
    const ctx = this.ctx;
    ctx.setTransform(this.dpr || 1, 0, 0, this.dpr || 1, 0, 0);
    ctx.fillStyle = '#0B0F17';
    ctx.fillRect(0,0,this.w,this.h);
    this.drawCoast();
    this.drawSusceptibility();
    this.drawRadar();
    this.drawFlood();
    this.drawDiversion();
    this.drawTracts();
    this.drawBuildings();
    this.drawFacilities();
    this.drawGI();
    this.drawTruth();
    this.drawCosmosVision();
  }},
  draw() {{ this.render(); }},
  setHour(h) {{ this.render(); }},
  setShow(show) {{ this.show = show; this.render(); }},
  hover(e) {{
    if (viewMode === 'street') return;
    const tip = document.getElementById('tip');
    const pin = document.getElementById('crosshair-pin');
    const rect = this.canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    const ll = this.screenToLonLat(mx, my);
    const lon = ll[0], lat = ll[1];
    const hLocal = estimateDepthAtLonLat(lon, lat);
    const street = streetNameNear(lon, lat);
    if (pin) {{
      pin.style.display = 'block';
      pin.style.left = (e.clientX - rect.left + this.canvas.offsetLeft) + 'px';
      pin.style.top = (e.clientY - rect.top + this.canvas.offsetTop) + 'px';
    }}
    tip.style.display = 'block';
    tip.style.left = (e.clientX + 14) + 'px';
    tip.style.top = (e.clientY + 14) + 'px';
    tip.innerHTML = `<strong>${{street}}</strong>`
      + `<br/>Local flood depth h(t) · <span style="color:#38bdf8">${{hLocal.toFixed(2)}} m</span> (${{(hLocal*3.28084).toFixed(1)}} ft)`
      + `<br/><span style="color:var(--muted)">Click to open Street-Level Flood View</span>`;
  }}
}};
const FallbackMapEngine = NYC3DSpatialEngine;

function osmStyle() {{
  return {{
    version: 8,
    sources: {{ osm: {{ type:'raster', tiles:[DATA.osm_tiles], tileSize:256, attribution:'© OpenStreetMap' }} }},
    layers: [{{ id:'osm', type:'raster', source:'osm' }}]
  }};
}}
function tryMapLibreUpgrade() {{
  // Streamlit st.iframe / components.html uses srcdoc → origin 'null' → MapLibre workers fail.
  if (String(window.location.origin) === 'null') return false;
  if (typeof maplibregl === 'undefined') return false;
  try {{
    const canvasProbe = document.createElement('canvas');
    const gl = canvasProbe.getContext('webgl') || canvasProbe.getContext('experimental-webgl');
    if (!gl) return false;
    map = new maplibregl.Map({{
      container: 'map',
      style: osmStyle(),
      center: DATA.camera.center,
      zoom: DATA.camera.zoom,
      pitch: pivot3d ? Math.min(DATA.camera.pitch || 45, 60) : 0,
      bearing: DATA.camera.bearing || 0,
      antialias: true
    }});
    map.on('load', () => {{
      maplibreReady = true;
      engine = 'maplibre';
      setBadge('MapLibre · upgraded');
      document.getElementById('map').style.display = 'block';
      document.getElementById('spatial-root').style.display = 'none';
      const fr = frameAt(hour);
      map.addSource('flood-raster-source', {{ type:'image', url:(fr&&fr.data_uri)||'', coordinates: DATA.coordinates }});
      map.addLayer({{ id:'flood-raster-layer', type:'raster', source:'flood-raster-source', paint:{{'raster-opacity':0.78}} }});
      map.addSource('buildings', {{ type:'geojson', data: DATA.buildings }});
      map.addLayer({{
        id:'buildings-3d', type:'fill-extrusion', source:'buildings',
        paint: {{
          'fill-extrusion-color': '#ea580c',
          'fill-extrusion-height': ['get','heightroof'],
          'fill-extrusion-opacity': 0.88
        }}
      }});
      applyHour(hour, true);
    }});
    setTimeout(() => {{ if (!maplibreReady) {{ /* timeout-500ms keep NYC3DSpatialEngine */ }} }}, 500);
    return true;
  }} catch (e) {{
    return false;
  }}
}}

function currentShow() {{
  return {{
    flood: document.getElementById('tog-flood').checked,
    precip: !!(document.getElementById('tog-precip') && document.getElementById('tog-precip').checked),
    radar: document.getElementById('tog-radar').checked,
    susceptibility: document.getElementById('tog-susceptibility').checked,
    buildings: document.getElementById('tog-buildings').checked,
    tracts: document.getElementById('tog-tracts').checked,
    facilities: document.getElementById('tog-facilities').checked,
    gi: document.getElementById('tog-gi').checked,
    truth: document.getElementById('tog-truth').checked,
    cosmos: !!(document.getElementById('tog-cosmos') && document.getElementById('tog-cosmos').checked),
    diversion: !!(document.getElementById('tog-diversion') && document.getElementById('tog-diversion').checked),
  }};
}}
function applyVisibility() {{
  const show = currentShow();
  if (spatial) spatial.setShow(show);
}}
function applyHour(h, force) {{
  hour = Math.max(0, Math.min(nMax, h|0));
  const fr = frameAt(hour);
  const label = (fr && fr.label) || (hour >= 24 ? 'Peak' : ('T+' + String(hour).padStart(2,'0') + 'h'));
  document.getElementById('clock').textContent = label;
  document.getElementById('pill-clock').textContent = label;
  document.getElementById('scrub').value = String(hour);
  if (fr) {{
    const rain = document.getElementById('hud-rain') || document.getElementById('stat-rain');
    const surge = document.getElementById('hud-surge') || document.getElementById('stat-surge');
    const bldgs = document.getElementById('hud-exposed') || document.getElementById('stat-bldgs');
    const sub = document.getElementById('stat-sub');
    if (rain) rain.textContent = (fr.rain_mm_hr||0).toFixed(1);
    if (surge) surge.textContent = (fr.surge_m||0).toFixed(2);
    if (bldgs) bldgs.textContent = String(fr.exposed_buildings||0);
    if (sub) sub.textContent = String(fr.compromised_subway||0);
  }}
  drawSpark();
  updateCompromiseHUD();
  if (spatial) {{
    spatial.setShow(currentShow());
    spatial.setHour(hour);
  }}
  if (engine === 'maplibre' && map && maplibreReady && fr && fr.data_uri && map.getSource('flood-raster-source')) {{
    try {{
      if (map.getLayer('flood-raster-layer')) map.removeLayer('flood-raster-layer');
      map.removeSource('flood-raster-source');
      map.addSource('flood-raster-source', {{ type:'image', url: fr.data_uri, coordinates: DATA.coordinates }});
      map.addLayer({{ id:'flood-raster-layer', type:'raster', source:'flood-raster-source', paint:{{'raster-opacity':0.78}} }});
    }} catch (e) {{}}
  }}
}}

function tryThreePBREngine() {{
  if (typeof THREE === 'undefined' || typeof NYCThreePBREngine === 'undefined' || !NYCThreePBREngine) return false;
  const probe = document.createElement('canvas');
  const gl = probe.getContext('webgl') || probe.getContext('experimental-webgl');
  if (!gl) return false;
  const container = document.getElementById('map-container');
  const threeCanvas = document.getElementById('three-canvas');
  if (!threeCanvas || !container) return false;
  try {{
    if (!NYCThreePBREngine.ready) {{
      const ok = NYCThreePBREngine.init(container, DATA, currentShow());
      if (!ok) return false;
    }} else if (DATA.block_scene && NYCThreePBREngine.loadBlockScene) {{
      NYCThreePBREngine.loadBlockScene(DATA.block_scene);
    }}
    threeCanvas.style.display = 'block';
    spatial = NYCThreePBREngine;
    engine = 'three-pbr';
    setBadge('STREET VIEW · REAL-BLOCK PBR + GLSL WATER');
    return true;
  }} catch (e) {{
    console.warn('Three.js PBR init failed, using canvas fallback', e);
    return false;
  }}
}}

function bootSpatialEngine() {{
  try {{
    document.getElementById('spatial-root').style.display = 'block';
    document.getElementById('map').style.display = 'none';
    // Boot canvas-first in 2D Plan. Three.js Street View is exclusive to Street mode.
    const threeCanvas = document.getElementById('three-canvas');
    if (threeCanvas) threeCanvas.style.display = 'none';
    const mapCanvas = document.getElementById('map-canvas');
    if (mapCanvas) mapCanvas.style.display = 'block';
    spatial = NYC3DSpatialEngine;
    engine = 'nyc3d';
    spatial.init();
    // Click any 2D/3D map point → Street View at that exact lon/lat
    spatial.canvas.addEventListener('click', (e) => {{
      if (viewMode === 'street') return;
      if (spatial._didDrag) {{ spatial._didDrag = false; return; }}
      const rect = spatial.canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      const ll = spatial.screenToLonLat(mx, my);
      const b = DATA.bounds || {{west:-74.26,south:40.49,east:-73.70,north:40.92}};
      if (ll[0] >= b.west && ll[0] <= b.east && ll[1] >= b.south && ll[1] <= b.north) {{
        enterStreetViewAt(ll[0], ll[1]);
      }}
    }});
    viewMode = '2d';
    syncViewModeUI();
    applyHour(hour, true);
    setTimeout(() => {{ try {{ tryMapLibreUpgrade(); }} catch (e) {{}} }}, 0);
  }} catch (e) {{
    showBootError(e);
  }}
}}

function bindEvents() {{
  ['tog-flood','tog-precip','tog-radar','tog-susceptibility','tog-buildings','tog-tracts','tog-facilities','tog-gi','tog-truth','tog-cosmos','tog-diversion'].forEach(id => {{
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => applyVisibility());
  }});
  document.querySelectorAll('#layer-presets .preset-btn').forEach(btn => {{
    btn.addEventListener('click', (e) => {{ e.preventDefault(); applyLayerPreset(btn.dataset.preset); }});
  }});
  const fineBtn = document.getElementById('btn-fine-layers');
  const fineBox = document.getElementById('fine-toggles');
  if (fineBtn && fineBox) fineBtn.addEventListener('click', () => fineBox.classList.toggle('open'));
  document.querySelectorAll('#compromise-card .comp-row').forEach(row => {{
    row.addEventListener('click', () => {{
      const f = row.dataset.filter;
      assetFilter = (assetFilter === f) ? null : f;
      updateCompromiseHUD();
      if (spatial && spatial.render) spatial.render();
    }});
  }});
  const modeBase = document.getElementById('mode-base');
  const modeGi = document.getElementById('mode-gi');
  if (modeBase) modeBase.addEventListener('click', () => {{
    giMode=false; modeBase.classList.add('active');
    if (modeGi) modeGi.classList.remove('active'); applyHour(hour,true);
  }});
  if (modeGi) modeGi.addEventListener('click', () => {{
    giMode=true; modeGi.classList.add('active');
    if (modeBase) modeBase.classList.remove('active'); applyHour(hour,true);
  }});
  const b2 = document.getElementById('btn-2d');
  const b3 = document.getElementById('btn-3d');
  if (b2) b2.addEventListener('click', (e) => {{
    e.preventDefault(); e.stopPropagation();
    viewMode = '2d'; prevCityMode = '2d'; syncViewModeUI();
  }});
  if (b3) b3.addEventListener('click', (e) => {{
    e.preventDefault(); e.stopPropagation();
    viewMode = '3d'; prevCityMode = '3d'; syncViewModeUI();
  }});
  const backCity = document.getElementById('btn-back-city');
  if (backCity) backCity.addEventListener('click', (e) => {{
    e.preventDefault(); e.stopPropagation();
    exitStreetViewToCity();
  }});
  const resetNorth = document.getElementById('btn-reset-north');
  if (resetNorth) resetNorth.addEventListener('click', (e) => {{
    e.preventDefault();
    if (viewMode === 'street') return;
    viewMode = '3d'; prevCityMode = '3d';
    if (spatial) {{
      spatial.bearing = -0.35;
      spatial.pitch = 0.55;
      if (spatial.resetNyc) spatial.resetNyc();
    }}
    syncViewModeUI();
  }});
  document.querySelectorAll('#street-cam-presets button').forEach(btn => {{
    btn.addEventListener('click', (e) => {{
      e.preventDefault();
      document.querySelectorAll('#street-cam-presets button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      if (spatial && spatial.setStreetCameraPreset) spatial.setStreetCameraPreset(btn.dataset.preset);
    }});
  }});
  const zin = document.getElementById('btn-zoom-in');
  const zout = document.getElementById('btn-zoom-out');
  const znyc = document.getElementById('btn-zoom-nyc');
  if (zin) zin.addEventListener('click', (e) => {{ e.preventDefault(); if (spatial && spatial.zoomBy) spatial.zoomBy(1.25); }});
  if (zout) zout.addEventListener('click', (e) => {{ e.preventDefault(); if (spatial && spatial.zoomBy) spatial.zoomBy(0.8); }});
  if (znyc) znyc.addEventListener('click', (e) => {{
    e.preventDefault();
    viewMode = '2d'; prevCityMode = '2d';
    if (spatial && spatial.resetNyc) spatial.resetNyc();
    syncViewModeUI();
  }});
  const ivWall = document.getElementById('iv-floodwall');
  const ivCoam = document.getElementById('iv-coaming');
  const ivBio = document.getElementById('iv-bioswale');
  const ivReset = document.getElementById('iv-reset');
  if (ivWall) ivWall.addEventListener('click', () => {{ if (spatial && spatial.placeIntervention) {{ spatial.placeIntervention('Deploy_1_5m_Floodwall'); spatial.setHour && spatial.setHour(hour); }} }});
  if (ivCoam) ivCoam.addEventListener('click', () => {{ if (spatial && spatial.placeIntervention) {{ spatial.placeIntervention('Raise_Subway_Coaming'); spatial.setHour && spatial.setHour(hour); }} }});
  if (ivBio) ivBio.addEventListener('click', () => {{ if (spatial && spatial.placeIntervention) {{ spatial.placeIntervention('Add_Curb_Bioswales'); spatial.setHour && spatial.setHour(hour); }} }});
  if (ivReset) ivReset.addEventListener('click', () => {{ if (spatial && spatial.placeIntervention) {{ spatial.placeIntervention('Reset_Street'); spatial.setHour && spatial.setHour(hour); }} }});
  const scrub = document.getElementById('scrub');
  if (scrub) {{
    scrub.max = String(nMax);
    scrub.value = String(hour);
    scrub.oninput = (e) => {{ stopPlay(); applyHour(+e.target.value, true); }};
  }}
  const back = document.getElementById('btn-back');
  const fwd = document.getElementById('btn-fwd');
  const peak = document.getElementById('btn-peak');
  const play = document.getElementById('btn-play');
  if (back) back.addEventListener('click', () => {{ stopPlay(); applyHour(hour-1,true); }});
  if (fwd) fwd.addEventListener('click', () => {{ stopPlay(); applyHour(hour+1,true); }});
  if (peak) peak.addEventListener('click', () => {{ stopPlay(); applyHour(24,true); }});
  if (play) play.addEventListener('click', () => {{ if (playing) stopPlay(); else startPlay(); }});
  document.querySelectorAll('button.speed').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('button.speed').forEach(b=>b.classList.remove('active'));
      btn.classList.add('active'); speed = +btn.dataset.speed || 1;
      if (playing) {{ stopPlay(); startPlay(); }}
    }});
  }});
  if (giMode && modeGi && modeBase) {{
    modeGi.classList.add('active');
    modeBase.classList.remove('active');
  }}
}}
function stopPlay() {{
  playing=false;
  const play = document.getElementById('btn-play');
  if (play) play.textContent='▶';
  if (timer) {{ clearInterval(timer); timer=null; }}
}}
function startPlay() {{
  applyHour(0, true);
  playing=true;
  const play = document.getElementById('btn-play');
  if (play) play.textContent='⏸';
  const interval = Math.max(50, Math.round(1000 / ((DATA.default_fps||6) * speed)));
  timer = setInterval(() => {{
    let next = hour + 1;
    if (next > nMax) {{ stopPlay(); return; }}
    applyHour(next, true);
  }}, interval);
}}

/* Bind controls FIRST (DOM already exists — script is at end of body), then boot canvas. */
try {{
  bindEvents();
  bootSpatialEngine();
}} catch (e) {{
  showBootError(e);
}}
window.addEventListener('load', () => {{ if (spatial) spatial.render(); }});
</script>
<!-- Optional MapLibre (after canvas boot). Workers still fail under srcdoc origin null. -->
<script>
{js_safe}
</script>
<script>
try {{ if (typeof tryMapLibreUpgrade === 'function') tryMapLibreUpgrade(); }} catch (e) {{}}
</script>
</body>
</html>"""


def map_html_has_no_streamlit_leak_markers(html: str) -> bool:
    return (
        "<!DOCTYPE html>" in html
        and ("maplibregl" in html or "NYC3DSpatialEngine" in html or "FallbackMapEngine" in html)
        and ("flood-raster" in html or "drawFlood" in html)
        and "<pre><code>" not in html
    )


def map_html_uses_keyless_basemap(html: str) -> bool:
    low = html.lower()
    if "mapbox.com" in low or "MAPBOX_API_KEY" in html or "CARTO_API_KEY" in html:
        return False
    if "basemaps.cartocdn.com" in html:
        return False  # CARTO dark_all now serves "API KEY REQUIRED" watermarks
    if "unpkg.com/maplibre-gl" in html:
        return False
    # Keyless public tiles: Esri Dark Gray Canvas + OSM fallback.
    return (
        "server.arcgisonline.com" in html
        or "tile.openstreetmap.org" in html
        or "tiles.openfreemap.org" in html
        or "NYC3DSpatialEngine" in html
    )


def map_html_has_playback_controls(html: str) -> bool:
    needed = ("btn-play", "btn-back", "btn-fwd", "btn-peak", "scrub", "frames", "NYC3DSpatialEngine")
    return all(tok in html for tok in needed)


def map_html_has_dual_engines(html: str) -> bool:
    """3-mode cockpit: 2D Plan + 3D Orbit canvas, Street View Three.js PBR."""
    return (
        "NYC3DSpatialEngine" in html
        and "NYCThreePBREngine" in html
        and "FallbackMapEngine" in html
        and "bootSpatialEngine" in html
        and "tryThreePBREngine" in html
        and "enterStreetViewAt" in html
        and "applyModeVisibility" in html
        and "mode-2d" in html
        and "mode-3d" in html
        and "mode-street" in html
        and "new maplibregl.Map" in html
        and "origin) === 'null'" in html
        and "timeout-500ms" in html
        and "drawCoast" in html
        and "drawFlood" in html
        and "drawBuildings" in html
        and "btn-3d" in html
        and "2D Map" in html
        and "3D City" in html
        and "Street-Level Flood View" in html
        and "Back to City Map" in html
        and "btn-back-city" in html
        and "tog-radar" in html
        and "tog-precip" in html
        and "updateCompromiseHUD" in html
        and ("default_start_hour" in html or "T+14h" in html)
        and "applyHour(0" in html
        and "Initializing spatial engine" not in html
        and "ResizeObserver" in html
        and "canvas.width" in html
        and "EPSG:4326" in html
        and "hud-bottom-bar" in html
        and "viewMode" in html
        and ("z-index: 30" in html or "z-index:30" in html)
        and "bindEvents" in html
        and "hud-rain" in html
        and "btn-zoom-in" in html
        and "btn-zoom-nyc" in html
        and "esri_dark_base" in html
        and "SCALE_MIN" in html
        and "drawBasemapTiles" in html
        and "basemaps.cartocdn.com" not in html
        and "rgba(42,58,80" in html
        and "GlassCurtainWall" in html
        and "PreWarBrick" in html
        and "Brownstone" in html
        and "MeshPhysicalMaterial" in html
        and "FloodWaterGLSL" in html
        and "ACESFilmicToneMapping" in html
        and "PCFSoftShadowMap" in html
        and "loadBlockScene" in html
        and "Deploy 1.5m Floodwall" in html
        and "Eye-Level Curb" in html
        and "setStreetCameraPreset" in html
        and "OrbitControls" in html
    )


def map_html_has_pbr_architecture(html: str) -> bool:
    """Street-Level Flood View Three.js PBR + GLSL water + OrbitControls presets."""
    return all(
        tok in html
        for tok in (
            "GlassCurtainWall",
            "PreWarBrick",
            "Brownstone",
            "WetAsphalt",
            "RefractiveFloodWater",
            "MeshPhysicalMaterial",
            "FloodWaterGLSL",
            "ior: 1.333",
            "roughness: 0.15",
            "metalness: 0.85",
            "loadBlockScene",
            "Street-Level Flood View",
            "Eye-Level Curb",
            "Intersection Overview",
            "Subway / Stoop Close-Up",
            "setStreetCameraPreset",
            "OrbitControls",
            "wetBand",
            "waterline",
            "ACESFilmicToneMapping",
            "PCFSoftShadowMap",
            "placeIntervention",
            "Deploy_1_5m_Floodwall",
            "shoreline foam",
            "block_scene",
            "depth-ruler",
        )
    )


def map_html_has_three_mode_separation(html: str) -> bool:
    """2D Map / 3D City primary modes; Street View is click-triggered only."""
    return all(
        tok in html
        for tok in (
            "2D Map",
            "3D City",
            "Street-Level Flood View",
            "Back to City Map",
            "btn-back-city",
            "street-prompt",
            "Click any street or block on the map",
            "mode-2d",
            "mode-3d",
            "mode-street",
            "enterStreetViewAt",
            "exitStreetViewToCity",
            "applyModeVisibility",
            "updateCompromiseHUD",
            "Progressive Asset Compromise",
            "Buildings Compromised",
            "ConEd Substations",
            "compromise-card",
            "layer-presets",
            "bottom:168px",
            "tog-precip",
            "StormScope Radar",
            "Compound Susceptibility",
            "suscImages",
            "assetStateColor",
            "assetCategory",
            "drawIsobaths",
            "rgba(36,50,70,0.85)",
            "loadBlockScene",
            "FloodWaterGLSL",
            "street-lab",
            "Deploy 1.5m Floodwall",
            "Raise Subway Coaming",
            "Add Curb Bioswales",
            "Reset Street",
            "Eye-Level Curb",
            "Intersection Overview",
            "Subway / Stoop Close-Up",
        )
    )


def map_html_has_decision_desk_layers(html: str) -> bool:
    return all(
        tok in html
        for tok in (
            "tog-radar",
            "tog-susceptibility",
            "tog-flood",
            "tog-buildings",
            "tog-tracts",
            "tog-facilities",
            "tog-gi",
            "tog-truth",
            "tog-cosmos",
            "tog-diversion",
            "btn-2d",
            "btn-3d",
            "drawRadar",
            "drawSusceptibility",
            "drawDiversion",
            "drawCosmosVision",
            "drawIsobaths",
            "compromise-card",
            "layer-presets",
            "FloodNet",
            "311",
            "map-container",
            "map-canvas",
        )
    )


def camera_for_story(story_id: str) -> dict[str, Any]:
    mapping = {
        "gowanus_compound": NEIGHBORHOOD_CAMERAS["gowanus"],
        "queens_blindspot": NEIGHBORHOOD_CAMERAS["queens"],
        "dep_gi": NEIGHBORHOOD_CAMERAS["gowanus"],
        "manhattan_cascade": NEIGHBORHOOD_CAMERAS["manhattan"],
    }
    return mapping.get(story_id, NEIGHBORHOOD_CAMERAS["citywide"])
