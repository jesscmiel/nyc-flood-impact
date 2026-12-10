import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import { MapboxOverlay } from "@deck.gl/mapbox";
import { topBreaches as computeTopBreaches } from "@/lib/assets";
import type { PickingInfo } from "@deck.gl/core";
import { BitmapLayer, PathLayer, ScatterplotLayer } from "@deck.gl/layers";
import type {
  ClassifiedAsset,
  DispatchRouteOverlay,
  EventMode,
  FloodCell,
  MapLayerId,
  MapViewMode,
  SceneData,
} from "@/lib/types";

/** NYC / Tri-State operational camera — shared by Live + Historical */
const NYC_CENTER: [number, number] = [-74.006, 40.73];
const CONUS_CENTER: [number, number] = [-96.5, 38.5];
const ZOOM_CONUS = 3.8;
const ZOOM_TRISTATE = 8.6;
const ZOOM_NYC = 11.2;
const NYC_ZOOM = ZOOM_TRISTATE;
const OPENFREE_PLANET = "https://tiles.openfreemap.org/planet";
const OSM_PLANET_SOURCE = "osm-planet";
const OSM_BUILDINGS_LAYER_ID = "3d-buildings";
const INUNDATED_BUILDINGS_SOURCE = "inundated-buildings-src";
const INUNDATED_BUILDINGS_LAYER = "inundated-buildings";
const OPENFREE_BUILDINGS_SOURCE = OSM_PLANET_SOURCE;
const DEFAULT_BOUNDS = { west: -75.5, south: 39.8, east: -72.0, north: 41.8 };
const RADAR_DBZ_MIN = 15;
const ESRI_WORLD_IMAGERY =
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
/** Keyless high-contrast tactical dark (CARTO CDN now requires an API key). */
const ESRI_DARK_GRAY =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}";

type BasemapMode = "satellite" | "dark";
const FLOOD_DEPTH_MIN = 0.02;
const ASSET_THRESHOLD_M = 0.15;
const ROAD_CLOSURE_M = 0.3;
const COMPROMISED_ROADS_SOURCE = "compromised-roads-geojson";
const COMPROMISED_ROADS_CASING = "compromised-roads-casing";
const COMPROMISED_ROADS_LAYER = "compromised-roads-core";
const CITY_3D_PITCH = 52;
const CITY_3D_BEARING = -18;
const CONUS_BOUNDS = { west: -125, south: 24, east: -66, north: 50 };
const CONUS_COORDINATES: [[number, number], [number, number], [number, number], [number, number]] = [
  [CONUS_BOUNDS.west, CONUS_BOUNDS.north],
  [CONUS_BOUNDS.east, CONUS_BOUNDS.north],
  [CONUS_BOUNDS.east, CONUS_BOUNDS.south],
  [CONUS_BOUNDS.west, CONUS_BOUNDS.south],
];
const LIVE_STEPS = 37;
const HIST_STEPS = 145;
const PRELOAD_CONCURRENCY = 8;
const STEP_OPACITY = 0.88;
/** Radar & Precip: vivid at CONUS/regional zoom, tapering at NYC street level so infrastructure stays legible. */
const RADAR_ZOOM_OPACITY: maplibregl.ExpressionSpecification = ["interpolate", ["linear"], ["zoom"], 9, 0.72, 13, 0.25];
const OVERLAY_HALO = "#090d16";
/** Infrastructure that can be "compromised" (sensors / 311 points / GI are not). */
const INFRA_TYPES = new Set(["building", "subway", "hospital", "substation"]);
const ROAD_AMBER = "#ffb020";
const ROAD_CRIMSON = "#ff2d55";
const ASSET_CYAN = "#22e5ff";
const COMPROMISED_ASSETS_SOURCE = "compromised-assets-geojson";
const COMPROMISED_CLUSTER_SOURCE = "compromised-cluster-geojson";
const COMPROMISED_CLUSTERS = "compromised-clusters";
const COMPROMISED_CLUSTER_SINGLE = "compromised-cluster-single";
const COMPROMISED_CLUSTER_BADGE = "compromised-cluster-badge"; // no "label" in the id: occlusion pass moves *label* symbols
const LIFELINE_ICONS = "lifeline-icons";
const SELECTED_ASSET_SOURCE = "selected-asset-geojson";
const SELECTED_ASSET_RING = "selected-asset-ring";
/** Clickable asset layers (cursor: pointer, click → select). Clusters zoom in instead. */
const SELECTABLE_LAYERS = ["compromised-cluster-single", "compromised-assets-halo", "lifeline-icons"];
const CLUSTER_FLY_ZOOM = 13.2;
const FOCUS_ZOOM = 14.5;
/** Local overlays (arterials, assets, breaches) only from borough zoom; CONUS / regional views stay weather-only. */
const LOCAL_MINZOOM = 9.5;
/** Street zoom: clusters give way to individual critical lifelines. */
const STREET_MINZOOM = 12.5;
const LIFELINE_KINDS = ["hospital", "substation", "subway", "approach"] as const;
type LifelineKind = (typeof LIFELINE_KINDS)[number] | "other";
interface CompromisedPoint {
  id: string;
  name: string;
  lon: number;
  lat: number;
  depth: number;
  severity: "crimson" | "amber" | "cyan";
  kind: LifelineKind;
}
const APPROACH_RE = /tunnel|bridge|approach/i;
const COMPROMISED_ASSETS_HALO = "compromised-assets-halo";
/** Infrastructure overlays that must always sit ABOVE the radar/cloud weather stack (bottom → top). */
/**
 * Invisible anchors for deck.gl 9 interleaved layer groups. deck keeps a group with ``beforeId`` directly beneath
 * that layer, but forces a group without one to the very top on every "styledata" (fighting the label stack).
 * flood bitmaps → under OVERLAY_ANCHOR; dispatch routes + 311 pins → under OVERLAY_TOP_ANCHOR.
 */
const OVERLAY_ANCHOR = "overlay-anchor";
const OVERLAY_TOP_ANCHOR = "overlay-top-anchor";
const deckGroup = (beforeId: string) => `deck-layer-group-before:${beforeId}`;
const OVERLAY_ABOVE_WEATHER = [
  deckGroup(OVERLAY_ANCHOR), // Flood Depth (deck BitmapLayers)
  OVERLAY_ANCHOR,
  COMPROMISED_ROADS_CASING, // Flooded arterials
  COMPROMISED_ROADS_LAYER,
];
/** Above the (3D) buildings: decision overlays must never be buried by the skyline. */
const OVERLAY_ABOVE_BUILDINGS = [
  COMPROMISED_CLUSTERS,
  COMPROMISED_CLUSTER_SINGLE,
  COMPROMISED_CLUSTER_BADGE,
  COMPROMISED_ASSETS_HALO, // street-zoom lifelines / all assets
  LIFELINE_ICONS,
  SELECTED_ASSET_RING, // selection highlight sits above every asset mark
  deckGroup(OVERLAY_TOP_ANCHOR), // dispatch routes + 311 reports (deck)
  OVERLAY_TOP_ANCHOR,
];

function ensureOverlayAnchors(map: maplibregl.Map): void {
  for (const id of [OVERLAY_ANCHOR, OVERLAY_TOP_ANCHOR]) {
    if (map.getLayer(id)) continue;
    try {
      map.addLayer({ id, type: "background", layout: { visibility: "none" }, paint: { "background-opacity": 0 } });
    } catch {
      /* style not ready yet; retried on the next sync */
    }
  }
}

function stepOpacity(kind: StackKind): number | maplibregl.ExpressionSpecification {
  return kind === "radar" ? RADAR_ZOOM_OPACITY : STEP_OPACITY;
}

const LABELS_ABOVE_WEATHER = ["boundary-country", "boundary-state", "road-network", "place-labels"];

/**
 * Make the present layers of ``ids`` the top of the style, in that order. No-op when they already are:
 * moveLayer() marks the style dirty → the next frame fires "styledata", so unconditional moves inside a
 * styledata handler repaint forever and the map never reaches "idle".
 */
function ensureTail(map: maplibregl.Map, ids: string[]): void {
  const present = ids.filter((id) => map.getLayer(id));
  if (!present.length) return;
  const all = map.getLayersOrder(); // includes deck.gl interleaved "custom" layers (getStyle() omits them)
  const tail = all.slice(all.length - present.length);
  if (tail.length === present.length && tail.every((id, i) => id === present[i])) return;
  for (const id of present) {
    try {
      map.moveLayer(id);
    } catch {
      /* style race */
    }
  }
}

/** Re-stack: weather rasters < flood/arterials/assets/breaches/311 < labels < 3D buildings. Idempotent. */
const FULL_OVERLAY_STACK = [
  ...OVERLAY_ABOVE_WEATHER,
  ...LABELS_ABOVE_WEATHER,
  INUNDATED_BUILDINGS_LAYER, // flood-tier footprints glow *under* the translucent glass skyline
  OSM_BUILDINGS_LAYER_ID,
  ...OVERLAY_ABOVE_BUILDINGS,
];

function raiseOverlaysAboveWeather(map: maplibregl.Map): void {
  ensureOverlayAnchors(map);
  ensureTail(map, FULL_OVERLAY_STACK);
}

type StackKind = "cloud" | "radar";
const STACK_KINDS: StackKind[] = ["cloud", "radar"];
/** Live and Historical stacks stay mounted side by side (namespaced) so a mode switch is a visibility flip. */
type StackNs = "hist" | "live";
const stepLayerId = (ns: StackNs, kind: StackKind, i: number) => `${kind}-step-${ns}-${i}`;
const stepSourceId = (ns: StackNs, kind: StackKind, i: number) => `${kind}-step-src-${ns}-${i}`;
const nsOf = (key: string): StackNs => (key.startsWith("live:") ? "live" : "hist");
const HIST_STACK_KEY = "historical:ida_2021";

/** One decoded full-timeline stack (blob URLs stay resident so re-mounts never hit the network). */
interface FrameStack {
  key: string;
  total: number;
  urls: Record<StackKind, string[]>;
}

export type PreloadPhase = "idle" | "loading" | "mounting" | "ready" | "error";
export interface PreloadState {
  phase: PreloadPhase;
  ready: number;
  total: number;
}

function frameUrl(live: boolean, snapshotId: string | null, kind: StackKind, i: number): string {
  if (live) {
    const layer = kind === "cloud" ? "goes_ir" : "mrms_radar";
    return `/api/nowcast/snapshots/${encodeURIComponent(snapshotId || "")}/${layer}/${i * 10}.png`;
  }
  const layer = kind === "cloud" ? "goes_ir" : "mrms_radar";
  // v=… busts the 24 h browser cache when the Ida radar/cloud cube is regenerated (v3: feathered NE filler + GOES-16)
  return `/api/historical/ida_2021/conus/${layer}/${i}.png?v=mrms-qpe-v3`;
}

const ESRI_FALLBACK_STYLE: maplibregl.StyleSpecification = buildBasemapStyle("satellite");

function hourVal(arr: number[] | undefined, hour: number): number {
  if (!arr || !arr.length) return 0;
  const i = Math.max(0, Math.min(arr.length - 1, hour));
  const v = Number(arr[i] ?? 0);
  return Number.isFinite(v) ? v : 0;
}

