import { FastForward, Pause, Play, Zap } from "lucide-react";
import type { PlaybackSpeed } from "@/hooks/useTimeline";
import {
  HIST_MAX_MINUTES,
  HIST_PEAK_STEP,
  HIST_STEP_MINUTES,
  LIVE_MAX_MINUTES,
  LIVE_STEP_MINUTES,
} from "@/hooks/useTimeline";
import type { EventMode } from "@/lib/types";

const SPEEDS: PlaybackSpeed[] = [1, 2, 4];

/** Key live markers shown as buttons (continuous scrub covers every 10m). */
const LIVE_MARKERS: { minutes: number; label: string }[] = [
  { minutes: 0, label: "Now" },
  { minutes: 10, label: "+10m" },
  { minutes: 20, label: "+20m" },
  { minutes: 30, label: "+30m" },
  { minutes: 40, label: "+40m" },
  { minutes: 50, label: "+50m" },
  { minutes: 60, label: "+1h" },
  { minutes: 90, label: "+1h30" },
  { minutes: 120, label: "+2h" },
  { minutes: 180, label: "+3h" },
  { minutes: 240, label: "+4h" },
  { minutes: 300, label: "+5h" },
  { minutes: 360, label: "+6h" },
];

/** Historical quick-jump hour buttons. */
const HIST_MARKERS: { minutes: number; label: string }[] = [
  { minutes: 0, label: "T+0" },
  { minutes: 180, label: "T+3h" },
  { minutes: 360, label: "T+6h" },
  { minutes: 540, label: "T+9h" },
  { minutes: 720, label: "T+12h" },
  { minutes: HIST_PEAK_STEP * HIST_STEP_MINUTES, label: "Peak T+14h" },
  { minutes: 1080, label: "T+18h" },
  { minutes: 1440, label: "T+24h" },
];

const STORM_START: Record<string, string> = {
  ida_2021: "2021-09-01T12:00:00-04:00",
  sandy_2012: "2012-10-29T00:00:00-04:00",
  henri_2021: "2021-08-21T12:00:00-04:00",
};

function formatLead(leadMinutes: number): string {
  const hh = Math.floor(leadMinutes / 60);
  const mm = leadMinutes % 60;
  if (hh === 0) return `T+${mm}m`;
  if (mm === 0) return `T+${hh}h`;
  return `T+${hh}h ${mm}m`;
}

function formatStormClock(stormStartIso: string | undefined, leadMinutes: number): string {
  try {
    const base = new Date(stormStartIso || STORM_START.ida_2021);
    const t = new Date(base.getTime() + leadMinutes * 60_000);
    const datePart = t.toLocaleString("en-US", {
      timeZone: "America/New_York",
      month: "short",
      day: "numeric",
      year: "numeric",
    });
    const timePart = t.toLocaleString("en-US", {
      timeZone: "America/New_York",
      hour: "numeric",
      minute: "2-digit",
      hour12: false,
      timeZoneName: "short",
    });
    return `${datePart} · ${timePart} (${formatLead(leadMinutes)})`;
  } catch {
    return formatLead(leadMinutes);
  }
}

function formatLiveClock(validUtc: string | undefined, leadMinutes: number): string {
  try {
    const base = validUtc ? new Date(validUtc) : new Date();
    const t = new Date(base.getTime() + leadMinutes * 60_000);
    return t.toLocaleString("en-US", {
      timeZone: "America/New_York",
      hour: "numeric",
      minute: "2-digit",
      hour12: true,
      timeZoneName: "short",
    });
  } catch {
    return `+${leadMinutes}m`;
  }
}

export interface TimelineBarProps {
  mode: EventMode;
  hour: number;
  onHour: (h: number) => void;
  stepMinutes: number;
  onStepMinutes: (m: number) => void;
  playing: boolean;
  onTogglePlay: () => void;
  playDisabled?: boolean;
  speed: PlaybackSpeed;
  onSpeed: (s: PlaybackSpeed) => void;
  onPeak: () => void;
  peakHour: number;
  validTimeUtc?: string;
  stormStartIso?: string;
  eventId?: string;
  /** Last lead (minutes) in the serving live snapshot. */
  liveMaxMinutes?: number;
}

