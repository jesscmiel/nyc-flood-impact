import type { ClassifiedAsset } from "@/lib/types";

/** Depth at a timeline frame (10-minute step index), clamped to the series. */
export function depthAt(a: ClassifiedAsset, frame: number): number {
  const arr = a.depth_hourly ?? a.hourly_depth_m;
  if (!arr || !arr.length) return Number(a.depth_m ?? a.peak_depth_m ?? 0) || 0;
  const v = Number(arr[Math.max(0, Math.min(arr.length - 1, frame))] ?? 0);
  return Number.isFinite(v) ? v : 0;
}

/** Peak depth and the frame it occurs at. */
export function peakOf(a: ClassifiedAsset): { depth: number; frame: number } {
  const arr = a.depth_hourly ?? a.hourly_depth_m;
  if (!arr || !arr.length) return { depth: Number(a.peak_depth_m ?? 0) || 0, frame: 0 };
  let best = 0;
  for (let i = 1; i < arr.length; i++) if (Number(arr[i]) > Number(arr[best])) best = i;
  return { depth: Number(arr[best]) || 0, frame: best };
}

export const ASSET_THRESHOLD_M = 0.15;
export const TOP_BREACHES = 8;
const LIFELINE_TYPES = new Set(["subway", "hospital", "substation"]);

export function isLifeline(a: ClassifiedAsset): boolean {
  return LIFELINE_TYPES.has((a.type || "").toLowerCase());
}

/** The Top-8 breaches shown as map pulses and in the Triage list (one rule everywhere). */
export function topBreaches(assets: ClassifiedAsset[], frame: number): { a: ClassifiedAsset; d: number }[] {
  return assets
    .filter(isLifeline)
    .map((a) => ({ a, d: depthAt(a, frame) }))
    .filter((row) => row.d >= ASSET_THRESHOLD_M && row.a.lon != null && row.a.lat != null)
    .sort((x, y) => y.d - x.d)
    .slice(0, TOP_BREACHES);
}

export type Severity = "CRITICAL" | "ELEVATED" | "MONITORING";

/** Same cut-offs as the map rings: above 0.5 m critical, at or above 0.15 m compromised, else monitoring. */
export function severityOf(depthM: number): Severity {
  if (depthM > 0.5) return "CRITICAL";
  if (depthM >= ASSET_THRESHOLD_M) return "ELEVATED";
  return "MONITORING";
}

export function lifelineCategory(a: ClassifiedAsset): string {
  const t = (a.type || "").toLowerCase();
  if (t === "hospital") return "Hospital";
  if (t === "substation") return "Electrical substation";
  if (t === "subway") return "Subway entrance";
  if (t === "road") return /tunnel|bridge|approach/i.test(a.name || "") ? "Tunnel / bridge approach" : "Arterial roadway";
  if (t === "building") return "Building";
  return t ? t.replace(/_/g, " ") : "Asset";
}

export function fmtUsd(usd: number | null | undefined): string {
  const v = Number(usd ?? 0);
  if (!Number.isFinite(v) || v <= 0) return "$0";
  if (v >= 1e9) return `$${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(v >= 1e8 ? 0 : 1)}M`;
  if (v >= 1e3) return `$${(v / 1e3).toFixed(0)}K`;
  return `$${v.toFixed(0)}`;
}

/** Timeline label for a frame: live wall clock from t0, historical T+h:mm. */
export function frameLabel(frame: number, opts: { live: boolean; t0Utc?: string | null }): string {
  const mins = frame * 10;
  if (opts.live && opts.t0Utc) {
    const t = Date.parse(opts.t0Utc);
    if (Number.isFinite(t)) {
      const d = new Date(t + mins * 60_000);
      const clock = d.toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" });
      return `${clock} ET (+${mins}m)`;
    }
  }
  const hh = Math.floor(mins / 60);
  const mm = mins % 60;
  return mm ? `T+${hh}h ${String(mm).padStart(2, "0")}m` : `T+${hh}h`;
}
