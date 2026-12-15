import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MapCanvas, type PreloadState } from "@/components/MapCanvas";
import { TimelineBar } from "@/components/TimelineBar";
import { TopBar } from "@/components/TopBar";
import { WeatherWidget } from "@/components/WeatherWidget";
import { AssetInspector } from "@/components/AssetInspector";
import { DEMO_SEEN_KEY, DemoTour } from "@/components/DemoTour";
import { prefetchCosmos } from "@/components/drawers/CosmosDrawer";
import { OpsCopilot, useCopilotChat } from "@/components/drawers/OpsCopilot";
import { frameLabel, topBreaches } from "@/lib/assets";
import { CosmosDrawer } from "@/components/drawers/CosmosDrawer";
import { DispatchDrawer } from "@/components/drawers/DispatchDrawer";
import { TriageDrawer } from "@/components/drawers/TriageDrawer";
import { ValidationDrawer } from "@/components/drawers/ValidationDrawer";
import { prefetchScene, useScene } from "@/hooks/useScene";
import { useTimeline } from "@/hooks/useTimeline";
import { fetchHealth, fetchNowcastStatus, reloadNowcast, type NowcastStatus } from "@/lib/api";
import type {
  DispatchRouteOverlay,
  DrawerId,
  EventMode,
  BasemapMode,
  MapLayerId,
  MapViewMode,
  Quantile,
  ScenarioId,
  SewerClog,
  VehicleType,
  AgentAction,
} from "@/lib/types";