export function TimelineBar({
  mode,
  hour,
  onHour: _onHour,
  stepMinutes,
  onStepMinutes,
  playing,
  onTogglePlay,
  playDisabled = false,
  speed,
  onSpeed,
  onPeak,
  peakHour,
  validTimeUtc,
  stormStartIso,
  eventId = "ida_2021",
  liveMaxMinutes,
}: TimelineBarProps) {
  void _onHour;
  const maxLive = liveMaxMinutes ?? LIVE_MAX_MINUTES;
  const markers = LIVE_MARKERS.filter((m) => m.minutes <= maxLive);
  const isLive = mode === "live";
  const skillHi = isLive && stepMinutes <= 120;
  const histStart = stormStartIso || STORM_START[eventId] || STORM_START.ida_2021;

  return (
    <footer className="desk-glass pointer-events-auto absolute bottom-3 left-3 right-3 z-40 rounded-lg px-3 py-2">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <button
          type="button"
          className="desk-btn desk-btn-primary"
          onClick={onTogglePlay}
          disabled={playDisabled}
          title={playDisabled ? "Pre-loading every forecast frame into GPU memory…" : undefined}
        >
          {playing ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
          {playing ? "Pause" : "Play"}
        </button>
        <div className="desk-seg" role="group" aria-label="Playback speed">
          {SPEEDS.map((s) => (
            <button
              key={s}
              type="button"
              className="desk-seg-btn font-mono"
              data-active={speed === s}
              onClick={() => onSpeed(s)}
            >
              {s}x
            </button>
          ))}
        </div>
        <button type="button" className="desk-btn" onClick={onPeak}>
          <Zap className="h-3.5 w-3.5" />
          {isLive ? "Skill peak ~T+2h" : "Peak T+14h"}
        </button>
        <span className="ml-auto whitespace-nowrap font-mono text-xs text-cyan-300">
          {isLive
            ? `${formatLiveClock(validTimeUtc, stepMinutes)} · +${stepMinutes}m`
            : formatStormClock(histStart, stepMinutes)}
        </span>
        {isLive && skillHi ? (
          <span className="rounded bg-emerald-900/50 px-1.5 py-0.5 font-mono text-[9px] uppercase tracking-wide text-emerald-300">
            0–2h high skill
          </span>
        ) : null}
        <FastForward className="h-3.5 w-3.5 text-slate-500" aria-hidden />
      </div>

      {isLive ? (
        <>
          <input
            type="range"
            min={0}
            max={maxLive}
            step={LIVE_STEP_MINUTES}
            value={stepMinutes}
            onChange={(e) => onStepMinutes(Number(e.target.value))}
            className="mb-2 w-full accent-cyan-400"
            aria-label="Nowcast lead time"
          />
          <div className="flex gap-0.5 overflow-x-auto pb-1" role="tablist" aria-label="Nowcast 10-minute steps">
            {markers.map((m) => (
              <button
                key={m.minutes}
                type="button"
                role="tab"
                aria-selected={stepMinutes === m.minutes}
                data-minutes={m.minutes}
                className={`min-w-[2.6rem] rounded px-1 py-1 font-mono text-[10px] ${
                  stepMinutes === m.minutes
                    ? "bg-cyan-900/80 text-cyan-200 ring-1 ring-cyan-500/50"
                    : m.minutes <= 120
                      ? "bg-emerald-950/40 text-emerald-200/80 hover:bg-slate-800"
                      : "text-slate-400 hover:bg-slate-800/80 hover:text-slate-200"
                }`}
                onClick={() => onStepMinutes(m.minutes)}
              >
                {m.label}
              </button>
            ))}
          </div>
        </>
      ) : (
        <>
          <input
            type="range"
            min={0}
            max={HIST_MAX_MINUTES}
            step={HIST_STEP_MINUTES}
            value={stepMinutes}
            onChange={(e) => onStepMinutes(Number(e.target.value))}
            className="mb-2 w-full accent-amber-400"
            aria-label="Historical storm time"
          />
          <div className="flex gap-0.5 overflow-x-auto pb-1" role="tablist" aria-label="Storm 10-minute steps">
            {HIST_MARKERS.map((m) => (
              <button
                key={m.minutes}
                type="button"
                role="tab"
                aria-selected={stepMinutes === m.minutes}
                data-minutes={m.minutes}
                className={`min-w-[3.2rem] whitespace-nowrap rounded px-1.5 py-1 font-mono text-[10px] ${
                  stepMinutes === m.minutes
                    ? "bg-cyan-900/80 text-cyan-200 ring-1 ring-cyan-500/50"
                    : m.minutes === peakHour * HIST_STEP_MINUTES || m.label.startsWith("Peak")
                      ? "bg-amber-950/50 text-amber-200/90 hover:bg-slate-800"
                      : "text-slate-400 hover:bg-slate-800/80 hover:text-slate-200"
                }`}
                onClick={() => onStepMinutes(m.minutes)}
              >
                {m.label}
              </button>
            ))}
            <span className="ml-2 self-center font-mono text-[9px] text-slate-500">
              step {hour}/{Math.floor(HIST_MAX_MINUTES / HIST_STEP_MINUTES)} · 10m
            </span>
          </div>
        </>
      )}
    </footer>
  );
}