/** Haversine distance in meters between two lon/lat points. */
function haversineM(lon1: number, lat1: number, lon2: number, lat2: number): number {
  const R = 6371000;
  const toRad = (d: number) => (d * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}

/** Reject chords: ≥4 verts, no consecutive jump >60 m. */
function isValidStreetCenterline(path: number[][] | undefined, maxJumpM = 60): boolean {
  if (!Array.isArray(path) || path.length < 4) return false;
  for (let i = 1; i < path.length; i++) {
    const a = path[i - 1];
    const b = path[i];
    if (!a || !b || a.length < 2 || b.length < 2) return false;
    if (haversineM(Number(a[0]), Number(a[1]), Number(b[0]), Number(b[1])) > maxJumpM) return false;
  }
  return true;
}

function floodColor(m: number): [number, number, number, number] {
  if (m < 0.05) return [30, 41, 59, 30];
  if (m < 0.4) return [6, 182, 212, 150];
  if (m < 1.2) return [37, 99, 235, 180];
  return [217, 70, 239, 210];
}

function radarDbzColor(dbz: number): [number, number, number, number] {
  // NVIDIA StormScope Magma/Plasma; transparent < 15 dBZ
  const a = Math.round(255 * 0.85);
  if (dbz < RADAR_DBZ_MIN) return [0, 0, 0, 0];
  if (dbz < 24) return [59, 15, 112, a]; // #3b0f70
  if (dbz < 34) return [156, 41, 129, a]; // #9c2981
  if (dbz < 46) return [222, 73, 104, a]; // #de4968
  if (dbz < 58) return [249, 115, 22, a]; // #f97316
  return [253, 224, 71, a]; // #fde047
}

function buildBasemapStyle(mode: BasemapMode): maplibregl.StyleSpecification {
  const rasterTiles =
    mode === "satellite"
      ? [ESRI_WORLD_IMAGERY]
      : [ESRI_DARK_GRAY];
  const rasterPaint =
    mode === "satellite"
      ? {
          "raster-opacity": 1,
          "raster-brightness-max": 0.62,
          "raster-contrast": 0.12,
          "raster-saturation": -0.2,
        }
      : {
          "raster-opacity": 1,
          "raster-brightness-max": 0.55,
          "raster-contrast": 0.2,
          "raster-saturation": -0.35,
        };
  return {
    version: 8,
    glyphs: "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf",
    transition: { duration: 150, delay: 0 }, // timeline ticks cross-fade instead of strobing
    sources: {
      "basemap-raster": {
        type: "raster",
        tiles: rasterTiles,
        tileSize: 256,
        maxzoom: 18,
        attribution:
          mode === "satellite"
            ? "Esri World Imagery"
            : "Esri Canvas Dark Gray",
      },
      [OSM_PLANET_SOURCE]: {
        type: "vector",
        url: OPENFREE_PLANET,
      },
    },
    layers: [
      {
        id: "basemap-raster",
        type: "raster",
        source: "basemap-raster",
        paint: rasterPaint,
      },
      // Crisp boundaries / roads under weather; place labels added above weather stack
      {
        id: "boundary-country",
        type: "line",
        source: OSM_PLANET_SOURCE,
        "source-layer": "boundary",
        filter: ["==", ["get", "admin_level"], 2],
        paint: {
          "line-color": mode === "satellite" ? "#e2e8f0" : "#94a3b8",
          "line-width": 1.1,
          "line-opacity": 0.75,
        },
      },
      {
        id: "boundary-state",
        type: "line",
        source: OSM_PLANET_SOURCE,
        "source-layer": "boundary",
        filter: ["==", ["get", "admin_level"], 4],
        paint: {
          "line-color": mode === "satellite" ? "#cbd5e1" : "#64748b",
          "line-width": 0.7,
          "line-opacity": 0.65,
        },
      },
      {
        id: "road-network",
        type: "line",
        source: OSM_PLANET_SOURCE,
        "source-layer": "transportation",
        minzoom: 6,
        filter: ["in", ["get", "class"], ["literal", ["motorway", "trunk", "primary", "secondary"]]],
        paint: {
          "line-color": mode === "satellite" ? "#f8fafc" : "#475569",
          "line-width": ["interpolate", ["linear"], ["zoom"], 6, 0.4, 12, 1.6],
          "line-opacity": mode === "satellite" ? 0.35 : 0.55,
        },
      },
      {
        id: "place-labels",
        type: "symbol",
        source: OSM_PLANET_SOURCE,
        "source-layer": "place",
        minzoom: 3,
        layout: {
          "text-field": ["coalesce", ["get", "name:en"], ["get", "name"]],
          "text-size": ["interpolate", ["linear"], ["zoom"], 3, 10, 8, 14, 12, 18],
          "text-font": ["Noto Sans Regular"],
          "text-max-width": 8,
          "text-allow-overlap": false,
        },
        paint: {
          "text-color": mode === "satellite" ? "#f8fafc" : "#e2e8f0",
          "text-halo-color": mode === "satellite" ? "rgba(15,23,42,0.85)" : "rgba(2,6,23,0.9)",
          "text-halo-width": 1.25,
        },
      },
    ],
  };
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = Math.max(0, Math.min(1, (x - edge0) / Math.max(1e-6, edge1 - edge0)));
  return t * t * (3 - 2 * t);
}

function cellRadarDbz(d: FloodCell, hour: number): number {
  return hourVal(d.radar_dbz_hourly ?? d.radar_hourly ?? d.precip_mmhr_hourly ?? d.precip_hourly, hour);
}

function cellPrecip(d: FloodCell, hour: number): number {
  return hourVal(d.precip_mmhr_hourly ?? d.precip_hourly, hour);
}

type RasterBounds = { west: number; south: number; east: number; north: number };

function cellsToSmoothBitmap(
  cells: FloodCell[],
  hour: number,
  mode: "flood" | "radar",
  bounds: RasterBounds,
  size = 512,
): HTMLCanvasElement | null {
  if (typeof document === "undefined" || !cells.length) return null;
  const gridN = Math.max(24, Math.min(96, Math.round(Math.sqrt(cells.length))));
  const lo = document.createElement("canvas");
  lo.width = gridN;
  lo.height = gridN;
  const loCtx = lo.getContext("2d", { willReadFrequently: true });
  if (!loCtx) return null;
  const img = loCtx.createImageData(gridN, gridN);
  const acc = new Float32Array(gridN * gridN);
  const wgt = new Float32Array(gridN * gridN);
  const lonSpan = Math.max(1e-6, bounds.east - bounds.west);
  const latSpan = Math.max(1e-6, bounds.north - bounds.south);

  for (const c of cells) {
    let v = 0;
    if (mode === "flood") v = hourVal(c.h_hourly, hour);
    else v = cellRadarDbz(c, hour);
    if (mode === "flood" && v < FLOOD_DEPTH_MIN) continue;
    if (mode === "radar" && v < RADAR_DBZ_MIN) continue;
    const fx = ((c.lon - bounds.west) / lonSpan) * (gridN - 1);
    const fy = ((bounds.north - c.lat) / latSpan) * (gridN - 1);
    const x0 = Math.max(0, Math.min(gridN - 1, Math.floor(fx)));
    const y0 = Math.max(0, Math.min(gridN - 1, Math.floor(fy)));
    for (let dy = -1; dy <= 1; dy++) {
      for (let dx = -1; dx <= 1; dx++) {
        const x = x0 + dx;
        const y = y0 + dy;
        if (x < 0 || y < 0 || x >= gridN || y >= gridN) continue;
        const dist = Math.hypot(fx - x, fy - y) + 0.35;
        const w = 1 / (dist * dist);
        const i = y * gridN + x;
        acc[i] += v * w;
        wgt[i] += w;
      }
    }
  }

  for (let i = 0; i < gridN * gridN; i++) {
    const v = wgt[i] > 0 ? acc[i] / wgt[i] : 0;
    if (mode === "radar" && v < RADAR_DBZ_MIN) {
      const o = i * 4;
      img.data[o] = img.data[o + 1] = img.data[o + 2] = img.data[o + 3] = 0;
      continue;
    }
    if (mode === "flood" && v < FLOOD_DEPTH_MIN) {
      const o = i * 4;
      img.data[o] = img.data[o + 1] = img.data[o + 2] = img.data[o + 3] = 0;
      continue;
    }
    const rgba = mode === "flood" ? floodColor(v) : radarDbzColor(v);
    const o = i * 4;
    img.data[o] = rgba[0];
    img.data[o + 1] = rgba[1];
    img.data[o + 2] = rgba[2];
    img.data[o + 3] = rgba[3];
  }
  loCtx.putImageData(img, 0, 0);

  const hi = document.createElement("canvas");
  hi.width = size;
  hi.height = size;
  const hiCtx = hi.getContext("2d");
  if (!hiCtx) return null;
  hiCtx.imageSmoothingEnabled = true;
  hiCtx.imageSmoothingQuality = "high";
  hiCtx.filter = "blur(1.25px)";
  hiCtx.drawImage(lo, 0, 0, size, size);
  hiCtx.filter = "none";

  const hiImg = hiCtx.getImageData(0, 0, size, size);
  const cx = (size - 1) * 0.5;
  const cy = (size - 1) * 0.5;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const o = (y * size + x) * 4;
      if (hiImg.data[o + 3] === 0) continue;
      const nx = Math.min(x, size - 1 - x) / Math.max(1, size - 1);
      const ny = Math.min(y, size - 1 - y) / Math.max(1, size - 1);
      const edgeDist = Math.min(nx, ny) * 2;
      const radial = 1 - Math.hypot(x - cx, y - cy) / (Math.hypot(cx, cy) + 1e-6);
      const feather = smoothstep(0.0, 0.14, edgeDist) * smoothstep(0.55, 0.98, radial);
      hiImg.data[o + 3] = Math.round(hiImg.data[o + 3] * feather);
    }
  }
  hiCtx.putImageData(hiImg, 0, 0);
  // Return the canvas itself: deck.gl uploads it synchronously. A per-tick PNG data URI is decoded async, so the
  // flood layer blanked for a frame on every timeline step (strobing during Play).
  return hi;
}

function publishFrameCache(ready: number, total: number, phase: PreloadPhase): void {
  const label = `Pre-loading forecast: ${ready}/${total} frames ready`;
  (window as unknown as { __frameCache?: unknown }).__frameCache = { ready, total, phase, label };
}

/** Fetch → blob → `await img.decode()`. The blob URL is what MapLibre later ingests (no 2nd network hit). */
async function fetchAndDecode(url: string, signal: AbortSignal): Promise<string> {
  const res = await fetch(url, { signal });
  if (!res.ok) throw new Error(`frame ${res.status}: ${url}`);
  const blobUrl = URL.createObjectURL(await res.blob());
  try {
    const img = new Image();
    img.decoding = "async";
    img.src = blobUrl;
    await img.decode();
  } catch (err) {
    URL.revokeObjectURL(blobUrl);
    throw err;
  }
  return blobUrl;
}

function revokeStack(stack: FrameStack | null): void {
  if (!stack) return;
  for (const kind of STACK_KINDS) for (const u of stack.urls[kind]) URL.revokeObjectURL(u);
}

