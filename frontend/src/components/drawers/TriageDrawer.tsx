import { useMemo, useState } from "react";
import { X } from "lucide-react";
import type { ClassifiedAsset, SceneData } from "@/lib/types";

export interface TriageDrawerProps {
  scene: SceneData | null;
  currentHour?: number;
  selectedAssetId?: string | null;
  onSelectAsset?: (id: string | null) => void;
  onClose: () => void;
}

type TriageFilter = "breaches" | "311";

function hourDepth(a: ClassifiedAsset, hour: number): number {
  const arr = a.depth_hourly ?? a.hourly_depth_m;
  if (arr?.length) {
    const i = Math.max(0, Math.min(arr.length - 1, hour));
    return Number(arr[i] ?? 0) || 0;
  }
  return Number(a.peak_depth_m ?? a.depth_m ?? 0) || 0;
}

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

  const critical = assets
    .filter((a) => {
      const t = (a.type || "").toLowerCase();
      return t === "subway" || t === "hospital" || t === "substation";
    })
    .map((a) => ({ a, d: hourDepth(a, currentHour) }))
    .filter((row) => row.d >= 0.15)
    .sort((x, y) => y.d - x.d)
    .slice(0, 8);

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
                  <th className="py-1">Type</th>
                </tr>
              </thead>
              <tbody>
                {critical.length === 0 ? (
                  <tr>
                    <td colSpan={3} className="py-3 text-slate-500">
                      No critical breaches above threshold.
                    </td>
                  </tr>
                ) : (
                  critical.map(({ a, d }) => (
                    <tr
                      key={a.id}
                      className={`cursor-pointer border-b border-slate-800/80 ${
                        selectedAssetId === a.id ? "bg-cyan-500/10" : "hover:bg-slate-900/50"
                      }`}
                      onClick={() => onSelectAsset?.(selectedAssetId === a.id ? null : a.id)}
                    >
                      <td className="py-1 pr-2 text-slate-200">{a.name}</td>
                      <td className="py-1 pr-2 text-cyan-300">{d.toFixed(2)} m</td>
                      <td className="py-1 text-amber-200/90">{a.type ?? "—"}</td>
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
