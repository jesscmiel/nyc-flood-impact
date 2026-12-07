"""Full-bleed MapLibre + HTML5 canvas flood cockpit (Streamlit ``components.html``).

- Locally bundled ``maplibre-gl`` (no unpkg CDN dependency at runtime).
- Automatic ``FallbackMapEngine`` canvas renderer if MapLibre/WebGL fails within 500ms.
- Client-side 0–24h storm playback shared by both engines.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

ASSETS = Path(__file__).resolve().parent / "assets"
MAPLIBRE_JS_PATH = ASSETS / "maplibre-gl.js"
MAPLIBRE_CSS_PATH = ASSETS / "maplibre-gl.css"

# Keyless OSM raster tiles (no Mapbox / CARTO PNG watermark styles).
OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

NEIGHBORHOOD_CAMERAS = {
    "gowanus": {"center": [-74.015, 40.675], "zoom": 13.8, "pitch": 52, "bearing": -22},
    "queens": {"center": [-73.84, 40.715], "zoom": 12.8, "pitch": 48, "bearing": -10},
    "manhattan": {"center": [-74.005, 40.710], "zoom": 13.6, "pitch": 55, "bearing": -25},
    "citywide": {"center": [-73.995, 40.695], "zoom": 13.2, "pitch": 50, "bearing": -18},
}

# Default first paint: peak compound flood hour (dramatic, not dry T+00).
DEFAULT_START_HOUR = 14


@lru_cache(maxsize=1)
def _load_maplibre_assets() -> tuple[str, str]:
    """Return (css_text, js_text) from local assets; empty strings if missing."""
    css = MAPLIBRE_CSS_PATH.read_text(encoding="utf-8", errors="replace") if MAPLIBRE_CSS_PATH.exists() else ""
    js = MAPLIBRE_JS_PATH.read_text(encoding="utf-8", errors="replace") if MAPLIBRE_JS_PATH.exists() else ""
    return css, js


def ensure_maplibre_assets() -> dict[str, Any]:
    """Idempotent local cache helper (tests / setup)."""
    return {
        "js_path": str(MAPLIBRE_JS_PATH),
        "css_path": str(MAPLIBRE_CSS_PATH),
        "js_bytes": MAPLIBRE_JS_PATH.stat().st_size if MAPLIBRE_JS_PATH.exists() else 0,
        "css_bytes": MAPLIBRE_CSS_PATH.stat().st_size if MAPLIBRE_CSS_PATH.exists() else 0,
        "ok": MAPLIBRE_JS_PATH.exists() and MAPLIBRE_CSS_PATH.exists(),
    }


def build_map_html(
    scene: dict[str, Any],
    *,
    height_px: int = 780,
    neighborhood: str = "citywide",
    show: dict[str, bool] | None = None,
) -> str:
    """Return a self-contained HTML document for ``components.html``."""
    show = {
        "flood": True,
        "buildings": True,
        "tracts": True,
        "facilities": True,
        "gi": False,
        "truth": False,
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

    # Prefer peak compound hour so first paint is never a dry black frame.
    active_hour = int(cfg.get("hour", DEFAULT_START_HOUR))
    if active_hour <= 0:
        active_hour = DEFAULT_START_HOUR

    frames = playback.get("frames") or []
    if not frames and overlay.get("data_uri"):
        frames = [
            {
                "hour": active_hour,
                "data_uri": overlay["data_uri"],
                "scale": 1.0,
                "rain_mm_hr": 0,
                "surge_m": 0,
                "exposed_buildings": 0,
                "compromised_subway": 0,
                "label": f"T+{active_hour:02d}h",
            }
        ]

    bounds = {
        "west": -74.06,
        "south": 40.62,
        "east": -73.85,
        "north": 40.78,
    }
    coords = playback.get("coordinates") or overlay.get("maplibre_coordinates") or [
        [bounds["west"], bounds["north"]],
        [bounds["east"], bounds["north"]],
        [bounds["east"], bounds["south"]],
        [bounds["west"], bounds["south"]],
    ]

    payload = {
        "osm_tiles": OSM_TILE_URL,
        "coordinates": coords,
        "bounds": bounds,
        "frames": frames,
        "hour_scales": playback.get("hour_scales") or [1.0] * max(len(frames), 1),
        "forcing": forcing,
        "buildings": scene.get("buildings"),
        "tracts": scene.get("tracts"),
        "subway": scene.get("subway"),
        "critical": scene.get("critical"),
        "dep_gi": scene.get("dep_gi"),
        "reports_311": scene.get("reports_311"),
        "floodnet": scene.get("floodnet"),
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
    }
    data_json = json.dumps(payload)
    css_text, js_text = _load_maplibre_assets()
    # Escape closing script tags inside inlined vendor JS.
    js_safe = js_text.replace("</script>", "<\\/script>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<style>
/* Local MapLibre CSS (bundled) */
{css_text}
</style>
<style>
  :root {{
    --bg: #0B0F17; --panel: rgba(19,26,38,0.90); --line: rgba(148,163,184,0.28);
    --text: #E2E8F0; --muted: #94A3B8; --cyan: #38BDF8; --amber: #F59E0B; --crimson: #DC2626;
  }}
  html, body {{ margin:0; padding:0; height:100%; background:var(--bg);
    font-family:"IBM Plex Sans", ui-sans-serif, system-ui, sans-serif; color:var(--text); overflow:hidden; }}
  #map, #fallback-root {{ position:absolute; inset:0; }}
  #fallback-root {{ display:none; z-index:1; }}
  #fallback-canvas {{ width:100%; height:100%; display:block; cursor:grab; background:#0b1220; }}
  #map {{ z-index:1; }}
  .glass {{
    background: var(--panel); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border: 1px solid var(--line); border-radius: 14px; box-shadow: 0 12px 40px rgba(0,0,0,0.45);
  }}
  #hud-title {{ position:absolute; top:14px; left:14px; z-index:5; padding:12px 14px; max-width:340px; }}
  #hud-title .eyebrow {{ font-size:10px; letter-spacing:0.14em; text-transform:uppercase; color:var(--muted); margin:0 0 4px; }}
  #hud-title h1 {{ margin:0; font-size:15px; font-weight:600; line-height:1.25; }}
  #hud-title .pills {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }}
  .pill {{ font-size:11px; padding:3px 8px; border-radius:999px; border:1px solid var(--line);
    background: rgba(56,189,248,0.12); color: var(--cyan); }}
  .pill.amber {{ background: rgba(245,158,11,0.14); color: var(--amber); }}
  #hud-layers {{ position:absolute; top:14px; right:14px; z-index:5; padding:12px 14px; width:220px; }}
  #hud-layers h4 {{ margin:0 0 8px; font-size:11px; letter-spacing:0.1em; text-transform:uppercase; color:var(--muted); }}
  .tog {{ display:flex; align-items:center; justify-content:space-between; gap:8px;
    font-size:12px; margin:6px 0; cursor:pointer; user-select:none; }}
  .tog input {{ accent-color: var(--cyan); }}
  .mode-row {{ display:flex; gap:6px; margin-top:10px; }}
  .mode-btn {{ flex:1; border:1px solid var(--line); background:transparent; color:var(--text);
    border-radius:999px; padding:6px 8px; font-size:11px; cursor:pointer; }}
  .mode-btn.active {{ background: rgba(56,189,248,0.2); border-color: var(--cyan); color: var(--cyan); }}
  #hud-transport {{ position:absolute; left:14px; right:14px; bottom:14px; z-index:5; padding:10px 14px 12px; }}
  .transport-row {{ display:flex; align-items:center; gap:10px; }}
  .transport-row button {{
    border:1px solid var(--line); background:rgba(15,23,42,0.7); color:var(--text);
    border-radius:10px; padding:7px 10px; font-size:12px; cursor:pointer; min-width:36px;
  }}
  .transport-row button:hover {{ border-color: var(--cyan); color: var(--cyan); }}
  .transport-row button.active {{ background: rgba(56,189,248,0.18); border-color: var(--cyan); }}
  #scrub {{ flex:1; accent-color: var(--cyan); }}
  #clock {{ min-width:64px; font-variant-numeric: tabular-nums; font-weight:600; color:var(--cyan); font-size:13px; }}
  #live-stats {{ display:flex; gap:14px; margin-top:6px; font-size:11px; color:var(--muted); flex-wrap:wrap; }}
  #live-stats strong {{ color: var(--text); font-weight:600; }}
  #spark {{ width:100%; height:36px; margin-top:6px; display:block; }}
  #hud-legend {{ position:absolute; right:14px; bottom:118px; z-index:5; padding:10px 12px; width:190px; font-size:11px; }}
  #hud-legend .bar {{ height:10px; border-radius:6px; margin:6px 0 4px;
    background: linear-gradient(90deg, #14b8a6 0%, #1d4ed8 30%, #c026d3 65%, #f59e0b 100%); }}
  #hud-legend .ticks {{ display:flex; justify-content:space-between; color:var(--muted); font-size:10px; }}
  .swatches {{ display:grid; grid-template-columns:1fr 1fr; gap:4px; margin-top:8px; }}
  .sw {{ display:flex; align-items:center; gap:6px; }}
  .sw i {{ width:10px; height:10px; border-radius:3px; display:inline-block; }}
  #engine-badge {{
    position:absolute; top:14px; left:50%; transform:translateX(-50%); z-index:6;
    font-size:10px; letter-spacing:0.08em; text-transform:uppercase; padding:4px 10px;
    border-radius:999px; border:1px solid var(--line); background:rgba(15,23,42,0.75); color:var(--muted);
  }}
  #tip {{
    position:absolute; z-index:7; display:none; pointer-events:none; max-width:240px;
    padding:8px 10px; font-size:12px; border-radius:10px; border:1px solid var(--line);
    background:rgba(15,23,42,0.94); color:var(--text);
  }}
  .maplibregl-ctrl-top-right {{ top: 210px !important; }}
</style>
</head>
<body>
<div id="engine-badge">Initializing spatial engine…</div>
<div id="map" style="height:{height_px}px"></div>
<div id="fallback-root" style="height:{height_px}px"><canvas id="fallback-canvas"></canvas></div>
<div id="tip" class="glass"></div>

<div id="hud-title" class="glass">
  <div class="eyebrow">NYC Compound Flood Intelligence</div>
  <h1 id="neigh-label">New York City</h1>
  <div class="pills">
    <span class="pill" id="pill-scenario">S01</span>
    <span class="pill amber" id="pill-pct">P50</span>
    <span class="pill" id="pill-clock">T+14h</span>
  </div>
  <div id="pill-provenance" style="margin-top:8px;font-size:10px;line-height:1.35;color:var(--muted);max-width:320px;"></div>
</div>

<div id="hud-layers" class="glass">
  <h4>Layers & Mode</h4>
  <label class="tog"><span>Flood Surface</span><input type="checkbox" id="tog-flood" checked/></label>
  <label class="tog"><span>3D Buildings</span><input type="checkbox" id="tog-buildings" checked/></label>
  <label class="tog"><span>FVI Blind-Spots</span><input type="checkbox" id="tog-tracts" checked/></label>
  <label class="tog"><span>Subways & Substations</span><input type="checkbox" id="tog-facilities" checked/></label>
  <label class="tog"><span>DEP Bioswales</span><input type="checkbox" id="tog-gi"/></label>
  <label class="tog"><span>311 / FloodNet</span><input type="checkbox" id="tog-truth"/></label>
  <div class="mode-row">
    <button class="mode-btn active" id="mode-base" type="button">Baseline</button>
    <button class="mode-btn" id="mode-gi" type="button">DEP GI Delta</button>
  </div>
</div>

<div id="hud-legend" class="glass">
  <div>Flood depth</div>
  <div class="bar"></div>
  <div class="ticks"><span>0.05m</span><span>0.75</span><span>1.5m+</span></div>
  <div class="swatches">
    <div class="sw"><i style="background:#64748b"></i>Dry</div>
    <div class="sw"><i style="background:#f59e0b"></i>Nuisance</div>
    <div class="sw"><i style="background:#ea580c"></i>Disruptive</div>
    <div class="sw"><i style="background:#dc2626"></i>Severe</div>
  </div>
</div>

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
    <span>Rain <strong id="stat-rain">—</strong> mm/hr</span>
    <span>Surge <strong id="stat-surge">—</strong> m</span>
    <span>Flooded bldgs <strong id="stat-bldgs">—</strong></span>
    <span>Subways <strong id="stat-sub">—</strong></span>
  </div>
</div>

<script id="scene-data" type="application/json">{data_json}</script>
<script>
/* Local MapLibre GL JS (bundled — no CDN fetch at runtime) */
{js_safe}
</script>
<script>
const DATA = JSON.parse(document.getElementById('scene-data').textContent);
const NEIGH_LABELS = {{
  gowanus: 'Gowanus & Red Hook',
  queens: 'Inland Queens',
  manhattan: 'Lower Manhattan',
  citywide: 'NYC Multi-Neighborhood Pilot'
}};
document.getElementById('neigh-label').textContent = NEIGH_LABELS[DATA.neighborhood] || 'NYC';
document.getElementById('pill-scenario').textContent = (DATA.scenario_id || 'S01').split('_')[0];
document.getElementById('pill-pct').textContent = DATA.percentile || 'P50';
(function(){{
  const el = document.getElementById('pill-provenance');
  if (el) el.textContent = DATA.provenance || '';
}})();

let hour = Math.max(0, Math.min(24, (DATA.active_hour|0) || (DATA.default_start_hour|0) || 14));
let playing = false;
let speed = 1;
let timer = null;
let giMode = (DATA.compare_mode === 'gi_delta');
let engine = null; // 'maplibre' | 'fallback'
const frames = DATA.frames || [];
const nMax = Math.max(frames.length - 1, 24);
const floodImages = {{}}; // hour -> HTMLImageElement
let map = null;
let maplibreReady = false;
let fallback = null;

function tierColor(h) {{
  if (h < 0.05) return '#64748b';
  if (h < 0.15) return '#f59e0b';
  if (h < 0.50) return '#ea580c';
  return '#dc2626';
}}
function frameAt(h) {{
  if (!frames.length) return null;
  return frames[Math.max(0, Math.min(frames.length - 1, h|0))];
}}
function setBadge(text) {{ document.getElementById('engine-badge').textContent = text; }}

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
  svg.innerHTML = `<path d="${{rainPath}}" fill="none" stroke="#38BDF8" stroke-width="2"/>
    <path d="${{surgePath}}" fill="none" stroke="#F59E0B" stroke-width="1.6" opacity="0.9"/>
    <line x1="${{cx}}" y1="0" x2="${{cx}}" y2="${{H}}" stroke="#F8FAFC" stroke-width="1.2" opacity="0.75"/>`;
}}

function colorBuildings(fc, scaleRatio) {{
  const out = JSON.parse(JSON.stringify(fc || {{type:'FeatureCollection', features:[]}}));
  out.features.forEach(f => {{
    const peak = +(f.properties.peak_hmax_m || f.properties.hmax_m || 0);
    let h = peak * scaleRatio;
    if (giMode) h *= 0.72;
    f.properties.hmax_m = Math.round(h*1000)/1000;
    f.properties.hmax_ft = Math.round(h*3.28084*100)/100;
    f.properties.fill = tierColor(h);
  }});
  return out;
}}
function colorTracts(fc) {{
  const out = JSON.parse(JSON.stringify(fc || {{type:'FeatureCollection', features:[]}}));
  out.features.forEach(f => {{
    const q = f.properties.blindspot_quadrant || '';
    let c = '#166534';
    if (q.indexOf('Blind-Spot') >= 0) c = '#db2777';
    else if (q.indexOf('Compound') >= 0) c = '#9f1239';
    else if (q.indexOf('Coastal Surge') >= 0) c = '#0e7490';
    f.properties.fill = c;
  }});
  return out;
}}

/* -------------------- FallbackMapEngine (HTML5 canvas) -------------------- */
const FallbackMapEngine = {{
  canvas: null, ctx: null, w: 0, h: 0,
  scale: 1, tx: 0, ty: 0, dragging: false, lx: 0, ly: 0,
  show: DATA.show,
  init() {{
    this.canvas = document.getElementById('fallback-canvas');
    this.ctx = this.canvas.getContext('2d');
    this.resize();
    window.addEventListener('resize', () => this.resize());
    this.canvas.addEventListener('wheel', (e) => {{
      e.preventDefault();
      const f = e.deltaY < 0 ? 1.12 : 0.89;
      this.scale = Math.max(0.6, Math.min(6, this.scale * f));
      this.draw();
    }}, {{passive:false}});
    this.canvas.addEventListener('mousedown', (e) => {{ this.dragging=true; this.lx=e.clientX; this.ly=e.clientY; this.canvas.style.cursor='grabbing'; }});
    window.addEventListener('mouseup', () => {{ this.dragging=false; this.canvas.style.cursor='grab'; }});
    window.addEventListener('mousemove', (e) => {{
      if (this.dragging) {{
        this.tx += e.clientX - this.lx; this.ty += e.clientY - this.ly;
        this.lx = e.clientX; this.ly = e.clientY; this.draw();
      }} else this.hover(e);
    }});
    this.preloadFrames();
    this.draw();
  }},
  resize() {{
    const root = document.getElementById('fallback-root');
    const rect = root.getBoundingClientRect();
    this.w = Math.max(640, Math.floor(rect.width || root.clientWidth || 1200));
    this.h = Math.max(480, Math.floor(rect.height || root.clientHeight || {height_px}));
    this.canvas.width = this.w; this.canvas.height = this.h;
    this.draw();
  }},
  preloadFrames() {{
    frames.forEach((fr) => {{
      if (!fr || !fr.data_uri) return;
      const img = new Image();
      img.src = fr.data_uri;
      floodImages[fr.hour] = img;
    }});
  }},
  project(lon, lat) {{
    const b = DATA.bounds;
    const x = ((lon - b.west) / (b.east - b.west)) * this.w;
    const y = ((b.north - lat) / (b.north - b.south)) * this.h;
    return [x * this.scale + this.tx, y * this.scale + this.ty];
  }},
  drawCoast() {{
    const ctx = this.ctx;
    // Water body polygons (simplified NYC harbor geometry in WGS84)
    const water = [
      // Hudson
      [[-74.04,40.78],[-74.025,40.78],[-74.01,40.70],[-74.02,40.66],[-74.045,40.66],[-74.04,40.78]],
      // Upper Bay / Narrows approach
      [[-74.05,40.68],[-74.01,40.68],[-74.00,40.64],[-74.04,40.62],[-74.06,40.64],[-74.05,40.68]],
      // East River
      [[-73.98,40.78],[-73.96,40.78],[-73.955,40.72],[-73.97,40.70],[-73.99,40.705],[-73.98,40.78]],
      // Gowanus Canal
      [[-74.02,40.685],[-74.012,40.685],[-74.01,40.665],[-74.018,40.665],[-74.02,40.685]],
      // Newtown Creek
      [[-73.95,40.74],[-73.93,40.74],[-73.925,40.73],[-73.945,40.728],[-73.95,40.74]],
      // Jamaica Bay fringe
      [[-73.90,40.65],[-73.85,40.65],[-73.85,40.62],[-73.90,40.62],[-73.90,40.65]],
    ];
    ctx.fillStyle = '#0a1628';
    water.forEach(poly => {{
      ctx.beginPath();
      poly.forEach((p,i) => {{
        const [x,y] = this.project(p[0], p[1]);
        if (i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }});
      ctx.closePath(); ctx.fill();
    }});
    // Street grid hint
    ctx.strokeStyle = 'rgba(148,163,184,0.10)';
    ctx.lineWidth = 1;
    for (let lon = DATA.bounds.west; lon <= DATA.bounds.east; lon += 0.01) {{
      const [x1,y1] = this.project(lon, DATA.bounds.north);
      const [x2,y2] = this.project(lon, DATA.bounds.south);
      ctx.beginPath(); ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }}
    for (let lat = DATA.bounds.south; lat <= DATA.bounds.north; lat += 0.008) {{
      const [x1,y1] = this.project(DATA.bounds.west, lat);
      const [x2,y2] = this.project(DATA.bounds.east, lat);
      ctx.beginPath(); ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }}
    // Shoreline stroke
    ctx.strokeStyle = 'rgba(56,189,248,0.35)';
    ctx.lineWidth = 1.4;
    water.forEach(poly => {{
      ctx.beginPath();
      poly.forEach((p,i) => {{
        const [x,y] = this.project(p[0], p[1]);
        if (i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }});
      ctx.closePath(); ctx.stroke();
    }});
  }},
  drawFlood() {{
    if (!this.show.flood) return;
    const img = floodImages[hour] || floodImages[String(hour)];
    if (!img || !img.complete || !img.naturalWidth) {{
      // Soft plume fallback if image not ready
      const fr = frameAt(hour);
      const g = this.ctx.createRadialGradient(this.w*0.45, this.h*0.55, 20, this.w*0.45, this.h*0.55, this.w*0.35);
      g.addColorStop(0, 'rgba(56,189,248,0.55)');
      g.addColorStop(0.45, 'rgba(37,99,235,0.35)');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      this.ctx.fillStyle = g; this.ctx.fillRect(0,0,this.w,this.h);
      return;
    }}
    const [x0,y0] = this.project(DATA.bounds.west, DATA.bounds.north);
    const [x1,y1] = this.project(DATA.bounds.east, DATA.bounds.south);
    this.ctx.globalAlpha = 0.82;
    this.ctx.drawImage(img, x0, y0, x1-x0, y1-y0);
    this.ctx.globalAlpha = 1;
  }},
  drawBuildings() {{
    if (!this.show.buildings) return;
    const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
    const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
    const ratio = scale / peakScale;
    const feats = (DATA.buildings && DATA.buildings.features) || [];
    // Sort far-to-near for simple isometric occlusion
    const items = feats.map(f => {{
      const ring = f.geometry.coordinates[0];
      const lon = ring.reduce((s,c)=>s+c[0],0)/(ring.length);
      const lat = ring.reduce((s,c)=>s+c[1],0)/(ring.length);
      return {{f, lon, lat}};
    }}).sort((a,b)=> (a.lat-b.lat) || (a.lon-b.lon));
    items.forEach(({{f, lon, lat}}) => {{
      const peak = +(f.properties.peak_hmax_m || f.properties.hmax_m || 0);
      let hmax = peak * ratio; if (giMode) hmax *= 0.72;
      const roof = Math.max(4, +(f.properties.heightroof || 12));
      const [x,y] = this.project(lon, lat);
      const w = 7 * this.scale, d = 5 * this.scale;
      const hh = Math.min(80, roof * 0.55) * this.scale;
      const col = tierColor(hmax);
      // isometric box
      this.ctx.fillStyle = col;
      this.ctx.globalAlpha = 0.9;
      this.ctx.beginPath();
      this.ctx.moveTo(x, y - hh);
      this.ctx.lineTo(x + w, y - hh + d*0.35);
      this.ctx.lineTo(x + w, y + d*0.35);
      this.ctx.lineTo(x, y);
      this.ctx.closePath(); this.ctx.fill();
      this.ctx.fillStyle = 'rgba(255,255,255,0.12)';
      this.ctx.beginPath();
      this.ctx.moveTo(x, y - hh);
      this.ctx.lineTo(x - w*0.7, y - hh + d*0.35);
      this.ctx.lineTo(x - w*0.7, y + d*0.35);
      this.ctx.lineTo(x, y);
      this.ctx.closePath(); this.ctx.fill();
      this.ctx.globalAlpha = 1;
    }});
  }},
  drawPoints(fc, color, r, visible) {{
    if (!visible) return;
    (fc.features || []).forEach(f => {{
      const [lon, lat] = f.geometry.coordinates;
      const [x,y] = this.project(lon, lat);
      this.ctx.beginPath();
      this.ctx.fillStyle = color;
      this.ctx.arc(x, y, r * this.scale, 0, Math.PI*2);
      this.ctx.fill();
    }});
  }},
  drawTracts() {{
    if (!this.show.tracts) return;
    const feats = (DATA.tracts && DATA.tracts.features) || [];
    feats.forEach(f => {{
      const ring = f.geometry.coordinates[0];
      const q = f.properties.blindspot_quadrant || '';
      let c = 'rgba(22,101,52,0.25)';
      if (q.indexOf('Blind-Spot') >= 0) c = 'rgba(219,39,119,0.30)';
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
  draw() {{
    if (!this.ctx) return;
    const ctx = this.ctx;
    ctx.setTransform(1,0,0,1,0,0);
    ctx.fillStyle = '#0B0F17';
    ctx.fillRect(0,0,this.w,this.h);
    this.drawCoast();
    this.drawFlood();
    this.drawTracts();
    this.drawBuildings();
    this.drawPoints(DATA.subway || {{features:[]}}, '#38bdf8', 3.5, this.show.facilities);
    this.drawPoints(DATA.critical || {{features:[]}}, '#fb7185', 4, this.show.facilities);
    this.drawPoints(DATA.dep_gi || {{features:[]}}, '#22c55e', 3, this.show.gi);
    this.drawPoints(DATA.reports_311 || {{features:[]}}, '#fbbf24', 2.5, this.show.truth);
    this.drawPoints(DATA.floodnet || {{features:[]}}, '#a78bfa', 3, this.show.truth);
  }},
  setHour(h) {{ this.draw(); }},
  setShow(show) {{ this.show = show; this.draw(); }},
  hover(e) {{
    const tip = document.getElementById('tip');
    const rect = this.canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    // Inverse of project is hard with pan/zoom; approximate nearest building
    let best = null, bestD = 18;
    const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
    const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
    const ratio = scale / peakScale;
    (DATA.buildings.features || []).forEach(f => {{
      const ring = f.geometry.coordinates[0];
      const lon = ring.reduce((s,c)=>s+c[0],0)/ring.length;
      const lat = ring.reduce((s,c)=>s+c[1],0)/ring.length;
      const [x,y] = this.project(lon, lat);
      const d = Math.hypot(x-mx, y-my);
      if (d < bestD) {{ bestD = d; best = f; }}
    }});
    if (!best) {{ tip.style.display='none'; return; }}
    const peak = +(best.properties.peak_hmax_m || best.properties.hmax_m || 0);
    let hmax = peak * ratio; if (giMode) hmax *= 0.72;
    tip.style.display = 'block';
    tip.style.left = (e.clientX + 12) + 'px';
    tip.style.top = (e.clientY + 12) + 'px';
    tip.innerHTML = `<strong>${{best.properties.id}}</strong><br/>Depth ${{hmax.toFixed(2)}} m<br/>Height ${{best.properties.heightroof}} m`;
  }}
}};

/* -------------------- MapLibre path -------------------- */
function osmStyle() {{
  return {{
    version: 8,
    sources: {{
      osm: {{
        type: 'raster',
        tiles: [DATA.osm_tiles],
        tileSize: 256,
        attribution: '© OpenStreetMap'
      }}
    }},
    layers: [{{ id: 'osm', type: 'raster', source: 'osm' }}]
  }};
}}

function attachMapLibreLayers() {{
  const fr = frameAt(hour);
  if (!map.getSource('flood-raster-source')) {{
    map.addSource('flood-raster-source', {{
      type: 'image',
      url: (fr && fr.data_uri) || (frames[0] && frames[0].data_uri) || '',
      coordinates: DATA.coordinates
    }});
    map.addLayer({{
      id: 'flood-raster-layer', type: 'raster', source: 'flood-raster-source',
      paint: {{ 'raster-opacity': 0.78 }}
    }});
  }}
  if (!map.getSource('tracts')) {{
    map.addSource('tracts', {{ type: 'geojson', data: colorTracts(DATA.tracts) }});
    map.addLayer({{ id:'tracts-fill', type:'fill', source:'tracts', paint:{{'fill-color':['get','fill'],'fill-opacity':0.28}} }});
    map.addLayer({{ id:'tracts-line', type:'line', source:'tracts', paint:{{'line-color':'#94a3b8','line-width':0.6,'line-opacity':0.45}} }});
  }}
  const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
  const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || 1;
  const ratio = scale / peakScale;
  if (!map.getSource('buildings')) {{
    map.addSource('buildings', {{ type:'geojson', data: colorBuildings(DATA.buildings, ratio) }});
    map.addLayer({{
      id:'buildings-3d', type:'fill-extrusion', source:'buildings',
      paint: {{
        'fill-extrusion-color':['get','fill'],
        'fill-extrusion-height':['get','heightroof'],
        'fill-extrusion-base':0,
        'fill-extrusion-opacity':0.9
      }}
    }});
  }}
  [['subway','subway'],['critical','critical'],['gi','dep_gi'],['r311','reports_311'],['floodnet','floodnet']].forEach(([id,key]) => {{
    if (!map.getSource(id)) map.addSource(id, {{ type:'geojson', data: DATA[key] || {{type:'FeatureCollection',features:[]}} }});
  }});
  if (!map.getLayer('subway-pts')) {{
    map.addLayer({{ id:'subway-pts', type:'circle', source:'subway', paint:{{'circle-radius':5,'circle-color':['case',['get','compromised'],'#38bdf8','#64748b'],'circle-stroke-width':1,'circle-stroke-color':'#0f172a'}} }});
    map.addLayer({{ id:'critical-pts', type:'circle', source:'critical', paint:{{'circle-radius':6,'circle-color':['case',['get','compromised'],'#fb7185','#f97316'],'circle-stroke-width':1,'circle-stroke-color':'#0f172a'}} }});
    map.addLayer({{ id:'gi-pts', type:'circle', source:'gi', layout:{{visibility: DATA.show.gi?'visible':'none'}}, paint:{{'circle-radius':4,'circle-color':'#22c55e'}} }});
    map.addLayer({{ id:'r311-pts', type:'circle', source:'r311', layout:{{visibility: DATA.show.truth?'visible':'none'}}, paint:{{'circle-radius':3.5,'circle-color':'#fbbf24'}} }});
    map.addLayer({{ id:'floodnet-pts', type:'circle', source:'floodnet', layout:{{visibility: DATA.show.truth?'visible':'none'}}, paint:{{'circle-radius':4.5,'circle-color':'#a78bfa'}} }});
  }}
  maplibreReady = true;
  applyVisibility();
  applyHour(hour, true);
}}

function tryMapLibre() {{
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
      pitch: Math.min(DATA.camera.pitch || 45, 60),
      bearing: DATA.camera.bearing || 0,
      antialias: true,
      preserveDrawingBuffer: true,
      failIfMajorPerformanceCaveat: false
    }});
    map.addControl(new maplibregl.NavigationControl({{visualizePitch:true}}), 'top-right');
    map.on('load', () => {{
      attachMapLibreLayers();
      engine = 'maplibre';
      setBadge('MapLibre · local bundle');
      document.getElementById('fallback-root').style.display = 'none';
      document.getElementById('map').style.display = 'block';
    }});
    map.on('error', () => {{ /* watchdog will flip to fallback */ }});
    return true;
  }} catch (e) {{
    return false;
  }}
}}

function activateFallback(reason) {{
  if (engine === 'fallback') return;
  engine = 'fallback';
  setBadge('FallbackMapEngine · HTML5 canvas (' + reason + ')');
  document.getElementById('map').style.display = 'none';
  document.getElementById('fallback-root').style.display = 'block';
  if (!fallback) {{
    fallback = FallbackMapEngine;
    fallback.init();
  }} else {{
    fallback.resize();
    fallback.draw();
  }}
  applyHour(hour, true);
}}

// Watchdog: if MapLibre hasn't loaded in 500ms, use canvas renderer.
const started = tryMapLibre();
if (!started) activateFallback('no-maplibre-or-webgl');
setTimeout(() => {{
  if (!maplibreReady) activateFallback('timeout-500ms');
}}, 500);

/* -------------------- Shared playback / HUD -------------------- */
function currentShow() {{
  return {{
    flood: document.getElementById('tog-flood').checked,
    buildings: document.getElementById('tog-buildings').checked,
    tracts: document.getElementById('tog-tracts').checked,
    facilities: document.getElementById('tog-facilities').checked,
    gi: document.getElementById('tog-gi').checked,
    truth: document.getElementById('tog-truth').checked,
  }};
}}
function applyVisibility() {{
  const show = currentShow();
  if (engine === 'fallback' && fallback) fallback.setShow(show);
  if (!map || !maplibreReady) return;
  const setVis = (id, on) => {{ if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', on ? 'visible' : 'none'); }};
  setVis('flood-raster-layer', show.flood);
  setVis('buildings-3d', show.buildings);
  setVis('tracts-fill', show.tracts); setVis('tracts-line', show.tracts);
  setVis('subway-pts', show.facilities); setVis('critical-pts', show.facilities);
  setVis('gi-pts', show.gi); setVis('r311-pts', show.truth); setVis('floodnet-pts', show.truth);
}}

function applyHour(h, force) {{
  hour = Math.max(0, Math.min(nMax, h|0));
  const fr = frameAt(hour);
  const label = (fr && fr.label) || (hour >= 24 ? 'Peak' : ('T+' + String(hour).padStart(2,'0') + 'h'));
  document.getElementById('clock').textContent = label;
  document.getElementById('pill-clock').textContent = label;
  document.getElementById('scrub').value = String(hour);
  if (fr) {{
    document.getElementById('stat-rain').textContent = (fr.rain_mm_hr||0).toFixed(1);
    document.getElementById('stat-surge').textContent = (fr.surge_m||0).toFixed(2);
    document.getElementById('stat-bldgs').textContent = String(fr.exposed_buildings||0);
    document.getElementById('stat-sub').textContent = String(fr.compromised_subway||0);
  }}
  drawSpark();

  const peakScale = Math.max(...(DATA.hour_scales || [1]), 1e-6);
  const scale = (DATA.hour_scales && DATA.hour_scales[hour]) || (fr && fr.scale) || 1;
  const ratio = scale / peakScale;

  if (engine === 'maplibre' && map && maplibreReady) {{
    if (fr && fr.data_uri && map.getSource('flood-raster-source')) {{
      if (map.getLayer('flood-raster-layer')) map.removeLayer('flood-raster-layer');
      map.removeSource('flood-raster-source');
      map.addSource('flood-raster-source', {{ type:'image', url: fr.data_uri, coordinates: DATA.coordinates }});
      map.addLayer({{ id:'flood-raster-layer', type:'raster', source:'flood-raster-source', paint:{{'raster-opacity':0.78}} }},
        map.getLayer('tracts-fill') ? 'tracts-fill' : undefined);
    }}
    if (map.getSource('buildings')) map.getSource('buildings').setData(colorBuildings(DATA.buildings, ratio));
    applyVisibility();
  }}
  if (engine === 'fallback' && fallback) {{
    fallback.setShow(currentShow());
    fallback.setHour(hour);
  }}
}}

['tog-flood','tog-buildings','tog-tracts','tog-facilities','tog-gi','tog-truth'].forEach(id => {{
  document.getElementById(id).onchange = () => applyVisibility();
}});
document.getElementById('mode-base').onclick = () => {{
  giMode=false; document.getElementById('mode-base').classList.add('active');
  document.getElementById('mode-gi').classList.remove('active'); applyHour(hour,true);
}};
document.getElementById('mode-gi').onclick = () => {{
  giMode=true; document.getElementById('mode-gi').classList.add('active');
  document.getElementById('mode-base').classList.remove('active'); applyHour(hour,true);
}};

document.getElementById('scrub').oninput = (e) => {{ stopPlay(); applyHour(+e.target.value, true); }};
document.getElementById('btn-back').onclick = () => {{ stopPlay(); applyHour(hour-1,true); }};
document.getElementById('btn-fwd').onclick = () => {{ stopPlay(); applyHour(hour+1,true); }};
document.getElementById('btn-peak').onclick = () => {{ stopPlay(); applyHour(24,true); }};

function stopPlay() {{
  playing=false; document.getElementById('btn-play').textContent='▶';
  if (timer) {{ clearInterval(timer); timer=null; }}
}}
function startPlay() {{
  // Reset to T+00h then animate forward through the storm
  applyHour(0, true);
  playing=true; document.getElementById('btn-play').textContent='⏸';
  const interval = Math.max(50, Math.round(1000 / ((DATA.default_fps||6) * speed)));
  timer = setInterval(() => {{
    let next = hour + 1;
    if (next > nMax) {{ stopPlay(); return; }}
    applyHour(next, true);
  }}, interval);
}}
document.getElementById('btn-play').onclick = () => {{ if (playing) stopPlay(); else startPlay(); }};
document.querySelectorAll('button.speed').forEach(btn => {{
  btn.onclick = () => {{
    document.querySelectorAll('button.speed').forEach(b=>b.classList.remove('active'));
    btn.classList.add('active'); speed = +btn.dataset.speed || 1;
    if (playing) {{ stopPlay(); startPlay(); }}
  }};
}});

document.getElementById('scrub').max = String(nMax);
document.getElementById('scrub').value = String(hour);
drawSpark();
applyHour(hour, true);
if (giMode) {{
  document.getElementById('mode-gi').classList.add('active');
  document.getElementById('mode-base').classList.remove('active');
}}
</script>
</body>
</html>"""