/** Download + decode every timestep (both layers) with a bounded worker pool. */
async function preloadStack(
  key: string,
  live: boolean,
  snapshotId: string | null,
  total: number,
  signal: AbortSignal,
  onProgress: (ready: number) => void,
): Promise<FrameStack> {
  const urls: Record<StackKind, string[]> = { cloud: new Array(total), radar: new Array(total) };
  let next = 0;
  let ready = 0;
  const worker = async () => {
    while (!signal.aborted) {
      const i = next++;
      if (i >= total) return;
      const [c, r] = await Promise.all(
        STACK_KINDS.map((kind) => fetchAndDecode(frameUrl(live, snapshotId, kind, i), signal)),
      );
      urls.cloud[i] = c;
      urls.radar[i] = r;
      ready += 1;
      onProgress(ready);
    }
  };
  try {
    await Promise.all(Array.from({ length: PRELOAD_CONCURRENCY }, worker));
  } catch (err) {
    revokeStack({ key, total, urls: { cloud: urls.cloud.filter(Boolean), radar: urls.radar.filter(Boolean) } });
    throw err;
  }
  if (signal.aborted) {
    revokeStack({ key, total, urls: { cloud: urls.cloud.filter(Boolean), radar: urls.radar.filter(Boolean) } });
    throw new DOMException("aborted", "AbortError");
  }
  return { key, total, urls };
}

/** Decoded frame stacks shared across mode switches (download + decode happens once per key). */
interface DecodedEntry {
  promise: Promise<FrameStack>;
  ready: number;
  total: number;
  listeners: Set<(ready: number) => void>;
  ctrl: AbortController;
}
const DECODED = new Map<string, DecodedEntry>();

function publishStacks(): void {
  const out: Record<string, { ready: number; total: number }> = {};
  for (const [k, e] of DECODED) out[k] = { ready: e.ready, total: e.total };
  (window as unknown as { __frameStacks?: unknown }).__frameStacks = out;
}

function decodedStack(
  key: string,
  total: number,
  snapshotId: string | null,
  onProgress?: (ready: number) => void,
): Promise<FrameStack> {
  let e = DECODED.get(key);
  if (!e) {
    const ctrl = new AbortController();
    const entry: DecodedEntry = { promise: Promise.resolve(null as unknown as FrameStack), ready: 0, total, listeners: new Set(), ctrl };
    entry.promise = preloadStack(key, nsOf(key) === "live", snapshotId, total, ctrl.signal, (n) => {
      entry.ready = n;
      for (const l of entry.listeners) l(n);
      publishStacks();
    }).catch((err) => {
      DECODED.delete(key); // a failed download can be retried on the next request
      publishStacks();
      throw err;
    });
    DECODED.set(key, entry);
    publishStacks();
    e = entry;
  }
  if (onProgress) {
    e.listeners.add(onProgress);
    onProgress(e.ready);
    const ent = e;
    void e.promise.finally(() => ent.listeners.delete(onProgress)).catch(() => undefined);
  }
  return e.promise;
}

function evictDecoded(stack: FrameStack): void {
  const e = DECODED.get(stack.key);
  if (e) e.ctrl.abort();
  DECODED.delete(stack.key);
  revokeStack(stack);
  publishStacks();
}

function layerBeforeBuildings(map: maplibregl.Map): string | undefined {
  if (map.getLayer(OSM_BUILDINGS_LAYER_ID)) return OSM_BUILDINGS_LAYER_ID;
  return firstSymbolLayerId(map);
}

/** Keep state borders / roads / place labels above weather rasters. */
function enforceLabelStackAboveWeather(map: maplibregl.Map): void {
  // Same single source of truth as raiseOverlaysAboveWeather (two different tails would fight on every styledata).
  ensureTail(map, FULL_OVERLAY_STACK);
}

function compromisedPoints(assets: ClassifiedAsset[], frameIdx: number): CompromisedPoint[] {
  const out: CompromisedPoint[] = [];
  for (const a of assets || []) {
    const t = (a.type || "").toLowerCase();
    let lon = a.lon;
    let lat = a.lat;
    let kind: LifelineKind;
    if (t === "road") {
      if (!APPROACH_RE.test(a.name || "")) continue; // ordinary arterials are drawn as lines, not points
      const path = a.path as number[][] | undefined;
      const mid = path?.[Math.floor((path?.length || 0) / 2)];
      if (!mid) continue;
      [lon, lat] = [mid[0], mid[1]];
      kind = "approach";
    } else if (INFRA_TYPES.has(t)) {
      kind = t === "hospital" || t === "substation" || t === "subway" ? t : "other";
    } else continue;
    if (lon == null || lat == null) continue;
    const d = hourVal(a.depth_hourly ?? a.hourly_depth_m, frameIdx);
    if (d < ASSET_THRESHOLD_M) continue;
    out.push({
      id: a.id,
      name: a.name || a.id,
      lon: Number(lon),
      lat: Number(lat),
      depth: d,
      severity: d > 0.5 ? "crimson" : d >= ROAD_CLOSURE_M ? "amber" : "cyan",
      kind,
    });
  }
  return out;
}

/** Crisp 2× canvas icons for street-zoom lifelines (white glyph on dark disc; the severity ring is the halo layer). */
function ensureLifelineIcons(map: maplibregl.Map): void {
  const S = 40;
  for (const kind of LIFELINE_KINDS) {
    const id = `lifeline-${kind}`;
    if (map.hasImage(id)) continue;
    const c = document.createElement("canvas");
    c.width = c.height = S;
    const g = c.getContext("2d");
    if (!g) continue;
    g.fillStyle = OVERLAY_HALO;
    g.beginPath();
    g.arc(S / 2, S / 2, S * 0.36, 0, Math.PI * 2);
    g.fill();
    g.fillStyle = "#f8fafc";
    g.strokeStyle = "#f8fafc";
    g.lineWidth = 3;
    g.lineCap = "round";
    g.lineJoin = "round";
    if (kind === "hospital") {
      g.fillRect(S / 2 - 2.5, S / 2 - 9, 5, 18);
      g.fillRect(S / 2 - 9, S / 2 - 2.5, 18, 5);
    } else if (kind === "substation") {
      g.beginPath();
      g.moveTo(S / 2 + 2, S / 2 - 10);
      g.lineTo(S / 2 - 6, S / 2 + 1);
      g.lineTo(S / 2 + 1, S / 2 + 1);
      g.lineTo(S / 2 - 2, S / 2 + 10);
      g.lineTo(S / 2 + 6, S / 2 - 1);
      g.lineTo(S / 2 - 1, S / 2 - 1);
      g.closePath();
      g.fill();
    } else if (kind === "subway") {
      g.beginPath(); // "M" for MTA subway
      g.moveTo(S / 2 - 8, S / 2 + 8);
      g.lineTo(S / 2 - 8, S / 2 - 8);
      g.lineTo(S / 2, S / 2 + 2);
      g.lineTo(S / 2 + 8, S / 2 - 8);
      g.lineTo(S / 2 + 8, S / 2 + 8);
      g.stroke();
    } else {
      g.beginPath(); // tunnel / bridge approach: arch
      g.arc(S / 2, S / 2 + 6, 9, Math.PI, 0);
      g.moveTo(S / 2 - 11, S / 2 + 6);
      g.lineTo(S / 2 + 11, S / 2 + 6);
      g.stroke();
    }
    try {
      map.addImage(id, g.getImageData(0, 0, S, S), { pixelRatio: 2 });
    } catch {
      /* already added by a concurrent pass */
    }
  }
}

/** Resolves once the style JSON exists (sources/layers can be added). Unlike "idle", this never waits on basemap tiles. */
function waitForStyle(map: maplibregl.Map, timeoutMs = 20_000): Promise<void> {
  return new Promise((resolve, reject) => {
    const t0 = performance.now();
    const poll = () => {
      if (map.getStyle()) return resolve();
      if (performance.now() - t0 > timeoutMs) return reject(new Error("map style never loaded"));
      window.setTimeout(poll, 50);
    };
    poll();
  });
}

function removeStack(map: maplibregl.Map, ns: StackNs): void {
  for (const kind of STACK_KINDS) {
    for (let i = 0; i < HIST_STEPS; i++) {
      const lid = stepLayerId(ns, kind, i);
      const sid = stepSourceId(ns, kind, i);
      if (map.getLayer(lid)) map.removeLayer(lid);
      if (map.getSource(sid)) map.removeSource(sid);
    }
  }
}

function stackMounted(map: maplibregl.Map, stack: FrameStack): boolean {
  const last = stack.total - 1;
  const ns = nsOf(stack.key);
  return STACK_KINDS.every((k) => Boolean(map.getLayer(stepLayerId(ns, k, last))));
}

/** Mount one ImageSource + RasterLayer per timestep; resolves when every texture source has loaded.
 *  ``initialStep`` −1 mounts the stack fully transparent (background pre-warm of the inactive mode). */
async function mountStack(map: maplibregl.Map, stack: FrameStack, initialStep: number): Promise<void> {
  const ns = nsOf(stack.key);
  removeStack(map, ns);
  const before = layerBeforeBuildings(map);
  for (const kind of STACK_KINDS) {
    for (let i = 0; i < stack.total; i++) {
      map.addSource(stepSourceId(ns, kind, i), {
        type: "image",
        url: stack.urls[kind][i],
        coordinates: CONUS_COORDINATES,
      });
      const spec: maplibregl.RasterLayerSpecification = {
        id: stepLayerId(ns, kind, i),
        type: "raster",
        source: stepSourceId(ns, kind, i),
        paint: {
          "raster-opacity": i === initialStep ? stepOpacity(kind) : 0,
          "raster-fade-duration": 0,
          "raster-resampling": "linear",
        },
      };
      if (before && map.getLayer(before)) map.addLayer(spec, before);
      else map.addLayer(spec);
    }
  }
  const pending = new Set<string>();
  for (const kind of STACK_KINDS) for (let i = 0; i < stack.total; i++) pending.add(stepSourceId(ns, kind, i));
  await new Promise<void>((resolve) => {
    const check = () => {
      for (const id of [...pending]) {
        const src = map.getSource(id) as (maplibregl.ImageSource & { loaded?: () => boolean }) | undefined;
        if (!src || src.loaded?.() === true) pending.delete(id);
      }
      if (!pending.size) {
        map.off("sourcedata", check);
        resolve();
      }
    };
    map.on("sourcedata", check);
    window.setTimeout(() => {
      map.off("sourcedata", check);
      resolve();
    }, 30_000);
    check();
  });
  raiseOverlaysAboveWeather(map);
  enforceGroundPlaneOcclusion(map);
}

function enforceGroundPlaneOcclusion(map: maplibregl.Map): void {
  if (!map.getLayer(OSM_BUILDINGS_LAYER_ID)) return;
  const layers = map.getStyle()?.layers || [];
  const buildingAt = layers.findIndex((layer) => layer.id === OSM_BUILDINGS_LAYER_ID);
  if (buildingAt < 0) return;
  for (const layer of layers) {
    if (layers.indexOf(layer) <= buildingAt) continue;
    if (layer.id === INUNDATED_BUILDINGS_LAYER) continue;
    const sourceLayer = String((layer as { "source-layer"?: string })["source-layer"] || "");
    const blob = `${layer.id} ${sourceLayer}`.toLowerCase();
    const roadLine = layer.type === "line" && /road|street|bridge|tunnel|path|highway|transport|compromised/.test(blob);
    const roadLabel = layer.type === "symbol" && /road|street|transport|label|name|highway/.test(blob);
    const rasterOverlay = layer.type === "raster" && /buf-|layer-|radar|cloud|flood|goes|mrms|hist-/.test(blob);
    if (roadLine || roadLabel || rasterOverlay) {
      try {
        map.moveLayer(layer.id, OSM_BUILDINGS_LAYER_ID);
      } catch {
        /* style race */
      }
    }
  }
}

