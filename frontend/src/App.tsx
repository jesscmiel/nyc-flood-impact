import { useCallback, useEffect, useMemo, useState } from "react";
import { MapCanvas, type PreloadState } from "@/components/MapCanvas";
import { TimelineBar } from "@/components/TimelineBar";
import { TopBar } from "@/components/TopBar";
import { WeatherWidget } from "@/components/WeatherWidget";
import { AssetInspector } from "@/components/AssetInspector";
import { topBreaches } from "@/lib/assets";
import { CosmosDrawer } from "@/components/drawers/CosmosDrawer";
import { DispatchDrawer } from "@/components/drawers/DispatchDrawer";
import { TriageDrawer } from "@/components/drawers/TriageDrawer";
import { ValidationDrawer } from "@/components/drawers/ValidationDrawer";
import { useScene } from "@/hooks/useScene";
import { useTimeline } from "@/hooks/useTimeline";
import { fetchHealth, fetchNowcastStatus, reloadNowcast, type NowcastStatus } from "@/lib/api";
import type {
  DispatchRouteOverlay,
  DrawerId,
  EventMode,
  MapLayerId,
  MapViewMode,
  Quantile,
  ScenarioId,
  SewerClog,
} from "@/lib/types";

export default function App() {
  const [eventMode, setEventMode] = useState<EventMode>("live");
  const [scenario, setScenario] = useState<ScenarioId>("S01");
  const [quantile, setQuantile] = useState<Quantile>("P50");
  const [sewer, setSewer] = useState<SewerClog>(0);
  const [assimilate, setAssimilate] = useState(true);
  const [openDrawer, setOpenDrawer] = useState<DrawerId | null>(null);
  const [mapMode, setMapMode] = useState<MapViewMode>("2D");
  const [gpu, setGpu] = useState<string | undefined>();
  const [forceLayer, setForceLayer] = useState<MapLayerId | null>(null);
  const [dispatchRoutes, setDispatchRoutes] = useState<DispatchRouteOverlay[] | null>(null);
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(null);
  /** One flyTo per nonce (Triage click / Inspect 3D Block); map clicks select without moving the camera. */
  const [focusRequest, setFocusRequest] = useState<{ id: string; nonce: number; zoom?: number; pitch?: number } | null>(
    null,
  );
  const selectFromList = useCallback((id: string | null) => {
    setSelectedAssetId(id);
    if (id) setFocusRequest((cur) => ({ id, nonce: (cur?.nonce ?? 0) + 1, zoom: 14.5 }));
  }, []);
  const [nowcast, setNowcast] = useState<NowcastStatus | null>(null);
  const [preload, setPreload] = useState<PreloadState>({ phase: "idle", ready: 0, total: 37 });
  const [reloadPhase, setReloadPhase] = useState<string | null>(null);
  /** Snapshot id handed to the map only once its frames are fully rendered (state "ready"). */
  const [readySnapshot, setReadySnapshot] = useState<string | null>(null);
  /** t=0 (observation anchor) of the snapshot the map is actually showing. */
  const [readyT0, setReadyT0] = useState<string | null>(null);
  const [reloadError, setReloadError] = useState<string | null>(null);

  const liveSteps = nowcast?.n_steps && nowcast.n_steps > 1 ? nowcast.n_steps : 37;
  const timeline = useTimeline({
    liveSteps,
    mode: eventMode,
    initialHour: 0,
    initialStepMinutes: 0,
  });
  const eventId = eventMode === "live" ? "live" : "ida_2021";
  const onPreload = useCallback((state: PreloadState) => setPreload(state), []);

  useEffect(() => {
    if (nowcast?.snapshot_id && nowcast.state === "ready" && !nowcast.running) {
      setReadySnapshot(nowcast.snapshot_id);
      setReadyT0(nowcast.t0_utc || nowcast.observation_window?.t0_utc || null);
    }
  }, [nowcast?.snapshot_id, nowcast?.state, nowcast?.running, nowcast?.t0_utc, nowcast?.observation_window?.t0_utc]);

  useEffect(() => {
    if (eventMode !== "live") return;
    let stop = false;
    const pull = () => {
      fetchNowcastStatus()
        .then((status) => {
          if (!stop) setNowcast(status);
        })
        .catch(() => undefined);
    };
    pull();
    const id = window.setInterval(pull, 1500);
    return () => {
      stop = true;
      window.clearInterval(id);
    };
  }, [eventMode]);

  const preloading = preload.phase === "loading" || preload.phase === "mounting";
  const reloadBusy = Boolean(
    nowcast?.running || (nowcast?.state && nowcast.state !== "ready" && nowcast.state !== "idle") || preloading,
  );
  // Play unlocks only when 100% of frames are decoded AND mounted as GPU layers.
  const playLocked = reloadBusy || preload.phase !== "ready";
  const reloadLive = useCallback(async () => {
    setReloadError(null);
    setReloadPhase("Fetching latest GOES-19/MRMS scan");
    setNowcast((cur) => ({ ...(cur || {}), state: "fetching_obs", running: true, progress_pct: 3 }));
    try {
      const before = nowcast?.snapshot_id ?? null;
      const status = await reloadNowcast();
      setNowcast(status);
      setReloadPhase("StormScope GPU");
      // Poll until the new Icechunk snapshot is committed + rendered; MapCanvas then pre-loads all 37 frames.
      for (let i = 0; i < 1800; i++) {  // real StormScope rollout takes ~20 min on the RTX 4090
        const st = await fetchNowcastStatus();
        setNowcast(st);
        if (!st.running) {
          if (st.error) setReloadError(`Update Live Forecast failed: ${st.error}`);
          else if (st.snapshot_id && st.snapshot_id !== before) timeline.setHour(0); // jump to the new t=0
          return;
        }
        setReloadPhase(st.state === "rendering_frames" ? "Rendering frames" : `StormScope GPU ${st.progress_pct ?? 0}%${st.tiles_total ? ` · tile ${Math.min((st.tiles_done ?? 0) + 1, st.tiles_total)}/${st.tiles_total}` : ""}`);
        await new Promise((r) => window.setTimeout(r, 1500));
      }
    } catch (e) {
      setReloadError(`Update Live Forecast failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setReloadPhase(null);
    }
  }, [nowcast?.snapshot_id, timeline.setHour]);

  const preloadPill = useMemo(() => {
    if (!preloading) return null;
    return `Pre-loading forecast: ${preload.ready}/${preload.total} frames ready${
      preload.phase === "mounting" ? " · mounting GPU layers" : ""
    }`;
  }, [preloading, preload]);

  const modelBadge = useMemo(() => {
    if (eventMode !== "live") return null;
    const inf = nowcast?.inference;
    if (nowcast?.error && !nowcast.running) {
      return { label: "Earth-2 inference FAILED", title: nowcast.error, tone: "error" as const };
    }
    if (!inf) return { label: "Earth-2: no model run yet", title: "Click Update Live Forecast", tone: "none" as const };
    if (!inf.real_model) {
      return { label: "SYNTHETIC — not a model forecast", title: nowcast?.engine || "synthetic", tone: "synthetic" as const };
    }
    const gpu = (inf.device_name || "GPU").replace("NVIDIA GeForce ", "");
    const cls = (inf.goes_model_class || "").split(".").pop();
    return {
      label: `Earth-2 ${cls} · ${inf.coverage ?? inf.model_name}${inf.tile_count ? ` · ${inf.tile_count} tiles` : ""} · ${gpu} · ${inf.total_s?.toFixed(0)}s`,
      title: [
        `${inf.goes_model_class} + ${inf.mrms_model_class}`,
        `${inf.coverage ?? ""} — ${inf.tile_count ?? 1}/${inf.tiles_planned ?? 1} tiles${inf.tiles_failed?.length ? ` (${inf.tiles_failed.length} FAILED)` : ""}`,
        ...(inf.tiles ?? []).map((t) => `  ${t.anchor ? "★" : "·"} ${t.name}: ${t.rollout_s}s (${t.per_step_s}s/step)`),
        `VRAM peak ${inf.vram_peak_gb} GB → ${inf.vram_after_release_gb} GB after release`,
        `variant ${inf.model_name} (${inf.precision}) on ${inf.device} ${inf.device_name}`,
        `checkpoint ${inf.checkpoint}`,
        `IC t0 ${inf.t0_utc}`,
        `${inf.n_steps} steps · load ${inf.load_s}s · fetch ${inf.fetch_s}s · rollout ${inf.rollout_s}s (${inf.per_step_s}s/step)`,
      ].join("\n"),
      tone: "real" as const,
    };
  }, [eventMode, nowcast]);

  const icechunkLabel = useMemo(() => {
    if (eventMode !== "live") return null;
    const t0 = readyT0 || nowcast?.t0_utc || nowcast?.observation_window?.t0_utc || "—";
    const clock = String(t0).slice(11, 16) || "—";
    const lat = nowcast?.running ? null : nowcast?.observation_window?.upstream_latency_min;
    const cached = `${preload.phase === "ready" ? preload.total : preload.ready}/${preload.total}`;
    const state =
      nowcast?.state && nowcast.state !== "ready" && nowcast.state !== "idle"
        ? ` · ${nowcast.progress_pct ?? 0}%`
        : "";
    return `Icechunk · t0 ${clock}Z${lat != null ? ` · NOAA lag ${Math.round(lat)}m` : ""} · ${cached}${state}`;
  }, [eventMode, nowcast, preload, readyT0]);

  const sceneQuery = useMemo(
    () => ({
      event_id: eventId,
      scenario,
      quantile,
      sewer_clogging: sewer,
      assimilate_live: eventMode === "live" && assimilate, // never against the historical replay
      mode: eventMode,
      snapshot: eventMode === "live" ? readySnapshot : null,
    }),
    [eventId, scenario, quantile, sewer, assimilate, eventMode, readySnapshot],
  );

  const { scene, loading, error, refresh } = useScene(sceneQuery);
  const sceneAssets = useMemo(() => scene?.assets ?? scene?.classified_assets ?? [], [scene]);
  const selectedAsset = useMemo(
    () => (selectedAssetId ? sceneAssets.find((a) => a.id === selectedAssetId) ?? null : null),
    [sceneAssets, selectedAssetId],
  );
  const selectedRank = useMemo(() => {
    if (!selectedAssetId) return null;
    const i = topBreaches(sceneAssets, timeline.hour).findIndex((r) => r.a.id === selectedAssetId);
    return i >= 0 ? i + 1 : null;
  }, [sceneAssets, selectedAssetId, timeline.hour]);

  useEffect(() => {
    if (eventMode === "live" && scene?.live_status) {
      setForceLayer("radar");
      const t = window.setTimeout(() => setForceLayer(null), 80);
      return () => window.clearTimeout(t);
    }
  }, [eventMode, scene?.live_status?.peak_radar_dbz]);

  const statusPill = useMemo(() => {
    if (!scene || loading) return null;
    const h = timeline.hour;
    const ls = scene.live_status;
    if (eventMode === "live" || ls?.mode === "live") {
      const tide = Number(ls?.observed_tide_m ?? 0);
      const tempC = Number(ls?.temp_c);
      const tempLabel = Number.isFinite(tempC) ? `${tempC.toFixed(0)}°C` : "—";
      return `LIVE 10m · ${tempLabel} · Tide ${tide >= 0 ? "+" : ""}${tide.toFixed(2)}m`;
    }
    const hg = scene.hydrograph || scene.ensemble_hydrograph || {};
    const rainArr = (hg.rain_mmhr || scene.earth2_forcing?.rain_mm_hr || []) as number[];
    const surgeArr = (hg.surge_m || scene.earth2_forcing?.surge_m_navd88 || []) as number[];
    const step = Math.min(rainArr.length - 1, Math.max(0, h));
    const rain = Number(rainArr[step] ?? 0);
    const surge = Number(surgeArr[step] ?? 0);
    const lead = timeline.stepMinutes;
    const hh = Math.floor(lead / 60);
    const mm = lead % 60;
    const tLabel = mm ? `T+${hh}h ${mm}m` : `T+${hh}h`;
    return `Ready · ${eventId} · ${scenario} · ${quantile} · ${tLabel} (Rain ${rain.toFixed(1)} mm/hr · Surge ${surge.toFixed(2)}m)`;
  }, [scene, loading, eventId, eventMode, scenario, quantile, timeline.hour, timeline.stepMinutes]);

  useEffect(() => {
    fetchHealth()
      .then((h) => setGpu(h.gpu))
      .catch(() => undefined);
  }, []);

  const toggleDrawer = useCallback((id: DrawerId) => {
    setOpenDrawer((cur) => (cur === id ? null : id));
  }, []);

  return (
    <div className="relative h-full w-full overflow-hidden bg-desk-bg">
      <MapCanvas
        scene={scene}
        currentHour={timeline.hour}
        stepMinutes={timeline.stepMinutes}
        eventMode={eventMode}
        viewMode={mapMode}
        onViewMode={setMapMode}
        forceLayer={forceLayer}
        dispatchRoutes={dispatchRoutes}
        selectedAssetId={selectedAssetId}
        onSelectAsset={setSelectedAssetId}
        focusRequest={focusRequest}
        snapshotId={eventMode === "live" ? readySnapshot : null}
        liveSteps={liveSteps}
        onPreload={onPreload}
        weatherSlot={
          <WeatherWidget
            mode={eventMode}
            hour={timeline.hour}
            stepMinutes={timeline.stepMinutes}
            eventId={eventId}
            scene={scene}
          />
        }
      />

      <TopBar
        eventMode={eventMode}
        onEventMode={setEventMode}
        scenario={scenario}
        onScenario={setScenario}
        quantile={quantile}
        onQuantile={setQuantile}
        sewer={sewer}
        onSewer={setSewer}
        assimilate={assimilate}
        onAssimilate={setAssimilate}
        openDrawer={openDrawer}
        onToggleDrawer={toggleDrawer}
        healthGpu={gpu}
        loading={loading}
        error={error}
        onRetry={refresh}
        statusPill={statusPill}
        eventId={eventId}
        hour={timeline.hour}
        onReloadLive={() => {
          void reloadLive();
        }}
        reloadBusy={reloadBusy}
        reloadProgressLabel={preloadPill ?? reloadPhase}
        icechunkLabel={icechunkLabel}
        modelBadge={modelBadge}
      />

      <TimelineBar
        mode={eventMode}
        hour={timeline.hour}
        onHour={timeline.setHour}
        stepMinutes={timeline.stepMinutes}
        onStepMinutes={timeline.setStepMinutes}
        playing={timeline.playing}
        onTogglePlay={() => {
          if (playLocked && !timeline.playing) return;
          timeline.togglePlay();
        }}
        playDisabled={playLocked && !timeline.playing}
        speed={timeline.speed}
        onSpeed={timeline.setSpeed}
        onPeak={timeline.jumpToPeak}
        peakHour={timeline.peakHour}
        validTimeUtc={(eventMode === "live" && readyT0) || scene?.live_status?.valid_time_utc}
        stormStartIso={scene?.live_status?.storm_start_iso}
        eventId={eventId}
        liveMaxMinutes={(liveSteps - 1) * 10}
      />

      {preloadPill || preload.phase === "error" ? (
        <div
          className="pointer-events-none absolute left-1/2 top-[3.6rem] z-40 -translate-x-1/2 whitespace-nowrap rounded-full border border-cyan-400/50 bg-slate-950/95 px-3 py-1 font-mono text-[11px] text-cyan-100 shadow-xl"
          data-testid="preload-pill"
          role="status"
        >
          {preload.phase === "error" ? "Forecast pre-load failed — click Update Live Forecast to retry" : preloadPill}
        </div>
      ) : null}

      {error ? <SceneErrorBar message={error} onRetry={refresh} /> : null}
      {reloadError && eventMode === "live" ? (
        <SceneErrorBar
          label="Live forecast"
          offset
          message={reloadError.replace(/^Update Live Forecast failed: /, "update failed: ")}
          onRetry={() => {
            void reloadLive();
          }}
        />
      ) : null}

      {openDrawer === "triage" ? (
        <TriageDrawer
          scene={scene}
          currentHour={timeline.hour}
          selectedAssetId={selectedAssetId}
          onSelectAsset={selectFromList}
          onClose={() => setOpenDrawer(null)}
        />
      ) : null}
      {selectedAsset ? (
        <AssetInspector
          asset={selectedAsset}
          frame={timeline.hour}
          live={eventMode === "live"}
          t0Utc={eventMode === "live" ? readyT0 : null}
          topBreachRank={selectedRank}
          shifted={openDrawer === "dispatch"}
          onClose={() => setSelectedAssetId(null)}
          onDispatch={() => setOpenDrawer("dispatch")}
          onInspect3D={() => {
            setMapMode("3D");
            setFocusRequest((cur) => ({ id: selectedAsset.id, nonce: (cur?.nonce ?? 0) + 1, zoom: 16.2, pitch: 60 }));
          }}
        />
      ) : null}
      {openDrawer === "dispatch" ? (
        <DispatchDrawer
          eventId={eventId}
          mode={eventMode}
          scenario={scenario}
          quantile={quantile}
          sewer={sewer}
          hour={timeline.hour}
          onClose={() => setOpenDrawer(null)}
          onRoutes={setDispatchRoutes}
        />
      ) : null}
      {openDrawer === "cosmos" ? (
        <CosmosDrawer hour={timeline.hour} eventId={eventId} onClose={() => setOpenDrawer(null)} />
      ) : null}
      {openDrawer === "validation" ? (
        <ValidationDrawer
          scene={scene}
          hour={timeline.hour}
          sewer={sewer}
          eventId={eventId}
          onClose={() => setOpenDrawer(null)}
        />
      ) : null}

      <div className="pointer-events-none absolute bottom-24 left-3 z-20 max-w-md font-mono text-[10px] text-slate-600">
        Research screening — not official NWS guidance
      </div>
    </div>
  );
}

function SceneErrorBar({
  message,
  onRetry,
  label = "Scene error",
  offset = false,
}: {
  message: string;
  onRetry: () => void;
  label?: string;
  offset?: boolean;
}) {
  return (
    <div
      className={`pointer-events-auto absolute left-1/2 ${offset ? "top-32" : "top-20"} z-50 max-w-[70vw] -translate-x-1/2 rounded border border-red-500/40 bg-slate-950/95 px-3 py-2 text-xs text-red-200`}
      role="alert"
      data-testid={offset ? "reload-error" : "scene-error"}
      title={message}
    >
      {label}: {message.slice(0, 160)}
      <button type="button" className="ml-2 text-cyan-400 underline" onClick={onRetry}>
        Retry
      </button>
    </div>
  );
}
