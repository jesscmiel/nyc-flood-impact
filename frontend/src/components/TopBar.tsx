import { useEffect, useRef, type ReactNode } from "react";
import {
  Activity,
  Archive,
  Bot,
  PlayCircle,
  RefreshCw,
  Route,
  Settings,
  ShieldAlert,
} from "lucide-react";
import type {
  BasemapMode,
  DrawerId,
  EventMode,
  MapLayerId,
  MapViewMode,
  Quantile,
  ScenarioId,
  SewerClog,
} from "@/lib/types";

const QUANTILES: Quantile[] = ["P10", "P50", "P90"];
const SEWER: SewerClog[] = [0, 30, 60];
const LAYERS: { id: MapLayerId; label: string }[] = [
  { id: "flood", label: "Flood depth" },
  { id: "radar", label: "Radar" },
  { id: "311", label: "311" },
];
const FRAMES: { id: "conus" | "tri" | "nyc"; label: string }[] = [
  { id: "conus", label: "CONUS" },
  { id: "tri", label: "Tri-State" },
  { id: "nyc", label: "NYC" },
];

export interface TopBarProps {
  eventMode: EventMode;
  onEventMode: (m: EventMode) => void;
  scenario: ScenarioId;
  onScenario?: (s: ScenarioId) => void;
  quantile: Quantile;
  onQuantile: (q: Quantile) => void;
  sewer: SewerClog;
  onSewer: (v: SewerClog) => void;
  assimilate: boolean;
  onAssimilate: (v: boolean) => void;
  openDrawer: DrawerId | null;
  onToggleDrawer: (id: DrawerId) => void;
  copilotOpen?: boolean;
  onToggleCopilot?: () => void;
  healthGpu?: string;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  statusPill?: string | null;
  eventId?: string;
  hour?: number;
  onReloadLive?: () => void;
  onDemo?: () => void;
  demoActive?: boolean;
  reloadBusy?: boolean;
  reloadProgressLabel?: string | null;
  icechunkLabel?: string | null;
  modelBadge?: { label: string; title: string; tone: "real" | "synthetic" | "none" | "error" } | null;
  optionsOpen?: boolean;
  onOptionsOpen?: (open: boolean) => void;
  mapMode: MapViewMode;
  onMapMode: (m: MapViewMode) => void;
  basemapMode: BasemapMode;
  onBasemapMode: (m: BasemapMode) => void;
  activeLayer: MapLayerId;
  onActiveLayer: (id: MapLayerId) => void;
  showGoes: boolean;
  onShowGoes: (v: boolean) => void;
  showRadarTiles: boolean;
  onShowRadarTiles: (v: boolean) => void;
  showAllAssets: boolean;
  onShowAllAssets: (v: boolean) => void;
  showAssetKey: boolean;
  onShowAssetKey: (v: boolean) => void;
  onFlyFrame: (preset: "conus" | "tri" | "nyc") => void;
  weatherSlot?: ReactNode;
}

const DRAWERS: { id: DrawerId; label: string; icon: typeof Route }[] = [
  { id: "triage", label: "Triage", icon: ShieldAlert },
  { id: "dispatch", label: "cuOpt", icon: Route },
  { id: "cosmos", label: "Cosmos", icon: Activity },
  { id: "validation", label: "Validate", icon: Archive },
];