function findBuildingSource(map: maplibregl.Map): { sourceId: string; sourceLayer: string } | null {
  const style = map.getStyle();
  if (!style?.sources) return null;
  for (const [sourceId, src] of Object.entries(style.sources)) {
    if ((src as { type?: string }).type !== "vector") continue;
    for (const layer of style.layers || []) {
      const anyLayer = layer as { source?: string; "source-layer"?: string; id?: string };
      if (anyLayer.source !== sourceId) continue;
      const sl = anyLayer["source-layer"] || "";
      if (/^buildings?$/i.test(sl)) return { sourceId, sourceLayer: sl };
    }
  }
  if (style.sources.openmaptiles) return { sourceId: "openmaptiles", sourceLayer: "building" };
  if (style.sources[OPENFREE_BUILDINGS_SOURCE]) {
    return { sourceId: OPENFREE_BUILDINGS_SOURCE, sourceLayer: "building" };
  }
  return null;
}

function firstSymbolLayerId(map: maplibregl.Map): string | undefined {
  const layers = map.getStyle()?.layers || [];
  for (const layer of layers) {
    if (layer.type === "symbol") return layer.id;
  }
  return undefined;
}

function applyCityLighting(map: maplibregl.Map, enabled: boolean) {
  try {
    map.setLight({
      anchor: "viewport",
      color: enabled ? "#e2e8f0" : "#ffffff",
      intensity: enabled ? 0.45 : 0.25,
      position: [1.15, 210, 30],
    });
  } catch {
    /* older maplibre */
  }
}

/** OpenFreeMap building tiles start at z13: skyline + flood-tier footprints fade in together over 13 → 14. */
const BUILDINGS_MINZOOM = 13;
const BUILDINGS_FULLZOOM = 14;
/** Translucent architectural glass: flooded streets, arterials and markers stay visible through the skyline. */
const GLASS_OPACITY: maplibregl.ExpressionSpecification = [
  "interpolate",
  ["linear"],
  ["zoom"],
  BUILDINGS_MINZOOM,
  0,
  BUILDINGS_FULLZOOM,
  0.48,
];

const BUILDING_SLATE: maplibregl.ExpressionSpecification = [
  "interpolate",
  ["linear"],
  ["coalesce", ["get", "render_height"], 12],
  0,
  "#243044",
  40,
  "#5c6b80",
  160,
  "#94a3b8",
];

function applyOsm3dBuildingPaint(map: maplibregl.Map) {
  try {
    map.setPaintProperty(OSM_BUILDINGS_LAYER_ID, "fill-extrusion-color", BUILDING_SLATE);
    map.setPaintProperty(OSM_BUILDINGS_LAYER_ID, "fill-extrusion-height", ["get", "render_height"]);
    map.setPaintProperty(OSM_BUILDINGS_LAYER_ID, "fill-extrusion-base", ["get", "render_min_height"]);
    map.setPaintProperty(OSM_BUILDINGS_LAYER_ID, "fill-extrusion-opacity", GLASS_OPACITY);
    map.setPaintProperty(OSM_BUILDINGS_LAYER_ID, "fill-extrusion-vertical-gradient", true);
  } catch {
    /* style settling */
  }
}

function ensure3dBuildings(map: maplibregl.Map, enabled: boolean) {
  for (const stale of ["nyc-3d-buildings-extrusion", "exposed-buildings", "deck-3d-buildings"]) {
    if (map.getLayer(stale)) {
      try {
        map.removeLayer(stale);
      } catch {
        /* ignore */
      }
    }
  }
  if (!enabled) {
    if (map.getLayer(OSM_BUILDINGS_LAYER_ID)) {
      map.setLayoutProperty(OSM_BUILDINGS_LAYER_ID, "visibility", "none");
    }
    applyCityLighting(map, false);
    return;
  }

  try {
    if (!map.getSource(OSM_PLANET_SOURCE)) {
      map.addSource(OSM_PLANET_SOURCE, { type: "vector", url: OPENFREE_PLANET });
    }
  } catch {
    /* race */
  }

  let found = findBuildingSource(map);
  if (!found) {
    if (map.getSource(OSM_PLANET_SOURCE)) {
      found = { sourceId: OSM_PLANET_SOURCE, sourceLayer: "building" };
    } else {
      return;
    }
  }

  applyCityLighting(map, true);
  for (const layer of map.getStyle()?.layers || []) {
    const anyLayer = layer as { id?: string; type?: string; "source-layer"?: string };
    if (
      anyLayer.id &&
      anyLayer.id !== OSM_BUILDINGS_LAYER_ID &&
      (anyLayer.type === "fill" || anyLayer.type === "fill-extrusion") &&
      /^buildings?$/i.test(anyLayer["source-layer"] || "")
    ) {
      try {
        map.setLayoutProperty(anyLayer.id, "visibility", "none");
      } catch {
        /* ignore */
      }
    }
  }

  if (map.getLayer(OSM_BUILDINGS_LAYER_ID)) {
    map.setLayoutProperty(OSM_BUILDINGS_LAYER_ID, "visibility", "visible");
    applyOsm3dBuildingPaint(map);
    enforceGroundPlaneOcclusion(map);
    return;
  }

  const beforeId = firstSymbolLayerId(map);
  const layerSpec: maplibregl.FillExtrusionLayerSpecification = {
    id: OSM_BUILDINGS_LAYER_ID,
    source: found.sourceId,
    "source-layer": found.sourceLayer,
    type: "fill-extrusion",
    minzoom: BUILDINGS_MINZOOM,
    layout: { visibility: "visible" },
    paint: {
      "fill-extrusion-color": BUILDING_SLATE,
      "fill-extrusion-height": ["get", "render_height"],
      "fill-extrusion-base": ["get", "render_min_height"],
      "fill-extrusion-opacity": GLASS_OPACITY,
      "fill-extrusion-vertical-gradient": true,
    },
  };
  try {
    if (beforeId) map.addLayer(layerSpec, beforeId);
    else map.addLayer(layerSpec);
  } catch {
    try {
      map.addLayer(layerSpec);
    } catch {
      /* ignore */
    }
  }
  enforceGroundPlaneOcclusion(map);
}

export interface MapCanvasProps {
  scene: SceneData | null;
  currentHour: number;
  /** Live nowcast lead minutes (0..360). Historical may omit. */
  stepMinutes?: number;
  eventMode?: EventMode;
  viewMode: MapViewMode;
  onViewMode: (m: MapViewMode) => void;
  forceLayer?: MapLayerId | null;
  dispatchRoutes?: DispatchRouteOverlay[] | null;
  selectedAssetId?: string | null;
  /** Map click on an asset / breach pulse (null never sent from the map: Esc / × clear it). */
  onSelectAsset?: (id: string) => void;
  /** Fly-to request (Triage click, Inspect 3D): a new nonce triggers one flyTo to that asset. */
  focusRequest?: { id: string; nonce: number; zoom?: number; pitch?: number } | null;
  /** Camera request (Demo tour): a preset view or an explicit zoom over NYC; one flight per nonce. */
  viewRequest?: { nonce: number; preset: "conus" | "tri" | "nyc"; zoom?: number; pitch?: number } | null;
  /** Committed + fully rendered Icechunk snapshot whose 37 frames are pre-loaded (Live only). */
  snapshotId?: string | null;
  /** Frames in the serving live snapshot (19 interactive / 37 full). */
  liveSteps?: number;
  /** Full-timeline pre-load progress; Play stays locked until phase === "ready". */
  onPreload?: (state: PreloadState) => void;
  /** Weather pill/panel rendered in the top-right stack (Row B). */
  weatherSlot?: ReactNode;
}

