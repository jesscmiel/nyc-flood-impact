import { useState } from "react";
import { Loader2, X } from "lucide-react";
import { archiveSnapshot } from "@/lib/api";
import type { ArchiveSnapshotResult, SceneData } from "@/lib/types";
import { EnsembleVerification } from "./EnsembleVerification";
import { ZeroShotCard } from "./ZeroShotCard";

export interface ValidationDrawerProps {
  scene: SceneData | null;
  hour: number;
  sewer: number;
  onClose: () => void;
  eventId: string;
}

export function ValidationDrawer({ scene, hour, sewer, onClose, eventId }: ValidationDrawerProps) {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<ArchiveSnapshotResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const metrics = scene?.validation_metrics ?? {};

  async function archive() {
    setLoading(true);
    setError(null);
    try {
      const res = await archiveSnapshot({
        event_id: eventId,
        sewer_blockage_pct: sewer,
        hour,
      });
      setResult(res);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setResult(null);
    } finally {
      setLoading(false);
    }
  }

  return (
    <aside className="desk-drawer left-3 top-24 !max-h-[min(84vh,760px)] !w-[min(470px,94vw)]">
      <div className="flex items-center justify-between border-b border-desk-border px-3 py-2">
        <h2 className="text-sm font-semibold text-cyan-100">Validation & archive</h2>
        <button type="button" className="desk-btn !px-1.5" onClick={onClose} aria-label="Close">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      <div className="space-y-3 overflow-y-auto p-3 text-xs">
        {eventId !== "live" ? <ZeroShotCard /> : null}
        {eventId !== "live" ? <EnsembleVerification sewer={sewer} /> : null}
        {eventId === "live" ? (
        <div className="rounded border border-desk-border bg-slate-900/70 p-2 font-mono text-[10px]">
          <p className="text-slate-500">Assimilate live</p>
          {scene?.live_telemetry?.assimilated ? (
            <p className="text-emerald-300">
              {scene.live_telemetry.rmse_badge} · {JSON.stringify(scene.live_telemetry.sources)} · diagnostic only
              (not applied to cells)
            </p>
          ) : (
            <p className="text-amber-300">
              {scene?.live_telemetry?.reason || scene?.live_telemetry?.error || "off"}
            </p>
          )}
        </div>
        ) : null}
        <MetricsPanel metrics={metrics} demSha={scene?.dem_sha} />
        <button type="button" className="desk-btn desk-btn-primary w-full justify-center" onClick={archive}>
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
          Snapshot storm archive
        </button>
        {error ? <p className="text-red-400">{error}</p> : null}
        {result ? (
          <pre className="max-h-48 overflow-auto rounded border border-desk-border bg-slate-950 p-2 font-mono text-[10px] text-slate-300">
            {JSON.stringify(result, null, 2)}
          </pre>
        ) : null}
      </div>
    </aside>
  );
}

function MetricsPanel({
  metrics,
  demSha,
}: {
  metrics: Record<string, unknown>;
  demSha?: string;
}) {
  const entries = Object.entries(metrics).filter(([, v]) => v === null || typeof v !== "object");
  return (
    <div className="space-y-2">
      {demSha ? (
        <p className="font-mono text-[10px] text-slate-500">DEM SHA {demSha.slice(0, 12)}…</p>
      ) : null}
      {entries.length === 0 ? (
        <p className="text-slate-500">No validation metrics in current scene.</p>
      ) : (
        <ul className="space-y-1 font-mono text-[11px]">
          {entries.slice(0, 30).map(([k, v]) => (
            <li key={k} className="flex justify-between gap-2 border-b border-slate-800/80 py-1">
              <span className="text-slate-500">{k}</span>
              <span className="text-cyan-200">{typeof v === "number" ? v.toFixed(3) : v === null ? "—" : String(v)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}