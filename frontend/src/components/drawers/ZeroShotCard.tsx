import { useEffect, useState } from "react";
import { zeroShotAudit } from "@/lib/api";
import type { ZeroShotAudit } from "@/lib/types";

const pct = (x: number | null | undefined) => (x == null ? "–" : `${Math.round(x * 100)}%`);
const th = (h: number | null) => (h == null ? "never" : `T+${h}h`);

function Tile({ title, children, testid }: { title: string; children: React.ReactNode; testid?: string }) {
  return (
    <div className="rounded border border-slate-700/70 bg-slate-900/60 p-2" data-testid={testid}>
      <p className="mb-1 font-mono text-[9px] uppercase tracking-widest text-slate-500">{title}</p>
      {children}
    </div>
  );
}

/** Blind / zero-shot Ida audit (scripts/validate_ida_assets.py) beside the live sensor-assimilation lift. */
export function ZeroShotCard() {
  const [audit, setAudit] = useState<ZeroShotAudit | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    zeroShotAudit()
      .then(setAudit)
      .catch((e) => setErr(e instanceof Error ? e.message : String(e)));
  }, []);

  if (err) {
    return (
      <p className="rounded border border-amber-500/40 bg-amber-950/30 p-2 text-amber-200" data-testid="zeroshot-missing">
        Zero-shot audit unavailable: run <code>scripts/validate_ida_assets.py</code>.
      </p>
    );
  }
  if (!audit) return <p className="text-slate-500">Loading zero-shot audit…</p>;

  const h = audit.headline;
  const q50 = h.lifeline_ranking.P50;
  const c50 = h.corridors.P50;
  const c90 = h.corridors.P90;
  const on = h.onset_vs_floodnet;
  const as = h.assimilation;

  return (
    <section className="space-y-2" data-testid="zeroshot-card" aria-label="Pre-storm predictive skill, zero-shot">
      <div>
        <h3 className="text-[13px] font-semibold text-slate-100">Pre-Storm Predictive Skill (Zero-Shot)</h3>
        <p className="text-[10px] leading-snug text-slate-400">
          Blind: raw P50 / P90 SFINCS, no Ida depth tuning. Ida hindcast forced with <em>observed</em> rain, so these are not forecast
          skill. Scored against 311 reports, FloodNet and the team-supplied closure list.
        </p>
      </div>

      <Tile title="Highway corridors flagged impassable (≥ 0.30 m)" testid="zeroshot-corridors">
        {(["P50", "P90"] as const).map((q) => {
          const c = h.corridors[q];
          return (
            <p key={q} className="leading-snug text-slate-200">
              <span className="font-mono text-slate-400">{q}</span>{" "}
              <b>
                {c["flagged_by_T+14h"]}/{c.n_scorable}
              </b>{" "}
              by T+14h · <b>{c["flagged_by_T+6h"]}/{c.n_scorable}</b> by T+6h
            </p>
          );
        })}
        <ul className="mt-1 flex flex-wrap gap-1">
          {c50.detail.map((d) => (
            <li
              key={d.name}
              className={`rounded border px-1.5 py-0.5 font-mono text-[10px] ${
                d["first_h_ge_0.30m"] == null ? "border-red-500/50 text-red-300" : "border-emerald-500/40 text-emerald-300"
              }`}
              title={`${d.n_311_within_400m} flood-type 311 reports within 400 m`}
            >
              {d.name} · {d["first_h_ge_0.30m"] == null ? `missed (peak ${d.peak_m.toFixed(2)} m)` : th(d["first_h_ge_0.30m"])}
            </li>
          ))}
        </ul>
        {c50.not_scorable.length ? (
          <p className="mt-1 text-[10px] text-slate-500">{c50.not_scorable.join(", ")}: not in the routing graph, so not scored.</p>
        ) : null}
        {c90.missed.length ? (
          <p className="mt-0.5 text-[10px] text-slate-500">P90 also misses: {c90.missed.join(", ")}.</p>
        ) : null}
      </Tile>

      <Tile title="Lifeline ranking vs 311 flood reports (proxy)" testid="zeroshot-ranking">
        <p className="text-slate-200">
          Rank AUC <b>{q50.auc?.toFixed(2)}</b> <span className="text-slate-500">(0.5 = chance)</span> · lift <b>{q50["lift_T+14h"].toFixed(2)}×</b> ·
          recall <b>{pct(q50["recall_T+14h"])}</b> at T+14h
        </p>
        <p className="mt-0.5 text-[10px] text-slate-400">
          By type (AUC):{" "}
          {Object.entries(q50.auc_by_type)
            .map(([t, a]) => `${t} ${a?.toFixed(2)}`)
            .join(" · ")}
          . {q50.n_assets} lifelines; {pct(q50.base_rate_311)} have a 311 report nearby. Subway proxies are weak.
        </p>
      </Tile>

      <Tile title="Timing vs FloodNet" testid="zeroshot-timing">
        <p className="text-slate-200">
          {on.median_model_early_h != null ? (
            <>
              Model crossed 0.30 m <b>{on.median_model_early_h} h earlier</b> than the {on["n_sensors_crossing_0.30m"]} sensors that reached it.
            </>
          ) : (
            "No sensor reached 0.30 m."
          )}
        </p>
        <p className="text-[10px] text-slate-400">
          That is an onset-timing bias, not extra warning. Peak depth: RMSE {h.sensors.peak_rmse_m} m, bias +{h.sensors.peak_bias_m} m (
          {h.sensors.n} sensors).
        </p>
      </Tile>

      <Tile title="Live sensor assimilation (FloodNet + NOAA tide)" testid="zeroshot-assim">
        {as.status === "ok" ? (
          <p className="text-slate-200">
            Depth RMSE <b>{as.rmse_prior_m?.toFixed(3)}</b> → <b>{as.rmse_assimilated_m?.toFixed(3)} m</b> (−{as.rmse_reduction_pct}%)
            <span className="text-slate-500"> · leave-one-sensor-out, n={as.n_pairs}</span>
          </p>
        ) : (
          <p className="text-slate-400">Not computed.</p>
        )}
        <p className="text-[10px] text-slate-400">
          FloodNet first reports at T+{as.first_floodnet_reading_h}h, so there is nothing to assimilate at T+6h; the lift appears once sensors report.
        </p>
      </Tile>

      <Tile title="Hospital access flagged by cuOpt (model-only, unscored)" testid="zeroshot-hospitals">
        {(["P50", "P90"] as const).map((q) => (
          <p key={q} className="text-[11px] leading-snug text-slate-300">
            <span className="font-mono text-slate-500">{q}</span>{" "}
            {Object.entries(h.hospital_first_flagged[q])
              .map(([n, t]) => `${n.replace("NYC Health + Hospitals/", "")} ${t}`)
              .join(" · ") || "none"}
          </p>
        ))}
      </Tile>

      <details className="text-[10px] text-slate-400">
        <summary className="cursor-pointer select-none">What this does and does not show</summary>
        <ul className="mt-1 space-y-1">
          {Object.entries(audit.provenance).map(([k, v]) => (
            <li key={k} className="leading-snug">
              <span className="font-mono text-slate-500">{k}</span> — {v}
            </li>
          ))}
          <li className="leading-snug">
            With the in-sample +0.566 m offset applied, recall at T+14h falls from {pct(q50["recall_T+14h"])} to{" "}
            {pct(q50["recall_T+14h_with_in_sample_offset"])}.
          </li>
        </ul>
      </details>
    </section>
  );
}
