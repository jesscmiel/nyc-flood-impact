import { useEffect } from "react";
import { Box, Route, X } from "lucide-react";
import type { ClassifiedAsset } from "@/lib/types";
import { depthAt, fmtUsd, frameLabel, lifelineCategory, peakOf, severityOf, type Severity } from "@/lib/assets";

export interface AssetInspectorProps {
  asset: ClassifiedAsset;
  frame: number;
  live: boolean;
  t0Utc?: string | null;
  topBreachRank: number | null;
  /** FloodNet-measured model depth bias (m) from Validate; shows depth with that bias removed beside the raw depth. */
  depthBiasM?: number | null;
  /** Shift left of a right-hand drawer (Dispatch) so both stay visible. */
  shifted?: boolean;
  onClose: () => void;
  onDispatch: () => void;
  onInspect3D: () => void;
}

const SEVERITY_STYLE: Record<Severity, string> = {
  CRITICAL: "border-rose-400/70 bg-rose-500/15 text-rose-100",
  ELEVATED: "border-amber-400/70 bg-amber-500/15 text-amber-100",
  MONITORING: "border-cyan-400/60 bg-cyan-500/10 text-cyan-100",
};

export function AssetInspector({
  asset,
  frame,
  live,
  t0Utc,
  topBreachRank,
  depthBiasM,
  shifted = false,
  onClose,
  onDispatch,
  onInspect3D,
}: AssetInspectorProps) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const now = depthAt(asset, frame);
  const peak = peakOf(asset);
  const sev = severityOf(now);
  const damage = asset.damage_usd;
  const adjusted = asset.damage_usd_bias_adjusted;
  // Same rule as the loss model: the peak is lowered by the bias, the time course is kept.
  const bias = Number(depthBiasM ?? 0);
  const keep = peak.depth > 0 && bias > 0 ? Math.max(0, peak.depth - bias) / peak.depth : 1;
  const nowAdj = now * keep;
  const peakAdj = peak.depth * keep;
  const where = [asset.borough_name, asset.locator].filter(Boolean).join(" · ");

  return (
    <section
      className={`desk-glass pointer-events-auto absolute bottom-32 ${shifted ? "right-[min(436px,94vw)]" : "right-3"} z-40 w-[320px] rounded-lg border border-slate-700/80 p-3 font-mono text-[11px] text-slate-200 shadow-2xl`}
      role="dialog"
      aria-label={`Asset inspector: ${asset.name}`}
      data-testid="asset-inspector"
      data-asset-id={asset.id}
    >
      <header className="mb-2 flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="text-[9px] uppercase tracking-wider text-slate-500">{lifelineCategory(asset)}</p>
          <h3 className="truncate font-sans text-sm font-semibold text-slate-50" title={asset.name}>
            {asset.name || asset.id}
          </h3>
          <p className="truncate text-[10px] text-slate-400" title={where}>
            {where || "—"}
          </p>
          {asset.lat != null && asset.lon != null ? (
            <p className="text-[10px] text-slate-500">
              {Number(asset.lat).toFixed(5)}°N, {Math.abs(Number(asset.lon)).toFixed(5)}°W
            </p>
          ) : null}
        </div>
        <button
          type="button"
          className="desk-btn !px-1.5"
          onClick={onClose}
          aria-label="Close inspector (Esc)"
          title="Close (Esc)"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </header>

      <div className="mb-2 flex items-center gap-2">
        <span
          className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold tracking-wider ${SEVERITY_STYLE[sev]}`}
          data-testid="inspector-severity"
        >
          {sev}
        </span>
        <span className="text-[10px] text-slate-400">
          {topBreachRank != null ? `Top-8 breach #${topBreachRank}` : "Not in Top-8 breaches"}
        </span>
      </div>

      <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5">
        <div>
          <dt className="text-[9px] uppercase tracking-wider text-slate-500">Depth now</dt>
          <dd className="text-slate-50" data-testid="inspector-depth-now">
            {now.toFixed(2)} m · {(now * 39.3701).toFixed(1)} in
          </dd>
          <dd className="text-[10px] text-slate-500">{frameLabel(frame, { live, t0Utc })}</dd>
          {bias > 0 ? (
            <dd className="text-[10px] text-cyan-300" data-testid="inspector-depth-adjusted">
              FloodNet-adjusted {nowAdj.toFixed(2)} m
            </dd>
          ) : null}
        </div>
        <div>
          <dt className="text-[9px] uppercase tracking-wider text-slate-500">Forecast peak</dt>
          <dd className="text-slate-50">{peak.depth.toFixed(2)} m</dd>
          <dd className="text-[10px] text-slate-500">{frameLabel(peak.frame, { live, t0Utc })}</dd>
          {bias > 0 ? <dd className="text-[10px] text-cyan-300">FloodNet-adjusted {peakAdj.toFixed(2)} m</dd> : null}
        </div>
        <div className="col-span-2 border-t border-slate-800 pt-1.5">
          <dt className="text-[9px] uppercase tracking-wider text-slate-500">Estimated damage at peak</dt>
          <dd className="text-base text-slate-50" data-testid="inspector-damage">
            {damage != null ? fmtUsd(damage) : "—"}
            {asset.damage_ratio != null && asset.replacement_usd ? (
              <span className="ml-1 text-[10px] text-slate-400">
                {(asset.damage_ratio * 100).toFixed(0)}% of {fmtUsd(asset.replacement_usd)} exposed value
              </span>
            ) : null}
          </dd>
          {adjusted != null ? (
            <dd className="text-[10px] text-slate-500">Bias-adjusted (Validate depth bias removed): {fmtUsd(adjusted)}</dd>
          ) : null}
        </div>
      </dl>

      <div className="mt-3 grid grid-cols-2 gap-2">
        <button
          type="button"
          className="desk-btn justify-center !py-1.5 text-[10px]"
          onClick={onDispatch}
          data-testid="inspector-dispatch"
        >
          <Route className="h-3.5 w-3.5" aria-hidden /> Dispatch via cuOpt
        </button>
        <button
          type="button"
          className="desk-btn justify-center !py-1.5 text-[10px]"
          onClick={onInspect3D}
          data-testid="inspector-3d"
        >
          <Box className="h-3.5 w-3.5" aria-hidden /> Inspect 3D Block
        </button>
      </div>
    </section>
  );
}