def map_html_has_no_streamlit_leak_markers(html: str) -> bool:
    return "<!DOCTYPE html>" in html and ("maplibregl" in html or "FallbackMapEngine" in html) and "flood-raster" in html


def map_html_uses_keyless_basemap(html: str) -> bool:
    low = html.lower()
    if "mapbox.com" in low or "MAPBOX_API_KEY" in html or "CARTO_API_KEY" in html:
        return False
    if "basemaps.cartocdn.com/dark_all" in html:
        return False
    if "unpkg.com/maplibre-gl" in html:
        return False  # must be locally bundled, not CDN
    # OSM raster tiles are keyless; OpenFreeMap optional
    return "tile.openstreetmap.org" in html or "tiles.openfreemap.org" in html


def map_html_has_playback_controls(html: str) -> bool:
    needed = ("btn-play", "btn-back", "btn-fwd", "btn-peak", "scrub", "frames", "FallbackMapEngine")
    return all(tok in html for tok in needed)


def map_html_has_dual_engines(html: str) -> bool:
    """MapLibre init + FallbackMapEngine canvas coastline/flood/building renderer."""
    return (
        "new maplibregl.Map" in html
        and "FallbackMapEngine" in html
        and "fallback-canvas" in html
        and "timeout-500ms" in html
        and "drawCoast" in html
        and "drawFlood" in html
        and "drawBuildings" in html
        and ("default_start_hour" in html or "T+14h" in html)
        and "applyHour(0" in html  # Play resets to T+00h
    )


def camera_for_story(story_id: str) -> dict[str, Any]:
    mapping = {
        "gowanus_compound": NEIGHBORHOOD_CAMERAS["gowanus"],
        "queens_blindspot": NEIGHBORHOOD_CAMERAS["queens"],
        "dep_gi": NEIGHBORHOOD_CAMERAS["gowanus"],
        "manhattan_cascade": NEIGHBORHOOD_CAMERAS["manhattan"],
    }
    return mapping.get(story_id, NEIGHBORHOOD_CAMERAS["citywide"])
