import { useEffect, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";
import type { ClassifiedAsset, SceneData } from "@/lib/types";
import { depthAt, fmtUsd, lifelineCategory, topBreaches } from "@/lib/assets";

export interface TriageDrawerProps {
  scene: SceneData | null;
  currentHour?: number;
  selectedAssetId?: string | null;
  onSelectAsset?: (id: string | null) => void;
  onClose: () => void;
}

type TriageFilter = "breaches" | "311";

const SECTOR_ORDER = ["buildings", "lifelines_transit", "arterial_roads"] as const;

export function TriageDrawer({
  scene,
  currentHour = 14,
  selectedAssetId,
  onSelectAsset,
  onClose,
}: TriageDrawerProps) {
  const [filter, setFilter] = useState<TriageFilter>("breaches");
  const assets: ClassifiedAsset[] = scene?.assets ?? scene?.classified_assets ?? [];
  const kpis = scene?.kpis ?? {};
  const reports311 = scene?.reports_311?.features ?? [];

  const critical: { a: ClassifiedAsset; d: number; rank: number | null }[] = topBreaches(assets, currentHour).map(
    (row, i) => ({ ...row, rank: i + 1 }),
  );
  // An asset picked on the map that is not in the Top 8 is pinned above the list so it is always visible.
  if (selectedAssetId && !critical.some((r) => r.a.id === selectedAssetId)) {
    const sel = assets.find((a) => a.id === selectedAssetId);
    if (sel) critical.unshift({ a: sel, d: depthAt(sel, currentHour), rank: null });
  }
  const loss = scene?.loss;
  const listRef = useRef<HTMLTableSectionElement>(null);
  useEffect(() => {
    if (!selectedAssetId) return;
    const row = listRef.current?.querySelector<HTMLElement>(`[data-asset-id="${CSS.escape(selectedAssetId)}"]`);
    row?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [selectedAssetId, filter]);

  const feed311 = useMemo(
    () =>
      [...reports311]
        .sort((a, b) =>
          String(b.properties?.created_date || "").localeCompare(String(a.properties?.created_date || "")),
        )
        .slice(0, 40),
    [reports311],
  );

  return (
    <aside className="desk-drawer left-3 top-24">
      <div className="flex items-center justify-between border-b border-desk-border px-3 py-2">
        <h2 className="text-sm font-semibold text-cyan-100">Triage HUD</h2>
        <button type="button" className="desk-btn !px-1.5" onClick={onClose} aria-label="Close">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      <div className="flex-1 overflow-y-auto p-3 text-xs">
        <div className="mb-3 grid grid-cols-2 gap-2 font-mono">
          {Object.entries(kpis)
            .slice(0, 6)
            .map(([k, v]) => (
              <div key={k} className="rounded border border-desk-border bg-slate-900/60 p-2">
                <div className="text-[10px] uppercase text-slate-500">{k.replace(/_/g, " ")}</div>
                <div className="text-cyan-200">{typeof v === "number" ? v.toFixed(2) : String(v)}</div>
              </div>
            ))}
        </div>
        {loss?.sectors ? (
          <section className="mb-3 rounded border border-desk-border bg-slate-900/60 p-2 font-mono" data-testid="loss-breakdown">
            <div className="flex items-baseline justify-between">
              <p className="text-[10px] uppercase tracking-wider text-slate-500">Estimated loss at forecast peak</p>
              <p className="text-sm text-slate-50" data-testid="loss-total">
                {fmtUsd((loss.total_musd ?? 0) * 1e6)}
              </p>
            </div>
            <table className="mt-1 w-full text-[11px]">
              <tbody>
                {SECTOR_ORDER.map((k) => {
                  const sct = loss.sectors?.[k];
                  if (!sct) return null;
                  const adj = loss.bias_adjusted?.sectors?.[k];
                  const share = loss.total_musd ? sct.musd / loss.total_musd : 0;
                  return (
                    <tr key={k} className="border-t border-slate-800/80">
                      <td className="py-1 pr-2 text-slate-300">
                        {sct.label}
                        <div className="mt-0.5 h-1 rounded bg-slate-800">
                          <div className="h-1 rounded bg-slate-400" style={{ width: `${Math.round(share * 100)}%` }} />
                        </div>
                      </td>
                      <td className="py-1 pr-2 text-right text-slate-50">{fmtUsd(sct.musd * 1e6)}</td>
                      <td className="py-1 text-right text-[10px] text-slate-500">
                        {sct.n_damaged}/{sct.n_assets}
                        {adj ? <div title="Validate depth bias removed">adj {fmtUsd(adj.musd * 1e6)}</div> : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {loss.bias_adjusted ? (
              <p className="mt-1 text-[10px] text-slate-400">
                Bias-adjusted total {fmtUsd(loss.bias_adjusted.total_musd * 1e6)} (−{loss.bias_adjusted.depth_bias_m.toFixed(2)} m{" "}
                {loss.bias_source ? `· ${loss.bias_source}` : ""})
              </p>
            ) : null}
            <details className="mt-1 text-[10px] text-slate-500">
              <summary className="cursor-pointer">Method & assumptions</summary>
              <p className="mt-1">{loss.method}</p>
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {(loss.basis ?? []).map((b) => (
                  <li key={b}>{b}</li>
                ))}
              </ul>
            </details>
          </section>
        ) : loss?.error ? (
          <p className="mb-3 text-[10px] text-red-300">Loss model error: {loss.error}</p>
        ) : null}
        <div className="mb-2 flex gap-1">
          <button
            type="button"
            className={`desk-seg-btn ${filter === "breaches" ? "!bg-cyan-500/20" : ""}`}
            data-active={filter === "breaches"}
            onClick={() => setFilter("breaches")}
          >
            Breaches
          </button>
          <button
            type="button"
            className={`desk-seg-btn ${filter === "311" ? "!bg-amber-500/20" : ""}`}
            data-active={filter === "311"}
            onClick={() => setFilter("311")}
          >
            311 Feed ({feed311.length})
          </button>
        </div>
        {filter === "breaches" ? (
          <>
            <p className="mb-1 font-mono text-[10px] uppercase tracking-wider text-slate-500">
              Top 8 Critical Breaches @ T+{Math.floor((currentHour * 10) / 60)}h{String((currentHour * 10) % 60).padStart(2, "0")}m
            </p>
            <table className="w-full border-collapse font-mono text-[11px]">
              <thead>
                <tr className="border-b border-desk-border text-left text-slate-500">
                  <th className="py-1 pr-2">Asset</th>
                  <th className="py-1 pr-2">Depth</th>
                  <th className="py-1 pr-2">Type</th>
                  <th className="py-1 text-right">Damage</th>
                </tr>
              </thead>
              <tbody ref={listRef}>
                {critical.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="py-3 text-slate-500">
                      No critical breaches above threshold.
                    </td>
                  </tr>
                ) : (
                  critical.map(({ a, d, rank }) => (
                    <tr
                      key={a.id}
                      data-asset-id={a.id}
                      data-testid="triage-row"
                      aria-selected={selectedAssetId === a.id}
                      tabIndex={0}
                      className={`cursor-pointer border-b border-slate-800/80 outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 ${
                        selectedAssetId === a.id
                          ? "bg-cyan-500/15 shadow-[inset_3px_0_0_#f8fafc]"
                          : "hover:bg-slate-900/50"
                      }`}
                      onClick={() => onSelectAsset?.(a.id)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          onSelectAsset?.(a.id);
                        }
                      }}
                    >
                      <td className="py-1 pr-2 text-slate-200">
                        <span className="mr-1 text-[10px] text-slate-500">{rank != null ? `#${rank}` : "sel"}</span>
                        {a.name}
                      </td>
                      <td className="py-1 pr-2 text-cyan-300">{d.toFixed(2)} m</td>
                      <td className="py-1 pr-2 text-amber-200/90">{lifelineCategory(a)}</td>
                      <td className="py-1 text-right text-slate-300">{a.damage_usd != null ? fmtUsd(a.damage_usd) : "—"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </>
        ) : (
          <ul className="space-y-2 font-mono text-[11px]">
            {feed311.length === 0 ? (
              <li className="text-slate-500">No flood/drainage 311 reports in the last 24h cache.</li>
            ) : (
              feed311.map((f) => (
                <li
                  key={String(f.properties?.id)}
                  className="rounded border border-desk-border bg-slate-900/50 p-2"
                >
                  <div className={f.properties?.is_catch_basin ? "text-teal-300" : "text-amber-300"}>
                    {f.properties?.descriptor || "Flood report"}
                  </div>
                  <div className="text-slate-300">{f.properties?.address || "—"}</div>
                  <div className="text-[10px] text-slate-500">
                    {f.properties?.created_date || "—"} · {f.properties?.status || "—"}
                  </div>
                </li>
              ))
            )}
          </ul>
        )}
      </div>
    </aside>
  );
}