export function TopBar({
  eventMode,
  onEventMode,
  scenario,
  quantile,
  onQuantile,
  sewer,
  onSewer,
  assimilate,
  onAssimilate,
  openDrawer,
  onToggleDrawer,
  loading,
  error,
  onRetry,
  statusPill,
  onReloadLive,
  copilotOpen = false,
  onToggleCopilot,
  onDemo,
  demoActive = false,
  reloadBusy,
  reloadProgressLabel,
  icechunkLabel,
  modelBadge,
  healthGpu,
  optionsOpen = false,
  onOptionsOpen,
  mapMode,
  onMapMode,
  basemapMode,
  onBasemapMode,
  activeLayer,
  onActiveLayer,
  showGoes,
  onShowGoes,
  showRadarTiles,
  onShowRadarTiles,
  showAllAssets,
  onShowAllAssets,
  showAssetKey,
  onShowAssetKey,
  onFlyFrame,
  weatherSlot,
}: TopBarProps) {
  const historical = eventMode === "historical";
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!optionsOpen) return;
    const onDoc = (e: MouseEvent) => {
      if (panelRef.current && !panelRef.current.contains(e.target as Node)) onOptionsOpen?.(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onOptionsOpen?.(false);
    };
    window.addEventListener("mousedown", onDoc);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDoc);
      window.removeEventListener("keydown", onKey);
    };
  }, [optionsOpen, onOptionsOpen]);

  return (
    <header className="pointer-events-none absolute left-3 right-3 top-3 z-40">
      <div className="desk-glass pointer-events-auto flex items-center gap-2 rounded-full px-2 py-1.5">
        <span className="shrink-0 px-1.5 font-mono text-[10px] uppercase tracking-widest text-cyan-400" data-tour="brand">
          FloodOps
        </span>

        <div className="desk-seg" role="group" aria-label="Event mode" data-tour="mode">
          <button
            type="button"
            className="desk-seg-btn"
            data-active={eventMode === "historical"}
            onClick={() => onEventMode("historical")}
          >
            Historical
          </button>
          <button
            type="button"
            className="desk-seg-btn"
            data-active={eventMode === "live"}
            onClick={() => onEventMode("live")}
          >
            Live
          </button>
        </div>

        {onToggleCopilot ? (
          <button
            type="button"
            className={`desk-icon-btn ${copilotOpen ? "desk-btn-primary" : ""}`}
            title="Ops Copilot"
            aria-label="Ops Copilot"
            data-testid="copilot-button"
            onClick={onToggleCopilot}
          >
            <Bot className="h-4 w-4" aria-hidden />
          </button>
        ) : null}

        {weatherSlot ? <div className="ml-auto min-w-0 max-w-[min(28rem,46vw)]">{weatherSlot}</div> : <span className="ml-auto" />}

        <div className="relative" ref={panelRef}>
          <button
            type="button"
            className={`desk-icon-btn ${optionsOpen ? "desk-btn-primary" : ""}`}
            aria-expanded={optionsOpen}
            aria-haspopup="true"
            aria-label="Settings"
            title="Settings"
            data-testid="options-menu"
            data-tour="ensemble"
            onClick={() => onOptionsOpen?.(!optionsOpen)}
          >
            <Settings className="h-4 w-4" aria-hidden />
          </button>
          {optionsOpen ? (
            <div
              className="desk-glass absolute right-0 top-[calc(100%+0.45rem)] z-50 w-[min(20.5rem,calc(100vw-1.5rem))] rounded-xl p-3"
              data-testid="options-panel"
              data-tour="ensemble"
            >
              <p className="mb-1.5 font-mono text-[9px] uppercase tracking-wider text-slate-500">Scenario</p>
              {historical ? (
                <div className="mb-3 space-y-2">
                  <span
                    className="inline-block rounded border border-cyan-500/30 bg-slate-950/70 px-1.5 py-1 font-mono text-[10px] text-cyan-100"
                    title="Verified Ida hindcast baseline (scenario spread is in Validate)"
                    data-testid="hindcast-chip"
                  >
                    Ida · {scenario}
                  </span>
                  <div className="desk-seg !gap-0" role="group" aria-label="Quantile">
                    {QUANTILES.map((q) => (
                      <button
                        key={q}
                        type="button"
                        className="desk-seg-btn !px-1.5 font-mono text-[10px]"
                        data-active={quantile === q}
                        onClick={() => onQuantile(q)}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                  <div className="desk-seg !gap-0" role="group" aria-label="Sewer clogging">
                    <span className="px-1 font-mono text-[10px] text-slate-500">Sewer</span>
                    {SEWER.map((v) => (
                      <button
                        key={v}
                        type="button"
                        className="desk-seg-btn !px-1.5 font-mono text-[10px]"
                        data-active={sewer === v}
                        onClick={() => onSewer(v)}
                      >
                        {v}%
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="mb-3 flex flex-col gap-2">
                  <label
                    className="flex cursor-pointer items-center gap-2 text-xs text-slate-300"
                    data-testid="assimilate-live"
                    title="Nudge the live nowcast with current NOAA CO-OPS tides, FloodNet sensors and Cosmos DOT-camera depths"
                  >
                    <input
                      type="checkbox"
                      className="accent-cyan-500"
                      checked={assimilate}
                      onChange={(e) => onAssimilate(e.target.checked)}
                    />
                    Assimilate live
                  </label>
                  <button
                    type="button"
                    className="inline-flex items-center justify-center gap-1.5 rounded-md border border-cyan-400/60 bg-cyan-500/90 px-3 py-1.5 font-mono text-[11px] font-semibold text-slate-950 disabled:cursor-wait disabled:opacity-70"
                    data-testid="reload-live-data"
                    onClick={onReloadLive}
                    disabled={reloadBusy}
                    title={reloadProgressLabel || "Fetch GOES/MRMS → StormScope → Warm Retina tiles"}
                  >
                    <RefreshCw className={`h-3.5 w-3.5 ${reloadBusy ? "animate-spin" : ""}`} aria-hidden />
                    {reloadBusy ? reloadProgressLabel || "Updating…" : "Update forecast"}
                  </button>
                </div>
              )}

              <p className="mb-1.5 font-mono text-[9px] uppercase tracking-wider text-slate-500">View</p>
              <div className="mb-2 flex flex-wrap gap-1.5">
                <div className="desk-seg !gap-0" role="group" aria-label="2D or 3D map">
                  {(["2D", "3D"] as MapViewMode[]).map((m) => (
                    <button
                      key={m}
                      type="button"
                      className="desk-seg-btn !px-2 font-mono text-[10px]"
                      data-active={mapMode === m}
                      data-testid={`viewmode-${m}`}
                      onClick={() => onMapMode(m)}
                    >
                      {m}
                    </button>
                  ))}
                </div>
                <div className="desk-seg !gap-0" role="group" aria-label="Basemap">
                  {(["satellite", "dark"] as BasemapMode[]).map((b) => (
                    <button
                      key={b}
                      type="button"
                      className="desk-seg-btn !px-2 font-mono text-[10px] capitalize"
                      data-active={basemapMode === b}
                      data-testid={`basemap-${b}`}
                      onClick={() => onBasemapMode(b)}
                    >
                      {b}
                    </button>
                  ))}
                </div>
              </div>
              <div className="mb-3 desk-seg !gap-0" role="group" aria-label="Quick zoom">
                {FRAMES.map((z) => (
                  <button
                    key={z.id}
                    type="button"
                    className="desk-seg-btn !px-2 font-mono text-[10px]"
                    data-testid={`frame-view-${z.id}`}
                    onClick={() => onFlyFrame(z.id)}
                  >
                    {z.label}
                  </button>
                ))}
              </div>

              <p className="mb-1.5 font-mono text-[9px] uppercase tracking-wider text-slate-500">Layers</p>
              <div className="mb-2 desk-seg !gap-0" role="group" aria-label="Map layers">
                {LAYERS.map((b) => (
                  <button
                    key={b.id}
                    type="button"
                    className="desk-seg-btn !px-2 text-[10px]"
                    data-active={activeLayer === b.id}
                    onClick={() => onActiveLayer(b.id)}
                  >
                    {b.label}
                  </button>
                ))}
              </div>
              <div className="mb-3 flex flex-col gap-1.5 text-xs text-slate-300">
                {!historical ? (
                  <>
                    <label className="flex cursor-pointer items-center gap-2">
                      <input
                        type="checkbox"
                        className="accent-sky-400"
                        checked={showGoes}
                        onChange={(e) => onShowGoes(e.target.checked)}
                      />
                      GOES cloud cover
                    </label>
                    <label className="flex cursor-pointer items-center gap-2">
                      <input
                        type="checkbox"
                        className="accent-emerald-400"
                        checked={showRadarTiles}
                        onChange={(e) => onShowRadarTiles(e.target.checked)}
                      />
                      StormScope radar
                    </label>
                  </>
                ) : null}
                <label className="flex cursor-pointer items-center gap-2">
                  <input
                    type="checkbox"
                    className="accent-cyan-400"
                    checked={showAllAssets}
                    onChange={(e) => onShowAllAssets(e.target.checked)}
                  />
                  Show all compromised assets
                </label>
                <label className="flex cursor-pointer items-center gap-2">
                  <input
                    type="checkbox"
                    className="accent-cyan-400"
                    checked={showAssetKey}
                    data-testid="show-asset-key-toggle"
                    onChange={(e) => onShowAssetKey(e.target.checked)}
                  />
                  Compromised-asset key
                </label>
              </div>

              <p className="mb-1.5 font-mono text-[9px] uppercase tracking-wider text-slate-500">Tools</p>
              <div className="mb-3 flex flex-wrap gap-1.5">
                {DRAWERS.map(({ id, label, icon: Icon }) => (
                  <button
                    key={id}
                    type="button"
                    className={`desk-btn shrink-0 !px-2 text-[10px] ${openDrawer === id ? "desk-btn-primary" : ""}`}
                    title={label}
                    aria-label={label}
                    onClick={() => onToggleDrawer(id)}
                  >
                    <Icon className="h-3.5 w-3.5" aria-hidden />
                    <span>{label}</span>
                  </button>
                ))}
                {onDemo ? (
                  <button
                    type="button"
                    className={`desk-btn shrink-0 !px-2 text-[10px] ${demoActive ? "desk-btn-primary" : ""}`}
                    title="Guided demo"
                    aria-label="Start guided demo"
                    data-testid="demo-button"
                    onClick={onDemo}
                  >
                    <PlayCircle className="h-3.5 w-3.5" aria-hidden />
                    <span>Demo</span>
                  </button>
                ) : null}
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {!historical && modelBadge ? (
                  <span
                    className={`max-w-full truncate rounded border px-1.5 py-1 font-mono text-[10px] ${
                      modelBadge.tone === "real"
                        ? "border-emerald-400/50 bg-emerald-950/60 text-emerald-100"
                        : modelBadge.tone === "none"
                          ? "border-slate-600/60 bg-slate-950/70 text-slate-300"
                          : "border-red-500/60 bg-red-950/60 text-red-100"
                    }`}
                    data-testid="model-badge"
                    data-tone={modelBadge.tone}
                    title={modelBadge.title}
                  >
                    {modelBadge.label}
                  </span>
                ) : null}
                {!historical && icechunkLabel ? (
                  <span
                    className="max-w-full truncate rounded border border-cyan-500/30 bg-slate-950/70 px-1.5 py-1 font-mono text-[10px] text-cyan-100"
                    data-testid="icechunk-status"
                    title={icechunkLabel}
                  >
                    {icechunkLabel}
                  </span>
                ) : null}
                {loading ? (
                  <span className="font-mono text-[10px] text-cyan-400/80">Loading scene…</span>
                ) : error ? (
                  <button
                    type="button"
                    className="rounded border border-amber-500/50 bg-amber-950/50 px-2 py-1 font-mono text-[10px] text-amber-100"
                    onClick={onRetry}
                    title={error}
                  >
                    Retry scene
                  </button>
                ) : statusPill ? (
                  <span
                    className="max-w-full truncate rounded border border-emerald-500/30 bg-emerald-950/40 px-1.5 py-1 font-mono text-[10px] text-emerald-100"
                    title={statusPill}
                  >
                    {statusPill}
                  </span>
                ) : null}
                {healthGpu ? <span className="font-mono text-[10px] text-slate-500">{healthGpu}</span> : null}
              </div>
            </div>
          ) : null}
        </div>
      </div>
    </header>
  );
}
