import { useCallback, useEffect, useRef, useState } from "react";
import type { EventMode } from "@/lib/types";

export type PlaybackSpeed = 1 | 2 | 4;

export interface UseTimelineOptions {
  mode?: EventMode;
  initialHour?: number;
  initialStepMinutes?: number;
  /** Frames in the serving live snapshot (19 for the interactive 3 h preset, 37 for full 6 h). */
  liveSteps?: number;
}

export interface UseTimelineResult {
  /** Step index: Live 0–36, Historical 0–144 (10-minute frames). */
  hour: number;
  setHour: (h: number) => void;
  /** Lead time in minutes (0, 10, …). Live max 360; Historical max 1440. */
  stepMinutes: number;
  setStepMinutes: (m: number) => void;
  playing: boolean;
  togglePlay: () => void;
  speed: PlaybackSpeed;
  setSpeed: (s: PlaybackSpeed) => void;
  jumpToPeak: () => void;
  /** Peak step index (Live ~12 = T+2h; Historical 84 = T+14h). */
  peakHour: number;
  mode: EventMode;
}

/** Play cadence: 1x=400ms, 2x=200ms, 4x=100ms (all frames are pre-mounted; Play never waits). */
const BASE_MS_PER_STEP = 400;
export const LIVE_STEP_MINUTES = 10;
export const LIVE_MAX_MINUTES = 360;
export const LIVE_N_STEPS = LIVE_MAX_MINUTES / LIVE_STEP_MINUTES + 1; // 37

export const HIST_STEP_MINUTES = 10;
export const HIST_MAX_MINUTES = 24 * 60; // 1440
export const HIST_N_STEPS = HIST_MAX_MINUTES / HIST_STEP_MINUTES + 1; // 145
/** Ida peak ~ T+14h → step index 84 */
export const HIST_PEAK_STEP = (14 * 60) / HIST_STEP_MINUTES;

export function useTimeline(opts: UseTimelineOptions = {}): UseTimelineResult {
  const mode = opts.mode ?? "live";
  const isLive = mode === "live";
  const minHour = 0;
  const peakHour = isLive ? 12 : HIST_PEAK_STEP;
  const [hour, setHourState] = useState(() => {
    if (isLive) return Math.floor((opts.initialStepMinutes ?? 0) / LIVE_STEP_MINUTES);
    if (opts.initialStepMinutes != null) return Math.floor(opts.initialStepMinutes / HIST_STEP_MINUTES);
    return Math.floor((opts.initialHour ?? 0) * (60 / HIST_STEP_MINUTES));
  });
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState<PlaybackSpeed>(1);
  const hourRef = useRef(hour);
  hourRef.current = hour;
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const liveStepsRef = useRef(opts.liveSteps ?? LIVE_N_STEPS);
  liveStepsRef.current = Math.max(2, opts.liveSteps ?? LIVE_N_STEPS);

  const setHour = useCallback((h: number) => {
    const max = modeRef.current === "live" ? liveStepsRef.current - 1 : HIST_N_STEPS - 1;
    setHourState(Math.min(max, Math.max(0, Math.round(h))));
  }, []);

  const stepMinutes = hour * (isLive ? LIVE_STEP_MINUTES : HIST_STEP_MINUTES);

  const setStepMinutes = useCallback((m: number) => {
    if (modeRef.current === "live") {
      const clamped = Math.min((liveStepsRef.current - 1) * LIVE_STEP_MINUTES, Math.max(0, m));
      setHourState(Math.round(clamped / LIVE_STEP_MINUTES));
    } else {
      const clamped = Math.min(HIST_MAX_MINUTES, Math.max(0, m));
      setHourState(Math.round(clamped / HIST_STEP_MINUTES));
    }
  }, []);

  const togglePlay = useCallback(() => setPlaying((p) => !p), []);

  const jumpToPeak = useCallback(() => {
    setHour(peakHour);
  }, [setHour, peakHour]);

  useEffect(() => {
    if (mode === "live") {
      setHourState(0);
      setPlaying(false);
    } else {
      setHourState(HIST_PEAK_STEP);
      setPlaying(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode]);

  // Play only advances the step index: every frame is already a resident GPU layer, so no gate/await.
  useEffect(() => {
    if (!playing) return;
    const max = mode === "live" ? liveStepsRef.current - 1 : HIST_N_STEPS - 1;
    const id = window.setInterval(() => {
      const next = hourRef.current + 1;
      if (next > max) {
        setPlaying(false);
        setHourState(minHour);
        return;
      }
      hourRef.current = next;
      setHourState(next);
    }, BASE_MS_PER_STEP / speed);
    return () => window.clearInterval(id);
  }, [playing, speed, mode]);

  return {
    hour,
    setHour,
    stepMinutes,
    setStepMinutes,
    playing,
    togglePlay,
    speed,
    setSpeed,
    jumpToPeak,
    peakHour,
    mode,
  };
}