export function MapCanvas({
  scene,
  currentHour,
  stepMinutes = 0,
  eventMode = "historical",
  viewMode,
  onViewMode,
  forceLayer,
  dispatchRoutes,
  selectedAssetId = null,
  onSelectAsset,
  focusRequest = null,
  viewRequest = null,
  snapshotId = null,
  onPreload,
  liveSteps,
  weatherSlot,
}: MapCanvasProps) {
  const onSelectRef = useRef(onSelectAsset);
  onSelectRef.current = onSelectAsset;
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const overlayRef = useRef<MapboxOverlay | null>(null);
  const viewModeRef = useRef<MapViewMode>(viewMode);
  viewModeRef.current = viewMode;
  const [tooltip, setTooltip] = useState<{ x: number; y: number; html: string } | null>(null);
  const [activeLayer, setActiveLayer] = useState<MapLayerId>("flood");
  const [showGoes, setShowGoes] = useState(true);
  const [showRadarTiles, setShowRadarTiles] = useState(true);
  const [showAllAssets, setShowAllAssets] = useState(false);
  const inundatedSigRef = useRef("");
  const [show311, setShow311] = useState(false);
  const [basemapMode, setBasemapMode] = useState<BasemapMode>("satellite");
  const basemapModeRef = useRef<BasemapMode>(basemapMode);
  basemapModeRef.current = basemapMode;

  useEffect(() => {
    if (forceLayer === "flood" || forceLayer === "radar" || forceLayer === "311") setActiveLayer(forceLayer);
  }, [forceLayer]);

  const cells: FloodCell[] = scene?.flood_cells ?? [];
  const assets: ClassifiedAsset[] = scene?.assets ?? scene?.classified_assets ?? [];
  const flood = scene?.flood_overlay;
  const is3d = viewMode === "3D";
  const reports311 = useMemo(() => {
    const features = scene?.reports_311?.features ?? [];
    if (eventMode !== "historical") return features;
    const startRaw = scene?.live_status?.storm_start_iso || "2021-09-01T12:00:00-04:00";
    const startMs = Date.parse(startRaw);
    if (!Number.isFinite(startMs)) return features;
    const stormMs = startMs + stepMinutes * 60_000;
    return features.filter((feature) => {
      const raw = String(feature.properties?.created_date || "");
      if (!raw) return false;
      const stamped = /[zZ]|[+-]\d{2}:\d{2}$/.test(raw) ? raw : `${raw}-04:00`;
      const created = Date.parse(stamped);
      return Number.isFinite(created) && created <= stormMs;
    });
  }, [scene?.reports_311?.features, scene?.live_status?.storm_start_iso, eventMode, stepMinutes]);
  const dryClear = Boolean(scene?.live_status?.dry_clear);

  const topBreaches = useMemo(() => computeTopBreaches(assets, currentHour).map((row) => row.a), [assets, currentHour]);

  const sceneMode = String(scene?.live_status?.mode || scene?.meta?.mode || scene?.config?.event_id || eventMode);
  const isLive = eventMode === "live" || sceneMode === "live" || String(scene?.config?.operational_mode || "") === "live";
  /** Frame index into flood_cells series (live = 10m step index; historical = hour). */
  const frameIdx = isLive ? currentHour : currentHour;
  const compromisedCount = useMemo(
    () => (dryClear ? 0 : compromisedPoints(assets, frameIdx).length),
    [assets, frameIdx, dryClear],
  );
  const rasterBounds: RasterBounds = useMemo(() => {
    if (flood?.bounds) {
      return {
        west: Number(flood.bounds.west),
        south: Number(flood.bounds.south),
        east: Number(flood.bounds.east),
        north: Number(flood.bounds.north),
      };
    }
    return DEFAULT_BOUNDS;
  }, [flood?.bounds]);

  const layers = useMemo(() => {
    const result = [];
    const noDepth = { depthTest: false } as any;
    const b = rasterBounds;
    const bitmapBounds: [number, number, number, number] = [b.west, b.south, b.east, b.north];

    if (activeLayer === "flood" && flood?.data_uri && flood.bounds && !is3d && !dryClear) {
      result.push(
        new BitmapLayer({
          id: "flood-raster-peak",
          beforeId: OVERLAY_ANCHOR,
          image: flood.data_uri,
          bounds: bitmapBounds,
          opacity: 0.18,
          pickable: false,
          parameters: noDepth,
        }),
      );
    }

    if (activeLayer === "flood" && cells.length && !is3d && !dryClear) {
      const floodCanvas = cellsToSmoothBitmap(cells, frameIdx, "flood", rasterBounds, 512);
      if (floodCanvas) {
        result.push(
          new BitmapLayer({
            id: "flood-smooth-512",
            beforeId: OVERLAY_ANCHOR,
            image: floodCanvas,
            bounds: bitmapBounds,
            opacity: 0.82,
            pickable: false,
            parameters: noDepth,
          }),
        );
      }
    }

    // Radar/cloud are MapLibre Retina XYZ tiles (live + historical Ida CONUS) — no deck blue squares.

    if (dispatchRoutes?.length) {
      result.push(
        new PathLayer<DispatchRouteOverlay>({
          id: "flood-dispatch-routes",
          ...({ beforeId: OVERLAY_TOP_ANCHOR } as object), // interleaved-only prop, absent from PathLayer's generic typing
          data: dispatchRoutes.filter((d) => isValidStreetCenterline(d.coordinates as number[][])),
          getPath: (d) => d.coordinates as [number, number][],
          getColor: (d) => d.color,
          getWidth: 5,
          widthUnits: "pixels",
          capRounded: true,
          jointRounded: true,
          pickable: true,
        }),
      );
    }

    // Compromised arterials render ONLY via MapLibre GeoJSON (OSM/LION centerlines).
    // Legacy deck.gl PathLayer chords intentionally removed.

    // Circles only when 311 Reports is active — no stray breach / triage dots.
    if ((show311 || activeLayer === "311") && reports311.length) {
      result.push(
        new ScatterplotLayer({
          id: "nyc-311-flood-pins",
          beforeId: OVERLAY_TOP_ANCHOR,
          data: reports311,
          getPosition: (d: (typeof reports311)[number]) =>
            (d.geometry?.coordinates as [number, number]) || [0, 0],
          getFillColor: (d: (typeof reports311)[number]) =>
            d.properties?.is_catch_basin ? [20, 184, 166, 210] : [245, 158, 11, 210],
          getRadius: 55,
          radiusUnits: "meters",
          radiusMinPixels: 4,
          pickable: true,
          parameters: noDepth,
        }),
      );
    }

    return result;
  }, [
    cells,
    assets,
    flood,
    currentHour,
    activeLayer,
    is3d,
    sceneMode,
    rasterBounds,
    dispatchRoutes,
    isLive,
    frameIdx,
    show311,
    dryClear,
    reports311,
  ]);

  const syncOverlay = useCallback(() => {
    const m = mapRef.current;
    if (m?.getStyle()) ensureOverlayAnchors(m); // deck groups need their beforeId anchors to exist first
    overlayRef.current?.setProps({ layers });
    if (m?.getStyle()) raiseOverlaysAboveWeather(m);
    (window as unknown as { __deskDeckLayerIds?: string[] }).__deskDeckLayerIds = layers.map((l) => l.id);
  }, [layers]);

  useEffect(() => {
    syncOverlay();
  }, [syncOverlay]);

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;

    const map = new maplibregl.Map({
      container: containerRef.current,
      style: buildBasemapStyle(basemapModeRef.current),
      center: NYC_CENTER,
      zoom: NYC_ZOOM,
      attributionControl: {},
      pitch: viewMode === "3D" ? CITY_3D_PITCH : 0,
      bearing: viewMode === "3D" ? CITY_3D_BEARING : 0,
      maxPitch: 85,
    });

    map.on("error", (e) => {
      if (e.error?.message?.includes("style") || e.error?.message?.includes("glyphs")) {
        map.setStyle(ESRI_FALLBACK_STYLE);
      }
    });

    const overlay = new MapboxOverlay({
      interleaved: true,
      layers: [],
      onHover: (info: PickingInfo) => {
        if (info.object && info.x != null && info.y != null) {
          const o = info.object as FloodCell & ClassifiedAsset & DispatchRouteOverlay & { name?: string };
          if (o.depot_name) {
            setTooltip({
              x: info.x,
              y: info.y,
              html: `<strong>${o.depot_name}</strong><br/>${o.vehicle_id}<br/>ETA ${Number(o.eta_min).toFixed(1)} min`,
            });
            return;
          }
          const name = String(o.name ?? o.basin ?? o.id ?? "Feature");
          const depth =
            hourVal(o.h_hourly, currentHour) || hourVal(o.depth_hourly ?? o.hourly_depth_m, currentHour);
          const dbz = cellRadarDbz(o, currentHour);
          const precip = cellPrecip(o, currentHour);
          setTooltip({
            x: info.x,
            y: info.y,
            html: `<strong>${name}</strong><br/>T+${currentHour}h · Depth ${depth.toFixed(2)} m · ${dbz.toFixed(0)} dBZ · ${precip.toFixed(1)} mm/hr`,
          });
        } else {
          setTooltip(null);
        }
      },
    });

    map.addControl(overlay as unknown as maplibregl.IControl);
    map.addControl(new maplibregl.NavigationControl({ showCompass: true }), "bottom-right");
    mapRef.current = map;
    overlayRef.current = overlay;
    (window as unknown as { __floodMap?: maplibregl.Map }).__floodMap = map;

    const onStyleReady = () => {
      ensure3dBuildings(map, viewModeRef.current === "3D");
      enforceLabelStackAboveWeather(map);
      syncOverlay();
    };
    map.on("load", onStyleReady);
    map.on("styledata", () => {
      if (mountingRef.current) return;
      ensure3dBuildings(map, viewModeRef.current === "3D");
      enforceLabelStackAboveWeather(map);
    });

    return () => {
      map.remove();
      mapRef.current = null;
      overlayRef.current = null;
      delete (window as unknown as { __floodMap?: maplibregl.Map }).__floodMap;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- mount once
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    if (viewMode === "3D") {
      map.easeTo({
        pitch: CITY_3D_PITCH,
        bearing: CITY_3D_BEARING,
        zoom: Math.max(map.getZoom(), 13.8),
        center: [-74.006, 40.7128],
        duration: 750,
      });
    } else {
      map.easeTo({
        pitch: 0,
        bearing: 0,
        duration: 650,
      });
    }
    const apply = () => ensure3dBuildings(map, viewMode === "3D");
    if (map.isStyleLoaded()) apply();
    else map.once("idle", apply);
    map.once("style.load", apply);
    map.once("idle", () => ensure3dBuildings(map, viewMode === "3D"));
  }, [viewMode]);

  // Satellite | Dark basemap swap — skip mount (map already built with satellite)
  const basemapMounted = useRef(false);
  // syncOverlay changes on every scrub/Play step; keep it in a ref so ONLY a basemap change reloads the style
  // (a style reload wipes every pre-mounted cloud-step-*/radar-step-* layer).
  const syncOverlayRef = useRef(syncOverlay);
  syncOverlayRef.current = syncOverlay;
  useEffect(() => {
    if (!basemapMounted.current) {
      basemapMounted.current = true;
      return;
    }
    const map = mapRef.current;
    if (!map) return;
    map.setStyle(buildBasemapStyle(basemapMode), { diff: false });
    const restore = () => {
      ensure3dBuildings(map, viewModeRef.current === "3D");
      enforceLabelStackAboveWeather(map);
      syncOverlayRef.current();
    };
    map.once("style.load", restore);
    map.once("idle", restore);
  }, [basemapMode]);

  // ── Upfront full-timeline pre-load of BOTH modes → one pre-mounted ImageSource/RasterLayer per step ──
  // The visible mode loads first; the other mode is downloaded, decoded and mounted (transparent) right after,
  // so Historical ↔ Live is a visibility flip with no network or decode wait.
  const stackRef = useRef<FrameStack | null>(null); // the stack of the mode on screen
  const residentRef = useRef<Record<StackNs, FrameStack | null>>({ hist: null, live: null });
  const mountJobsRef = useRef<Map<string, Promise<FrameStack>>>(new Map());
  const activeStepRef = useRef<Record<StackKind, number>>({ cloud: -1, radar: -1 });
  const stepRef = useRef(currentHour);
  stepRef.current = currentHour;
  const onPreloadRef = useRef(onPreload);
  onPreloadRef.current = onPreload;
  const mountingRef = useRef(false);
  const [stackGen, setStackGen] = useState(0);
  const liveTotal = liveSteps ?? LIVE_STEPS;
  const total = isLive ? liveTotal : HIST_STEPS;
  const liveKey = snapshotId ? `live:${snapshotId}` : "";
  const stackKey = isLive ? liveKey : HIST_STACK_KEY;

  /** Download/decode (shared cache) then mount (transparent) one mode's stack; one job per key. */
  const ensureMounted = useCallback((key: string, n: number, snap: string | null, onProgress?: (r: number) => void) => {
    const ns = nsOf(key);
    const resident = residentRef.current[ns];
    const map = mapRef.current;
    if (resident?.key === key && map && stackMounted(map, resident)) return Promise.resolve(resident);
    const running = mountJobsRef.current.get(key);
    if (running) {
      if (onProgress) void decodedStack(key, n, snap, onProgress).catch(() => undefined);
      return running;
    }
    const job = (async () => {
      const stack = await decodedStack(key, n, snap, onProgress);
      const m = mapRef.current;
      if (!m) throw new Error("map not ready");
      await waitForStyle(m);
      mountingRef.current = true;
      try {
        await mountStack(m, stack, -1);
      } finally {
        mountingRef.current = false;
      }
      const old = residentRef.current[ns];
      residentRef.current[ns] = stack;
      if (old && old.key !== stack.key) evictDecoded(old); // superseded live snapshot
      return stack;
    })();
    mountJobsRef.current.set(key, job);
    void job.finally(() => mountJobsRef.current.delete(key)).catch(() => undefined);
    return job;
  }, []);

  useEffect(() => {
    let cancelled = false;
    const report = (phase: PreloadPhase, ready: number) => {
      if (cancelled) return;
      publishFrameCache(ready, total, phase);
      onPreloadRef.current?.({ phase, ready, total });
    };
    // Hide whatever the previous mode left on screen (its layers stay mounted for the next switch).
    const map = mapRef.current;
    const prev = stackRef.current;
    if (map && prev && prev.key !== stackKey && map.getStyle()) {
      const pns = nsOf(prev.key);
      for (const kind of STACK_KINDS) {
        const st = activeStepRef.current[kind];
        if (st >= 0 && map.getLayer(stepLayerId(pns, kind, st))) map.setPaintProperty(stepLayerId(pns, kind, st), "raster-opacity", 0);
      }
      stackRef.current = null;
      activeStepRef.current = { cloud: -1, radar: -1 };
    }
    const jobs: { key: string; n: number; snap: string | null; active: boolean }[] = [];
    if (stackKey) jobs.push({ key: stackKey, n: total, snap: isLive ? snapshotId : null, active: true });
    else report("idle", 0);
    const otherKey = isLive ? HIST_STACK_KEY : liveKey;
    if (otherKey) jobs.push({ key: otherKey, n: isLive ? HIST_STEPS : liveTotal, snap: isLive ? null : snapshotId, active: false });
    (async () => {
      for (const job of jobs) {
        if (cancelled) return;
        try {
          if (job.active) {
            const resident = residentRef.current[nsOf(job.key)];
            const instant = Boolean(resident && resident.key === job.key && map && stackMounted(map, resident));
            if (!instant) report("loading", DECODED.get(job.key)?.ready ?? 0);
            const stack = await ensureMounted(job.key, job.n, job.snap, instant ? undefined : (r) => report("loading", r));
            if (cancelled) return;
            stackRef.current = stack;
            activeStepRef.current = { cloud: -1, radar: -1 };
            setStackGen((g) => g + 1);
            report("ready", job.n);
          } else {
            await ensureMounted(job.key, job.n, job.snap); // background pre-warm of the other mode
          }
        } catch (err) {
          if (cancelled || (err as { name?: string })?.name === "AbortError") return;
          console.error(`forecast pre-load failed (${job.key})`, err);
          if (job.active) report("error", 0);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [stackKey, liveKey, isLive, snapshotId, total, liveTotal, ensureMounted]);

  // Style swaps (basemap toggle) drop every source/layer — re-mount both modes from the already-decoded blobs.
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const remount = () => {
      if (mountingRef.current) return;
      const missing = (Object.values(residentRef.current) as (FrameStack | null)[]).filter(
        (st): st is FrameStack => Boolean(st) && !stackMounted(map, st as FrameStack),
      );
      if (!missing.length) return;
      mountingRef.current = true;
      activeStepRef.current = { cloud: -1, radar: -1 };
      void (async () => {
        for (const st of missing) await mountStack(map, st, -1).catch(() => undefined);
      })().finally(() => {
        mountingRef.current = false;
        setStackGen((g) => g + 1);
      });
    };
    // Diffed setStyle() (basemap toggle) strips our layers without firing style.load, so also watch styledata.
    map.on("style.load", remount);
    map.on("styledata", remount);
    return () => {
      map.off("style.load", remount);
      map.off("styledata", remount);
    };
  }, []);

  // Play = flip opacities on resident layers. No network, no decode, no updateImage, no idle-wait.
  useEffect(() => {
    const map = mapRef.current;
    const stack = stackRef.current;
    if (!map || !stack || !stackMounted(map, stack)) return;
    const step = Math.max(0, Math.min(stack.total - 1, currentHour));
    // Live radar is never dry-gated (CONUS rain exists even when NYC is dry); only Historical honours the gate.
    const wantRadar =
      showRadarTiles && (isLive || !dryClear) && (activeLayer === "radar" || activeLayer === "flood" || showGoes);
    const want: Record<StackKind, boolean> = { cloud: showGoes, radar: wantRadar };
    const ns = nsOf(stack.key);
    for (const kind of STACK_KINDS) {
      const prev = activeStepRef.current[kind];
      if (prev >= 0 && prev !== step && map.getLayer(stepLayerId(ns, kind, prev))) {
        map.setPaintProperty(stepLayerId(ns, kind, prev), "raster-opacity", 0);
      }
      map.setPaintProperty(stepLayerId(ns, kind, step), "raster-opacity", want[kind] ? stepOpacity(kind) : 0);
      activeStepRef.current[kind] = step;
    }
  }, [currentHour, stackGen, isLive, showGoes, showRadarTiles, dryClear, activeLayer]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const apply = () => {
      if (!is3d || !map.getLayer(OSM_BUILDINGS_LAYER_ID)) {
        if (map.getLayer(INUNDATED_BUILDINGS_LAYER)) {
          map.setLayoutProperty(INUNDATED_BUILDINGS_LAYER, "visibility", "none");
        }
        return;
      }
      const sourceInfo = findBuildingSource(map);
      if (!sourceInfo) return;
      let rendered: maplibregl.MapGeoJSONFeature[] = [];
      try {
        rendered = map.querySourceFeatures(sourceInfo.sourceId, { sourceLayer: sourceInfo.sourceLayer });
      } catch {
        rendered = [];
      }
      const seen = new Set<string>();
      const features: GeoJSON.Feature[] = [];
      for (const feature of rendered) {
        if (features.length >= 800) break;
        const geom = feature.geometry;
        if (!geom || (geom.type !== "Polygon" && geom.type !== "MultiPolygon")) continue;
        const ring =
          geom.type === "Polygon" ? geom.coordinates[0] : geom.coordinates[0]?.[0];
        if (!ring?.length) continue;
        let lon = 0;
        let lat = 0;
        const n = Math.min(ring.length, 8);
        for (let i = 0; i < n; i++) {
          lon += Number(ring[i][0]);
          lat += Number(ring[i][1]);
        }
        lon /= n;
        lat /= n;
        const key = `${lon.toFixed(4)},${lat.toFixed(4)}`;
        if (seen.has(key)) continue;
        seen.add(key);
        let depth = 0;
        let best = 0.02;
        for (const cell of cells) {
          const dLon = cell.lon - lon;
          const dLat = cell.lat - lat;
          const dist = dLon * dLon + dLat * dLat;
          if (dist < best) {
            best = dist;
            depth = hourVal(cell.h_hourly, frameIdx);
          }
        }
        if (depth <= 0.15) continue;
        const height = Number(feature.properties?.render_height ?? feature.properties?.height ?? 14);
        features.push({
          type: "Feature",
          geometry: geom,
          properties: {
            render_height: height,
            render_min_height: Number(feature.properties?.render_min_height ?? 0),
            flood_depth: depth,
          },
        });
      }
      const fc = { type: "FeatureCollection" as const, features };
      // Only push data when the footprint set / tiers changed: this also runs on "idle" (building tiles finished
      // loading after a camera move), and an unconditional setData there would re-trigger idle forever.
      const sig = features
        .map((f) => `${(f.geometry as GeoJSON.Polygon).coordinates?.[0]?.[0]?.join(",")}:${Math.round(Number(f.properties?.flood_depth) * 10)}`)
        .join("|");
      if (!map.getSource(INUNDATED_BUILDINGS_SOURCE)) {
        map.addSource(INUNDATED_BUILDINGS_SOURCE, { type: "geojson", data: fc });
        inundatedSigRef.current = sig;
      } else if (sig !== inundatedSigRef.current) {
        (map.getSource(INUNDATED_BUILDINGS_SOURCE) as maplibregl.GeoJSONSource).setData(fc);
        inundatedSigRef.current = sig;
      }
      const prev = map.getLayer(INUNDATED_BUILDINGS_LAYER);
      if (prev && prev.type !== "fill") map.removeLayer(INUNDATED_BUILDINGS_LAYER); // pre-glass extrusion version
      if (!map.getLayer(INUNDATED_BUILDINGS_LAYER)) {
        // Flood-tier footprints at ground level, seen *through* the 0.48 glass extrusions (an opaque same-footprint
        // extrusion z-fights the OSM building and buried everything). Same 13→14 fade as the skyline: no pop-in.
        map.addLayer({
          id: INUNDATED_BUILDINGS_LAYER,
          type: "fill",
          source: INUNDATED_BUILDINGS_SOURCE,
          minzoom: BUILDINGS_MINZOOM,
          paint: {
            "fill-color": ["step", ["get", "flood_depth"], "#a16207", ROAD_CLOSURE_M, "#d97706", 0.5, "#e11d48"],
            "fill-opacity": ["interpolate", ["linear"], ["zoom"], BUILDINGS_MINZOOM, 0, BUILDINGS_FULLZOOM, 0.4],
            "fill-outline-color": "rgba(9,13,22,0.6)",
          },
        });
      }
      const vis = features.length ? "visible" : "none";
      if (map.getLayoutProperty(INUNDATED_BUILDINGS_LAYER, "visibility") !== vis) {
        map.setLayoutProperty(INUNDATED_BUILDINGS_LAYER, "visibility", vis);
      }
      raiseOverlaysAboveWeather(map);
    };
    let cancelled = false;
    void waitForStyle(map)
      .then(() => {
        if (!cancelled) apply();
      })
      .catch(() => undefined);
    const onIdle = () => {
      if (!cancelled && is3d) apply();
    };
    if (is3d) map.on("idle", onIdle);
    return () => {
      cancelled = true;
      map.off("idle", onIdle);
    };
  }, [is3d, cells, frameIdx]);

  // Dual-line chokepoints: dark casing + amber/crimson centerline (≥0.30 m only)
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const roads = dryClear
      ? []
      : (assets || []).filter(
          (a) =>
            (a.type || "") === "road" &&
            isValidStreetCenterline(a.path as number[][] | undefined) &&
            hourVal(a.depth_hourly, frameIdx) >= ROAD_CLOSURE_M,
        );
    const fc = {
      type: "FeatureCollection" as const,
      features: roads.map((a) => {
        const d = hourVal(a.depth_hourly, frameIdx);
        return {
          type: "Feature" as const,
          geometry: { type: "LineString" as const, coordinates: a.path as number[][] },
          properties: {
            id: a.id,
            name: a.name,
            depth_m: d,
            severity: d > 0.5 ? "crimson" : "amber",
          },
        };
      }),
    };
    const in3d = viewMode === "3D";
    const casingW = in3d ? 10 : 8;
    const coreW = in3d ? 5 : 3.5;
    const apply = () => {
      try {
        if (map.getLayer("compromised-roads-vector")) {
          try {
            map.removeLayer("compromised-roads-vector");
          } catch {
            /* ignore */
          }
        }
        if (!map.getSource(COMPROMISED_ROADS_SOURCE)) {
          map.addSource(COMPROMISED_ROADS_SOURCE, { type: "geojson", data: fc });
        } else {
          (map.getSource(COMPROMISED_ROADS_SOURCE) as maplibregl.GeoJSONSource).setData(fc);
        }
        if (!map.getLayer(COMPROMISED_ROADS_CASING)) {
          map.addLayer({
            id: COMPROMISED_ROADS_CASING,
            type: "line",
            source: COMPROMISED_ROADS_SOURCE,
            minzoom: LOCAL_MINZOOM,
            layout: { "line-cap": "round", "line-join": "round", visibility: "visible" },
            paint: {
              "line-width": casingW,
              "line-opacity": 0.92,
              "line-color": OVERLAY_HALO,
              "line-blur": 0.15,
            },
          });
        }
        if (!map.getLayer(COMPROMISED_ROADS_LAYER)) {
          map.addLayer({
            id: COMPROMISED_ROADS_LAYER,
            type: "line",
            source: COMPROMISED_ROADS_SOURCE,
            minzoom: LOCAL_MINZOOM,
            layout: { "line-cap": "round", "line-join": "round", visibility: "visible" },
            paint: {
              "line-width": coreW,
              "line-opacity": 0.98,
              "line-color": [
                "match",
                ["get", "severity"],
                "crimson",
                ROAD_CRIMSON,
                ROAD_AMBER,
              ],
            },
          });
        }
        // Always keep flooded arterials visible in 3D (bold enough to read between buildings).
        const vis = roads.length ? "visible" : "none";
        map.setLayoutProperty(COMPROMISED_ROADS_CASING, "visibility", vis);
        map.setLayoutProperty(COMPROMISED_ROADS_LAYER, "visibility", vis);
        if (map.getPaintProperty(COMPROMISED_ROADS_CASING, "line-width") !== casingW) {
          map.setPaintProperty(COMPROMISED_ROADS_CASING, "line-width", casingW);
          map.setPaintProperty(COMPROMISED_ROADS_LAYER, "line-width", coreW);
        }
        // One idempotent stack (arterials are already below labels + glass skyline in it): no per-tick moveLayer.
        raiseOverlaysAboveWeather(map);
      } catch {
        /* style race */
      }
    };
    let cancelled = false;
    void waitForStyle(map)
      .then(() => {
        if (!cancelled) apply();
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [assets, frameIdx, dryClear, viewMode]);

  // Compromised assets, decision-grade hierarchy (all updated in place with setData — no layer teardown per tick):
  //   zoom < 9.5        nothing local (CONUS / regional weather stays clean)
  //   9.5 – 12.5        translucent risk clusters "count · max depth" + small singletons + Top-8 breach pulses
  //   ≥ 12.5            critical lifelines only (hospital / substation / subway / tunnel-bridge approach) with
  //                     icons + severity rings; every compromised asset only with "Show all"
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const pts = dryClear ? [] : compromisedPoints(assets, frameIdx);
    const toFeature = (p: CompromisedPoint) => ({
      type: "Feature" as const,
      geometry: { type: "Point" as const, coordinates: [p.lon, p.lat] },
      properties: { id: p.id, name: p.name, depth_m: p.depth, severity: p.severity, kind: p.kind },
    });
    const clusterFc = { type: "FeatureCollection" as const, features: pts.map(toFeature) };
    const pointFc = {
      type: "FeatureCollection" as const,
      features: pts.filter((p) => showAllAssets || p.kind !== "other").map(toFeature),
    };
    const apply = () => {
      try {
        ensureLifelineIcons(map);
        if (!map.getSource(COMPROMISED_CLUSTER_SOURCE)) {
          map.addSource(COMPROMISED_CLUSTER_SOURCE, {
            type: "geojson",
            data: clusterFc,
            cluster: true,
            clusterRadius: 46,
            clusterMaxZoom: 14,
            clusterProperties: { max_depth: ["max", ["get", "depth_m"]] },
          });
        } else {
          (map.getSource(COMPROMISED_CLUSTER_SOURCE) as maplibregl.GeoJSONSource).setData(clusterFc);
        }
        if (!map.getSource(COMPROMISED_ASSETS_SOURCE)) {
          map.addSource(COMPROMISED_ASSETS_SOURCE, { type: "geojson", data: pointFc });
        } else {
          (map.getSource(COMPROMISED_ASSETS_SOURCE) as maplibregl.GeoJSONSource).setData(pointFc);
        }
        const sev = (depthExpr: maplibregl.ExpressionSpecification): maplibregl.ExpressionSpecification => [
          "step",
          depthExpr,
          ASSET_CYAN,
          ROAD_CLOSURE_M,
          ROAD_AMBER,
          0.5,
          ROAD_CRIMSON,
        ];
        if (!map.getLayer(COMPROMISED_CLUSTERS)) {
          map.addLayer({
            id: COMPROMISED_CLUSTERS,
            type: "circle",
            source: COMPROMISED_CLUSTER_SOURCE,
            minzoom: LOCAL_MINZOOM,
            maxzoom: STREET_MINZOOM,
            filter: ["has", "point_count"],
            paint: {
              "circle-radius": ["step", ["get", "point_count"], 13, 10, 17, 50, 22, 150, 28],
              "circle-color": sev(["get", "max_depth"]),
              "circle-opacity": 0.22,
              "circle-stroke-color": sev(["get", "max_depth"]),
              "circle-stroke-width": 1.5,
              "circle-stroke-opacity": 0.85,
            },
          });
        }
        if (!map.getLayer(COMPROMISED_CLUSTER_BADGE)) {
          map.addLayer({
            id: COMPROMISED_CLUSTER_BADGE,
            type: "symbol",
            source: COMPROMISED_CLUSTER_SOURCE,
            minzoom: LOCAL_MINZOOM,
            maxzoom: STREET_MINZOOM,
            filter: ["has", "point_count"],
            layout: {
              "text-field": [
                "concat",
                ["to-string", ["get", "point_count"]],
                " · ",
                ["number-format", ["get", "max_depth"], { "max-fraction-digits": 1, "min-fraction-digits": 1 }],
                "m",
              ],
              "text-font": ["Noto Sans Regular"],
              "text-size": 11,
              "text-allow-overlap": true,
              "text-ignore-placement": true,
            },
            paint: { "text-color": "#f8fafc", "text-halo-color": OVERLAY_HALO, "text-halo-width": 1.4 },
          });
        }
        if (!map.getLayer(COMPROMISED_CLUSTER_SINGLE)) {
          map.addLayer({
            id: COMPROMISED_CLUSTER_SINGLE,
            type: "circle",
            source: COMPROMISED_CLUSTER_SOURCE,
            minzoom: LOCAL_MINZOOM,
            maxzoom: STREET_MINZOOM,
            filter: ["!", ["has", "point_count"]],
            paint: {
              "circle-radius": 3,
              "circle-color": sev(["get", "depth_m"]),
              "circle-opacity": 0.75,
            },
          });
        }
        if (!map.getLayer(COMPROMISED_ASSETS_HALO)) {
          map.addLayer({
            id: COMPROMISED_ASSETS_HALO,
            type: "circle",
            source: COMPROMISED_ASSETS_SOURCE,
            minzoom: STREET_MINZOOM,
            paint: {
              "circle-radius": ["case", ["==", ["get", "kind"], "other"], 4, 12],
              "circle-color": ["case", ["==", ["get", "kind"], "other"], sev(["get", "depth_m"]), OVERLAY_HALO],
              "circle-opacity": ["case", ["==", ["get", "kind"], "other"], 0.7, 0.88],
              "circle-stroke-color": sev(["get", "depth_m"]),
              "circle-stroke-width": ["case", ["==", ["get", "kind"], "other"], 0, 2],
              "circle-stroke-opacity": 0.9,
            },
          });
        }
        if (!map.getLayer(LIFELINE_ICONS)) {
          map.addLayer({
            id: LIFELINE_ICONS,
            type: "symbol",
            source: COMPROMISED_ASSETS_SOURCE,
            minzoom: STREET_MINZOOM,
            filter: ["!=", ["get", "kind"], "other"],
            layout: {
              "icon-image": ["concat", "lifeline-", ["get", "kind"]],
              "icon-allow-overlap": true,
              "icon-ignore-placement": true,
            },
          });
        }
        raiseOverlaysAboveWeather(map);
      } catch (e) {
        console.warn("compromised-assets layers:", e);
      }
    };
    let cancelled = false;
    void waitForStyle(map)
      .then(() => {
        if (!cancelled) apply();
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [assets, frameIdx, dryClear, showAllAssets]);

  // Top-8 breach pulses: DOM markers keyed by asset id and updated in place (re-creating them every tick restarted
  // the CSS animation = strobing). Hidden below LOCAL_MINZOOM via the container's zoom class.
  const breachMarkersRef = useRef<Map<string, maplibregl.Marker>>(new Map());
  useEffect(() => {
    const map = mapRef.current;
    const live = breachMarkersRef.current;
    const want = new Map<string, ClassifiedAsset>();
    if (map && !dryClear) for (const a of topBreaches) if (a.lon != null && a.lat != null) want.set(a.id, a);
    for (const [id, m] of live) {
      if (!want.has(id)) {
        m.remove();
        live.delete(id);
      }
    }
    for (const [id, a] of want) {
      const d = hourVal(a.depth_hourly ?? a.hourly_depth_m, frameIdx);
      const color = d > 0.5 ? ROAD_CRIMSON : d >= ROAD_CLOSURE_M ? ROAD_AMBER : ASSET_CYAN;
      let m = live.get(id);
      if (!m) {
        const el = document.createElement("div");
        el.className = "breach-pulse";
        el.dataset.assetId = id;
        el.setAttribute("role", "button");
        el.addEventListener("click", (ev) => {
          ev.stopPropagation(); // not a map click
          onSelectRef.current?.(id);
        });
        m = new maplibregl.Marker({ element: el, pitchAlignment: "map" })
          .setLngLat([Number(a.lon), Number(a.lat)]) // ClassifiedAsset lon/lat → MapLibre [lng, lat]
          .addTo(map!);
        live.set(id, m);
      }
      const el = m.getElement();
      if (el.style.getPropertyValue("--breach-color") !== color) el.style.setProperty("--breach-color", color);
      el.title = `${a.name || a.id} · ${d.toFixed(2)} m`;
      el.classList.toggle("is-selected", id === selectedAssetId);
    }
  }, [topBreaches, frameIdx, dryClear, selectedAssetId]);

  // Selection highlight ring (MapLibre layer above every asset mark; updated in place).
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const a = selectedAssetId ? assets.find((x) => x.id === selectedAssetId) : undefined;
    const fc = {
      type: "FeatureCollection" as const,
      features:
        a && a.lon != null && a.lat != null
          ? [
              {
                type: "Feature" as const,
                geometry: { type: "Point" as const, coordinates: [Number(a.lon), Number(a.lat)] },
                properties: { id: a.id },
              },
            ]
          : [],
    };
    let cancelled = false;
    void waitForStyle(map)
      .then(() => {
        if (cancelled) return;
        try {
          const src = map.getSource(SELECTED_ASSET_SOURCE) as maplibregl.GeoJSONSource | undefined;
          if (src) src.setData(fc);
          else map.addSource(SELECTED_ASSET_SOURCE, { type: "geojson", data: fc });
          if (!map.getLayer(SELECTED_ASSET_RING)) {
            map.addLayer({
              id: SELECTED_ASSET_RING,
              type: "circle",
              source: SELECTED_ASSET_SOURCE,
              minzoom: LOCAL_MINZOOM,
              paint: {
                "circle-radius": ["interpolate", ["linear"], ["zoom"], LOCAL_MINZOOM, 11, 15, 19],
                "circle-color": "rgba(0,0,0,0)",
                "circle-stroke-color": "#f8fafc",
                "circle-stroke-width": 3,
                "circle-stroke-opacity": 0.95,
              },
            });
            raiseOverlaysAboveWeather(map);
          }
        } catch (e) {
          console.warn("selected-asset ring:", e);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [selectedAssetId, assets]);

  // Clicks: assets select; zoom 9.5–12.5 cluster badges fly in to CLUSTER_FLY_ZOOM so their lifelines expand.
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const onAsset = (e: maplibregl.MapLayerMouseEvent) => {
      const id = e.features?.[0]?.properties?.id;
      if (id != null) onSelectRef.current?.(String(id));
    };
    const onCluster = (e: maplibregl.MapLayerMouseEvent) => {
      const f = e.features?.[0];
      if (!f || f.geometry.type !== "Point") return;
      const [lng, lat] = f.geometry.coordinates as [number, number];
      map.flyTo({ center: [lng, lat], zoom: Math.max(CLUSTER_FLY_ZOOM, map.getZoom()), duration: 900, essential: true });
    };
    const pointer = () => {
      map.getCanvas().style.cursor = "pointer";
    };
    const unpointer = () => {
      map.getCanvas().style.cursor = "";
    };
    const clusterLayers = [COMPROMISED_CLUSTERS, COMPROMISED_CLUSTER_BADGE];
    for (const id of SELECTABLE_LAYERS) map.on("click", id, onAsset);
    for (const id of clusterLayers) map.on("click", id, onCluster);
    for (const id of [...SELECTABLE_LAYERS, ...clusterLayers]) {
      map.on("mouseenter", id, pointer);
      map.on("mouseleave", id, unpointer);
    }
    return () => {
      for (const id of SELECTABLE_LAYERS) map.off("click", id, onAsset);
      for (const id of clusterLayers) map.off("click", id, onCluster);
      for (const id of [...SELECTABLE_LAYERS, ...clusterLayers]) {
        map.off("mouseenter", id, pointer);
        map.off("mouseleave", id, unpointer);
      }
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !viewRequest) return;
    const preset = {
      conus: { center: CONUS_CENTER, zoom: ZOOM_CONUS },
      tri: { center: NYC_CENTER, zoom: ZOOM_TRISTATE },
      nyc: { center: NYC_CENTER, zoom: ZOOM_NYC },
    }[viewRequest.preset];
    map.flyTo({
      center: preset.center as [number, number],
      zoom: viewRequest.zoom ?? preset.zoom,
      pitch: viewRequest.pitch ?? 0,
      bearing: 0,
      duration: 1600,
      essential: true,
    });
  }, [viewRequest?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  // Fly-to requests (Triage row click / Inspect 3D Block): one flyTo per nonce.
  const assetsRef = useRef(assets);
  assetsRef.current = assets;
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !focusRequest) return;
    const a = assetsRef.current.find((x) => x.id === focusRequest.id);
    if (!a || a.lon == null || a.lat == null) return;
    map.flyTo({
      center: [Number(a.lon), Number(a.lat)],
      zoom: focusRequest.zoom ?? FOCUS_ZOOM,
      ...(focusRequest.pitch != null ? { pitch: focusRequest.pitch } : {}),
      duration: 1400,
      essential: true,
    });
  }, [focusRequest?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(
    () => () => {
      for (const m of breachMarkersRef.current.values()) m.remove();
      breachMarkersRef.current.clear();
    },
    [],
  );

  // Zoom class on the map container: CSS hides local DOM overlays (breach pulses) at national/regional zoom.
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const sync = () => {
      const local = map.getZoom() >= LOCAL_MINZOOM;
      map.getContainer().classList.toggle("map-zoom-national", !local);
    };
    sync();
    map.on("zoom", sync);
    return () => {
      map.off("zoom", sync);
    };
  }, []);

  const layerBtns: { id: MapLayerId; label: string }[] = [
    { id: "flood", label: "Flood Depth" },
    { id: "radar", label: "Radar & Precip" },
    { id: "311", label: "311 Reports" },
  ];

  return (
    <div className="absolute inset-0">
      <div ref={containerRef} className="h-full w-full" role="application" aria-label="Flood map" />

      <div className="pointer-events-auto absolute left-3 top-24 z-30 space-y-2">
        <div className="desk-glass rounded-lg px-2 py-1.5">
          <p className="mb-1 font-mono text-[9px] uppercase tracking-wider text-slate-500">Map layers</p>
          <div className="flex flex-col gap-1">
            {layerBtns.map((b) => (
              <button
                key={b.id}
                type="button"
                className={`desk-seg-btn text-left ${activeLayer === b.id ? "!bg-cyan-500/20" : ""}`}
                data-active={activeLayer === b.id}
                onClick={() => {
                  setActiveLayer(b.id);
                  if (b.id === "311") setShow311(true);
                }}
              >
                {b.label}
              </button>
            ))}
            {isLive ? (
              <>
                <button
                  type="button"
                  className={`desk-seg-btn text-left ${showGoes ? "!bg-sky-500/20" : ""}`}
                  data-active={showGoes}
                  onClick={() => setShowGoes((v) => !v)}
                >
                  Live GOES Cloud Cover
                </button>
                <button
                  type="button"
                  className={`desk-seg-btn text-left ${showRadarTiles ? "!bg-emerald-500/20" : ""}`}
                  data-active={showRadarTiles}
                  onClick={() => setShowRadarTiles((v) => !v)}
                >
                  StormScope Radar
                </button>
              </>
            ) : null}
          </div>
        </div>
        <div className="desk-glass rounded-lg px-2 py-1.5 font-mono text-[10px] text-slate-200" data-tour="kpi-strip">
          <p className="text-[9px] uppercase tracking-wider text-slate-500">
            Compromised @ {isLive ? `+${stepMinutes}m` : `+${stepMinutes}m`}
          </p>
          {scene?.loss?.total_musd != null ? (
            <p data-testid="kpi-loss">Est. loss ${Math.round(Number(scene.loss.total_musd))}M</p>
          ) : null}
          <p>Top breaches {dryClear ? 0 : topBreaches.length}</p>
          <p data-testid="compromised-assets-count">Compromised assets {compromisedCount}</p>
          <p>
            Flooded arterials{" "}
            {dryClear
              ? 0
              : assets.filter(
                  (a) =>
                    (a.type || "") === "road" &&
                    isValidStreetCenterline(a.path as number[][] | undefined) &&
                    hourVal(a.depth_hourly, frameIdx) >= ROAD_CLOSURE_M,
                ).length}
          </p>
          {dryClear ? <p className="text-emerald-300/90">Live dry gate · 0.00 in/hr</p> : null}
          <p className="text-slate-500" data-testid="reports-311-count">
            311 reports {reports311.length}
          </p>
          <button
            type="button"
            className={`pointer-events-auto mt-1 rounded border px-1.5 py-0.5 text-[9px] ${showAllAssets ? "border-cyan-400/60 text-cyan-200" : "border-slate-600 text-slate-400"}`}
            aria-pressed={showAllAssets}
            data-testid="show-all-assets"
            title="Street zoom (≥ 12.5) shows only critical lifelines by default"
            onClick={() => setShowAllAssets((v) => !v)}
          >
            {showAllAssets ? "Lifelines only" : `Show all ${compromisedCount} assets`}
          </button>
        </div>
      </div>

      {/* Unified top-right stack: Row A controls, Row B weather — never overlap */}
      <div
        className="pointer-events-none absolute right-3 top-20 z-30 flex flex-col items-end gap-3"
        data-testid="map-top-right-stack"
      >
        <div className="pointer-events-auto flex flex-wrap items-center justify-end gap-2" data-testid="map-controls-row">
          <div
            className="desk-seg !gap-0 overflow-hidden rounded-lg border border-slate-700/80 bg-slate-950/95 shadow-xl backdrop-blur-md"
            role="group"
            aria-label="Basemap"
          >
            {(
              [
                { id: "satellite" as const, label: "Satellite" },
                { id: "dark" as const, label: "Dark" },
              ] as const
            ).map((b) => (
              <button
                key={b.id}
                type="button"
                className={`desk-seg-btn px-2.5 py-1.5 font-mono text-[10px] ${
                  basemapMode === b.id ? "!bg-amber-500/25 text-amber-100" : "text-slate-300"
                }`}
                data-active={basemapMode === b.id}
                data-testid={`basemap-${b.id}`}
                aria-pressed={basemapMode === b.id}
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  setBasemapMode(b.id);
                }}
              >
                {b.label}
              </button>
            ))}
          </div>
          <div
            className="desk-seg !gap-0 overflow-hidden rounded-lg border border-slate-700/80 bg-slate-950/95 shadow-xl backdrop-blur-md"
            role="group"
            aria-label="2D or 3D map"
          >
            {(["2D", "3D"] as MapViewMode[]).map((m) => (
              <button
                key={m}
                type="button"
                className={`desk-seg-btn min-w-[3.25rem] px-3 py-1.5 text-center font-mono text-[11px] ${
                  viewMode === m ? "!bg-cyan-500/25 text-cyan-100" : "text-slate-300"
                }`}
                data-active={viewMode === m}
                data-testid={`viewmode-${m}`}
                aria-pressed={viewMode === m}
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  onViewMode(m);
                }}
              >
                {m}
              </button>
            ))}
          </div>
          <div
            className="desk-seg !gap-0 overflow-hidden rounded-lg border border-slate-700/80 bg-slate-950/95 shadow-xl backdrop-blur-md"
            role="group"
            aria-label="Quick zoom"
          >
            {(
              [
                { id: "conus", label: "CONUS", zoom: ZOOM_CONUS, center: CONUS_CENTER },
                { id: "tri", label: "Tri-State", zoom: ZOOM_TRISTATE, center: NYC_CENTER },
                { id: "nyc", label: "NYC", zoom: ZOOM_NYC, center: NYC_CENTER },
              ] as const
            ).map((z) => (
              <button
                key={z.id}
                type="button"
                className="desk-seg-btn px-2.5 py-1.5 font-mono text-[10px] text-slate-300"
                data-testid={`frame-view-${z.id}`}
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  const map = mapRef.current;
                  if (!map) return;
                  map.easeTo({
                    center: z.center,
                    zoom: z.zoom,
                    pitch: z.id === "nyc" && viewMode === "3D" ? CITY_3D_PITCH : 0,
                    bearing: z.id === "nyc" && viewMode === "3D" ? CITY_3D_BEARING : 0,
                    duration: 700,
                  });
                }}
              >
                {z.label}
              </button>
            ))}
          </div>
        </div>
        {weatherSlot ? (
          <div className="pointer-events-auto w-[min(26rem,calc(100vw-1.5rem))]" data-testid="weather-slot">
            {weatherSlot}
          </div>
        ) : null}
      </div>

      {activeLayer === "radar" ? (
        <div className="pointer-events-none absolute bottom-28 left-3 z-30 desk-glass rounded-lg px-3 py-2 font-mono text-[10px] text-slate-200">
          <p className="mb-1 text-[9px] uppercase tracking-wider text-slate-500">
            StormScope Plasma · T+{currentHour}h · &lt;15 dBZ clear
          </p>
          <div className="flex items-center gap-2">
            <span className="inline-block h-2 w-4 rounded-sm" style={{ background: "#3b0f70" }} /> 15
            <span className="inline-block h-2 w-4 rounded-sm" style={{ background: "#9c2981" }} /> 24
            <span className="inline-block h-2 w-4 rounded-sm" style={{ background: "#de4968" }} /> 34
            <span className="inline-block h-2 w-4 rounded-sm" style={{ background: "#f97316" }} /> 46
            <span className="inline-block h-2 w-4 rounded-sm" style={{ background: "#fde047" }} /> 58+
          </div>
        </div>
      ) : null}

      {tooltip ? (
        <div
          className="map-tooltip absolute z-50"
          style={{ left: tooltip.x + 12, top: tooltip.y + 12 }}
          dangerouslySetInnerHTML={{ __html: tooltip.html }}
        />
      ) : null}
    </div>
  );
}
