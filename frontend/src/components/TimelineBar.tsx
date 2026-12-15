import { FastForward, Pause, Play, Zap } from "lucide-react";
import type { PlaybackSpeed } from "@/hooks/useTimeline";
import {
  HIST_MAX_MINUTES,
  HIST_STEP_MINUTES,
  LIVE_MAX_MINUTES,
  LIVE_STEP_MINUTES,
} from "@/hooks/useTimeline";
import type { EventMode } from "@/lib/types";

const SPEEDS: PlaybackSpeed[] = [1, 2, 4];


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
  const isLive = mode === "live";
  const histStart = stormStartIso || STORM_START[eventId] || STORM_START.ida_2021;
  void hour;
  void peakHour;

  return (
    <footer className="desk-glass pointer-events-auto absolute bottom-3 left-3 right-3 z-40 rounded-full px-3 py-2">
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="desk-btn desk-btn-primary !rounded-full"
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
        <button type="button" className="desk-btn !rounded-full" onClick={onPeak}>
          <Zap className="h-3.5 w-3.5" />
          {isLive ? "Peak +2h" : "Peak"}
        </button>
        <input
          type="range"
          min={0}
          max={isLive ? maxLive : HIST_MAX_MINUTES}
          step={isLive ? LIVE_STEP_MINUTES : HIST_STEP_MINUTES}
          value={stepMinutes}
          onChange={(e) => onStepMinutes(Number(e.target.value))}
          className={`min-w-0 flex-1 ${isLive ? "accent-cyan-400" : "accent-amber-400"}`}
          aria-label={isLive ? "Nowcast lead time" : "Historical storm time"}
        />
        <span className="hidden whitespace-nowrap font-mono text-[11px] text-cyan-300 sm:inline">
          {isLive
            ? `${formatLiveClock(validTimeUtc, stepMinutes)} · +${stepMinutes}m`
            : formatStormClock(histStart, stepMinutes)}
        </span>
        <FastForward className="h-3.5 w-3.5 text-slate-500" aria-hidden />
      </div>
    </footer>
  );
}