export default function App() {
  const [eventMode, setEventMode] = useState<EventMode>("live");
  const [scenario, setScenario] = useState<ScenarioId>("S01");
  const [quantile, setQuantile] = useState<Quantile>("P50");
  const [sewer, setSewer] = useState<SewerClog>(0);
  const [assimilate, setAssimilate] = useState(true);
  const [openDrawer, setOpenDrawer] = useState<DrawerId | null>(null);
  const [copilotOpen, setCopilotOpen] = useState(false);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const copilotChat = useCopilotChat();
  /** Copilot "open cuOpt" recommendation: remount the drawer with the recommended vehicle and run it. */
  const [dispatchLaunch, setDispatchLaunch] = useState<{ vehicle: VehicleType; nonce: number } | null>(null);
  const [mapMode, setMapMode] = useState<MapViewMode>("2D");
  const [basemapMode, setBasemapMode] = useState<BasemapMode>("satellite");
  const [activeLayer, setActiveLayer] = useState<MapLayerId>("flood");
  const [showGoes, setShowGoes] = useState(true);
  const [showRadarTiles, setShowRadarTiles] = useState(true);
  const [showAllAssets, setShowAllAssets] = useState(false);
  const [showAssetKey, setShowAssetKey] = useState(() => {
    try {
      return window.localStorage.getItem("nyc_flood_asset_key_hidden") === "0";
    } catch {
      return false;
    }
  });
  const [gpu, setGpu] = useState<string | undefined>();
  const [devFixtureBanner, setDevFixtureBanner] = useState<string | null>(null);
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

  // ── Guided demo tour (auto-launch on first visit; TopBar "Demo" relaunches) ──
  const [tourStep, setTourStep] = useState<number | null>(() => {
    try {
      return window.localStorage.getItem(DEMO_SEEN_KEY) ? null : 0;
    } catch {
      return 0;
    }
  });
  const [viewRequest, setViewRequest] = useState<{ nonce: number; preset: "conus" | "tri" | "nyc"; zoom?: number } | null>(
    null,
  );
  const flyView = useCallback((preset: "conus" | "tri" | "nyc", zoom?: number) => {
    setViewRequest((cur) => ({ nonce: (cur?.nonce ?? 0) + 1, preset, zoom }));
  }, []);
  /** forceLayer is edge-triggered in the map: set, then release so the same layer can be forced again. */
  const pulseLayer = useCallback((id: MapLayerId) => {
    setActiveLayer(id);
    setForceLayer(id);
    window.setTimeout(() => setForceLayer(null), 80);
  }, []);
  /** Per-entry bookkeeping so timeline / asset actions run once each time a step is entered. */
  const tourEntry = useRef({ step: -1, seq: 0, hourDone: -1, assetDone: -1 });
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
    } else if (nowcast?.snapshot_id && nowcast.running) {
      // Page opened mid-run: serve (and pre-warm) the snapshot that is already committed. Its t0 comes from its
      // scene — the status t0 during a run belongs to the run in flight.
      setReadySnapshot((cur) => cur ?? nowcast.snapshot_id ?? null);
    }
  }, [nowcast?.snapshot_id, nowcast?.state, nowcast?.running, nowcast?.t0_utc, nowcast?.observation_window?.t0_utc]);

  // Live status is polled from boot in BOTH modes (fast in Live, slow in Historical) so the Live snapshot is
  // known early and its scene + frames can be pre-warmed before the presenter ever clicks Live.
  useEffect(() => {
    let stop = false;
    const pull = () => {
      fetchNowcastStatus()
        .then((status) => {
          if (!stop) setNowcast(status);
        })
        .catch(() => undefined);
    };
    pull();
    const id = window.setInterval(pull, eventMode === "live" ? 1500 : 15000);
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

  const queryFor = useCallback(
    (mode: EventMode) => ({
      event_id: mode === "live" ? "live" : "ida_2021",
      scenario,
      quantile,
      sewer_clogging: sewer,
      assimilate_live: mode === "live" && assimilate, // never against the historical replay
      mode,
      snapshot: mode === "live" ? readySnapshot : null,
    }),
    [scenario, quantile, sewer, assimilate, readySnapshot],
  );
  const sceneQuery = useMemo(() => queryFor(eventMode), [queryFor, eventMode]);

  // Live waits for the first status answer so boot never fetches a snapshot-less Live scene it will discard.
  const liveQueryReady = nowcast !== null && (readySnapshot !== null || !nowcast.snapshot_id);
  const { scene, loading, error, refresh } = useScene(sceneQuery, eventMode !== "live" || liveQueryReady);

  // Each step drives the real app state, and every step re-asserts the clean defaults (P50 / sewer 0%), so Back, Next
  // and the dots always land in a known state and leaving the stress-test step restores them.
  useEffect(() => {
    if (tourStep == null) return;
    const e = tourEntry.current;
    e.step = tourStep;
    e.seq += 1;
    e.hourDone = -1;
    e.assetDone = -1;
    void prefetchCosmos(84, "ida_2021").catch(() => undefined); // ~30 s real VLM run → resident before step 5
    setCopilotOpen(tourStep === 6); // the Copilot owns the left slot in step 7 only
    setOptionsOpen(tourStep === 2); // P90 / sewer live in Options
    setDispatchLaunch(tourStep === 5 ? { vehicle: "ambulance", nonce: 1000 + e.seq } : null); // baseline, as the Copilot quotes
    setEventMode("historical");
    setMapMode("2D");
    setQuantile(tourStep === 2 ? "P90" : "P50");
    setSewer(tourStep === 2 ? 60 : 0);
    if (tourStep !== 3) setSelectedAssetId(null);
    switch (tourStep) {
      case 0: // Mission Control: Historical (Ida), continental rain physics at T+6h
        setOpenDrawer(null);
        pulseLayer("radar");
        flyView("conus");
        break;
      case 1: // peak storm: flood depth over NYC
        setOpenDrawer(null);
        pulseLayer("flood");
        flyView("nyc", 12.2);
        break;
      case 2: // tail risk: P90 + 60% sewer blockage
        setOpenDrawer(null);
        pulseLayer("flood");
        flyView("nyc", 11.2);
        break;
      case 3: // triage + inspector (selection waits for the P50 scene, effect below)
        pulseLayer("flood");
        setOpenDrawer("triage");
        break;
      case 4:
        pulseLayer("flood");
        setOpenDrawer("cosmos");
        flyView("nyc", 11.2);
        break;
      case 5:
        pulseLayer("flood");
        setOpenDrawer("dispatch");
        flyView("nyc", 11.2);
        break;
      case 6: // Copilot (left) with nothing on the right
        pulseLayer("flood");
        setOpenDrawer(null);
        flyView("nyc", 11.2);
        break;
      case 7:
        pulseLayer("flood");
        setOpenDrawer("validation");
        flyView("nyc", 11.2);
        break;
    }
  }, [tourStep, flyView, pulseLayer]);

  // Timeline position once Historical is active (a mode switch resets the timeline first).
  useEffect(() => {
    const e = tourEntry.current;
    if (tourStep == null || eventMode !== "historical" || e.hourDone === e.seq) return;
    e.hourDone = e.seq;
    timeline.setHour(tourStep === 0 ? 36 : 84); // T+6h, then Peak T+14h
  }, [tourStep, eventMode, timeline]);

  // Step 3: select the top compromised lifeline once the historical scene is on screen.
  useEffect(() => {
    const e = tourEntry.current;
    if (tourStep !== 3 || e.assetDone === e.seq) return;
    if (scene?.live_status?.mode !== "historical" || scene.config?.percentile !== "P50" || sewer !== 0) return; // the clean P50 scene
    const top = topBreaches(scene.assets ?? scene.classified_assets ?? [], 84)[0];
    if (!top) return;
    e.assetDone = e.seq;
    selectFromList(top.a.id);
  }, [tourStep, scene, sewer, selectFromList]);

  const closeTour = useCallback(() => {
    setTourStep(null);
    setOpenDrawer(null);
    setCopilotOpen(false);
    setOptionsOpen(false);
    setSelectedAssetId(null);
    setDispatchLaunch(null);
    setQuantile("P50"); // clean defaults to explore from
    setSewer(0);
    try {
      window.localStorage.setItem(DEMO_SEEN_KEY, "1");
    } catch {
      /* private mode: the tour just shows again next visit */
    }
  }, []);
  // Warm the other mode's scene in parallel (the server serialises its netCDF reads, so this is safe).
  useEffect(() => {
    const other: EventMode = eventMode === "live" ? "historical" : "live";
    if (other === "live" && !liveQueryReady) return; // wait until the serving Live snapshot is known
    prefetchScene(queryFor(other));
  }, [eventMode, queryFor, liveQueryReady]);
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
      .then((h) => {
        setGpu(h.gpu);
        if (h.development_fixture) {
          setDevFixtureBanner(
            h.fixture_label ||
              "DEVELOPMENT FIXTURE — not a scientific result. UI development mode is active.",
          );
        } else {
          setDevFixtureBanner(null);
        }
      })
      .catch(() => undefined);
  }, []);

  const toggleDrawer = useCallback((id: DrawerId) => {
    setOpenDrawer((cur) => (cur === id ? null : id));
    if (id === "triage" || id === "validation") setCopilotOpen(false); // Triage, Validate and the Copilot share the left slot
  }, []);
  const toggleCopilot = useCallback(() => {
    setCopilotOpen((cur) => {
      if (!cur) setOpenDrawer((d) => (d === "triage" || d === "validation" ? null : d));
      return !cur;
    });
  }, []);

  /** Execute one Copilot recommendation against the real app state. */
  const applyCopilotAction = useCallback(
    (a: AgentAction) => {
      switch (a.type) {
        case "select_asset":
          selectFromList(a.asset_id);
          break;
        case "open_dispatch":
          setDispatchLaunch((cur) => ({
            vehicle: a.vehicle_profile === "swift_water" ? "swift_water_truck" : "ambulance",
            nonce: (cur?.nonce ?? 0) + 1,
          }));
          setOpenDrawer("dispatch");
          break;
        case "set_scenario": {
          const levels: SewerClog[] = [0, 30, 60];
          setQuantile(a.quantile);
          setSewer(levels.reduce((best, v) => (Math.abs(v - a.sewer_blockage) < Math.abs(best - a.sewer_blockage) ? v : best), 0 as SewerClog));
          timeline.setHour(a.step_idx);
          break;
        }
        case "open_cosmos":
          setOpenDrawer("cosmos");
          break;
        case "open_validation":
          setOpenDrawer("validation");
          setCopilotOpen(false); // Validate takes the left slot; the conversation is kept for when the Copilot reopens
          break;
      }
    },
    [selectFromList, timeline.setHour],
  );

  return (
    <div className="relative h-full w-full overflow-hidden bg-desk-bg">
      <MapCanvas
        scene={scene}
        currentHour={timeline.hour}
        stepMinutes={timeline.stepMinutes}
        eventMode={eventMode}
        viewMode={mapMode}
        activeLayer={activeLayer}
        onActiveLayer={setActiveLayer}
        showGoes={showGoes}
        showRadarTiles={showRadarTiles}
        showAllAssets={showAllAssets}
        showAssetKey={showAssetKey}
        onShowAssetKey={(v) => {
          setShowAssetKey(v);
          try {
            window.localStorage.setItem("nyc_flood_asset_key_hidden", v ? "0" : "1");
          } catch {
            /* private mode */
          }
        }}
        basemapMode={basemapMode}
        forceLayer={forceLayer}
        dispatchRoutes={dispatchRoutes}
        selectedAssetId={selectedAssetId}
        onSelectAsset={setSelectedAssetId}
        focusRequest={focusRequest}
        viewRequest={viewRequest}
        snapshotId={readySnapshot /* both modes: the map pre-warms the Live stack while Historical is on screen */}
        liveSteps={liveSteps}
        onPreload={onPreload}
      />

      <TopBar
        onDemo={() => setTourStep(0)}
        demoActive={tourStep != null}
        eventMode={eventMode}
        onEventMode={(m) => {
          setEventMode(m);
          if (m === "historical") setActiveLayer("flood");
        }}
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
        copilotOpen={copilotOpen}
        onToggleCopilot={toggleCopilot}
        optionsOpen={optionsOpen}
        onOptionsOpen={setOptionsOpen}
        mapMode={mapMode}
        onMapMode={setMapMode}
        basemapMode={basemapMode}
        onBasemapMode={setBasemapMode}
        activeLayer={activeLayer}
        onActiveLayer={setActiveLayer}
        showGoes={showGoes}
        onShowGoes={setShowGoes}
        showRadarTiles={showRadarTiles}
        onShowRadarTiles={setShowRadarTiles}
        showAllAssets={showAllAssets}
        onShowAllAssets={setShowAllAssets}
        showAssetKey={showAssetKey}
        onShowAssetKey={(v) => {
          setShowAssetKey(v);
          try {
            window.localStorage.setItem("nyc_flood_asset_key_hidden", v ? "0" : "1");
          } catch {
            /* private mode */
          }
        }}
        onFlyFrame={(preset) => flyView(preset, preset === "nyc" ? 12.2 : undefined)}
        weatherSlot={
          <WeatherWidget
            mode={eventMode}
            hour={timeline.hour}
            stepMinutes={timeline.stepMinutes}
            eventId={eventId}
            scene={scene}
          />
        }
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

      {devFixtureBanner ? (
        <div
          className="pointer-events-none absolute left-1/2 top-14 z-50 -translate-x-1/2 rounded-full border border-amber-400/50 bg-amber-950/90 px-3 py-1 font-mono text-[10px] uppercase tracking-wide text-amber-100"
          data-testid="dev-fixture-banner"
          role="status"
        >
          {devFixtureBanner}
        </div>
      ) : null}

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
          className="pointer-events-none absolute left-1/2 top-16 z-20 -translate-x-1/2 whitespace-nowrap rounded-full border border-cyan-400/50 bg-slate-950/95 px-3 py-1 font-mono text-[11px] text-cyan-100 shadow-xl"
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
          depthBiasM={scene?.loss?.bias_adjusted?.depth_bias_m ?? null}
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
          key={dispatchLaunch?.nonce ?? 0}
          initialVehicle={dispatchLaunch?.vehicle}
          initialIntervention={dispatchLaunch == null}
          autoRun={tourStep != null || dispatchLaunch != null}
        />
      ) : null}
      {openDrawer === "cosmos" ? (
        <CosmosDrawer
          hour={timeline.hour}
          eventId={eventId}
          onClose={() => setOpenDrawer(null)}
          autoRun={tourStep != null}
        />
      ) : null}
      {copilotOpen ? (
        <OpsCopilot
          chat={copilotChat}
          eventMode={eventMode}
          eventId={eventId}
          quantile={quantile}
          sewer={sewer}
          step={timeline.hour}
          contextLabel={`${eventMode === "live" ? "Live" : "Ida"} · ${
            eventMode === "live" ? `+${timeline.hour * 10}m` : frameLabel(timeline.hour, { live: false })
          } · ${quantile} · Sewer ${sewer}%`}
          selectedAssetId={selectedAssetId}
          onApply={applyCopilotAction}
          onClose={() => setCopilotOpen(false)}
          autoPrompt={
            tourStep === 6 && eventMode === "historical" && timeline.hour === 84 && quantile === "P50" && sewer === 0
              ? "Which hospitals lose ambulance access and what intervention should we deploy?"
              : null
          }
        />
      ) : null}
      {tourStep != null ? <DemoTour step={tourStep} onStep={setTourStep} onClose={closeTour} /> : null}
      {openDrawer === "validation" ? (
        <ValidationDrawer
          scene={scene}
          hour={timeline.hour}
          sewer={sewer}
          eventId={eventId}
          onClose={() => setOpenDrawer(null)}
        />
      ) : null}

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
