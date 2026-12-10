import { Fragment } from "react";
import { Activity, Archive, Bot, PlayCircle, RefreshCw, Route, ShieldAlert } from "lucide-react";
import type {
  DrawerId,
  EventMode,
  Quantile,
  ScenarioId,
  SewerClog,
} from "@/lib/types";

const QUANTILES: Quantile[] = ["P10", "P50", "P90"];
const SEWER: SewerClog[] = [0, 30, 60];

export interface TopBarProps {
  eventMode: EventMode;
  onEventMode: (m: EventMode) => void;
  /** Historical replay is pinned to the verified Ida hindcast baseline; S01–S07 spread lives in Validate. */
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
  /** NVIDIA NIM Ops Copilot (its own left-hand slot, so it can sit beside cuOpt / Cosmos / Validate). */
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
  /** Relaunch the guided demo tour. */
  onDemo?: () => void;
  demoActive?: boolean;
  reloadBusy?: boolean;
  reloadProgressLabel?: string | null;
  icechunkLabel?: string | null;
  /** Active Earth-2 model provenance badge (real StormScope vs synthetic/none). */
  modelBadge?: { label: string; title: string; tone: "real" | "synthetic" | "none" | "error" } | null;
}

const DRAWERS: { id: DrawerId; label: string; short: string; icon: typeof Route }[] = [
  { id: "triage", label: "Triage", short: "Triage", icon: ShieldAlert },
  { id: "dispatch", label: "cuOpt Dispatch", short: "cuOpt", icon: Route },
  { id: "cosmos", label: "Cosmos Live Cams", short: "Cosmos", icon: Activity },
  { id: "validation", label: "Validation", short: "Validate", icon: Archive },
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
  healthGpu,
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
}: TopBarProps) {
  const historical = eventMode === "historical";
  return (
    <header className="desk-glass pointer-events-auto absolute left-3 right-3 top-3 z-40 flex flex-nowrap items-center gap-2 overflow-x-auto rounded-lg px-3 py-2">
      <div className="flex min-w-[200px] flex-col" data-tour="brand">
        <span className="font-mono text-[10px] uppercase tracking-widest text-cyan-500/80">
          NYC FloodOps
        </span>
        <span className="text-sm font-semibold text-slate-100">Mission Control</span>
      </div>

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

      {historical ? (
        <span
          className="shrink-0 rounded border border-cyan-500/30 bg-slate-950/70 px-1.5 py-1 font-mono text-[10px] text-cyan-100"
          title="Verified Ida hindcast baseline (scenario spread is in Validate)"
          data-testid="hindcast-chip"
        >
          Ida hindcast · {scenario}
        </span>
      ) : null}

      {historical ? (
        <div className="flex shrink-0 flex-nowrap items-center gap-1" data-testid="hindcast-controls" data-tour="ensemble">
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
      ) : null}

      {/* Assimilate live = today's NOAA/FloodNet/Cosmos observations → only meaningful in Live (never the 2021 replay). */}
      {historical ? null : (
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
      )}
      {historical ? null : (
        <button
          type="button"
          className="inline-flex items-center gap-1.5 rounded-md border border-cyan-400/60 bg-gradient-to-r from-cyan-500 to-emerald-500 px-3 py-1.5 font-mono text-[11px] font-semibold text-slate-950 shadow-[0_0_18px_rgba(34,211,238,0.35)] disabled:cursor-wait disabled:opacity-70"
          data-testid="reload-live-data"
          onClick={onReloadLive}
          disabled={reloadBusy}
          title={reloadProgressLabel || "Fetch GOES/MRMS → StormScope → Warm Retina tiles"}
        >
          <RefreshCw className={`h-3.5 w-3.5 ${reloadBusy ? "animate-spin" : ""}`} aria-hidden />
          {reloadBusy ? reloadProgressLabel || "Updating…" : "Update Live Forecast"}
        </button>
      )}

      <div className="ml-auto flex flex-nowrap items-center gap-1.5 overflow-hidden">
        {!historical && modelBadge ? (
          <span
            className={`max-w-[230px] shrink truncate rounded border px-1.5 py-1 font-mono text-[10px] ${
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
            className="max-w-[168px] shrink truncate rounded border border-cyan-500/30 bg-slate-950/70 px-1.5 py-1 font-mono text-[10px] text-cyan-100"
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
            Retry Scene · {error.slice(0, 48)}
            {error.length > 48 ? "…" : ""}
          </button>
        ) : statusPill ? (
          <span
            className="max-w-[180px] shrink truncate rounded border border-emerald-500/30 bg-emerald-950/40 px-1.5 py-1 font-mono text-[10px] text-emerald-100"
            title={statusPill}
          >
            {statusPill}
          </span>
        ) : null}
        {healthGpu ? (
          <span className="hidden font-mono text-[10px] text-slate-500 xl:inline">{healthGpu}</span>
        ) : null}
        {DRAWERS.map(({ id, label, short, icon: Icon }) => (
          <Fragment key={id}>
            <button
              type="button"
              className={`desk-btn shrink-0 !px-2 text-[10px] ${openDrawer === id ? "desk-btn-primary" : ""}`}
              title={label}
              aria-label={label}
              onClick={() => onToggleDrawer(id)}
            >
              <Icon className="h-3.5 w-3.5" aria-hidden />
              <span className="hidden sm:inline">{historical ? label : short}</span>
              <span className="sm:hidden">{short}</span>
            </button>
            {id === "cosmos" && onToggleCopilot ? (
              <button
                type="button"
                className={`desk-btn shrink-0 !px-2 text-[10px] ${copilotOpen ? "desk-btn-primary" : ""}`}
                title="Ops Copilot · NVIDIA NIM (Nemotron) grounded decision support"
                aria-label="Ops Copilot"
                data-testid="copilot-button"
                onClick={onToggleCopilot}
              >
                <Bot className="h-3.5 w-3.5" aria-hidden />
                <span>Copilot</span>
                <span className="h-1.5 w-1.5 rounded-full" style={{ background: "#76B900", boxShadow: "0 0 6px #76B900" }} aria-hidden />
              </button>
            ) : null}
          </Fragment>
        ))}
        {onDemo ? (
          <button
            type="button"
            className={`desk-btn shrink-0 !px-2 text-[10px] ${demoActive ? "desk-btn-primary" : ""}`}
            title="Guided demo (6 steps)"
            aria-label="Start guided demo"
            data-testid="demo-button"
            onClick={onDemo}
          >
            <PlayCircle className="h-3.5 w-3.5" aria-hidden />
            <span>Demo</span>
          </button>
        ) : null}
      </div>
    </header>
  );
}
