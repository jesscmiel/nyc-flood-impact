import { useEffect, useMemo, useState } from "react";
import { Loader2 } from "lucide-react";
import { validationEnsemble } from "@/lib/api";
import type { EnsembleVerification as EV } from "@/lib/types";

/** Validated (dark, #0b1220) categorical pair: model = blue slot 1, observed = orange slot 2. */
const MODEL = "#338ced";
const OBS = "#e76624";
const GRID = "#1e293b";
const INK = "#94a3b8";

const W = 420;
const PAD_L = 38;
const PAD_R = 10;
const PANEL_H = 92;
const HOURS = 25;

type Panel = {
  key: string;
  title: string;
  unit: string;
  lo?: number[];
  hi?: number[];
  mid?: number[];
  obs: number[];
  obsBars?: boolean;
  fmt: (v: number) => string;
};

function xOf(h: number): number {
  return PAD_L + (h / (HOURS - 1)) * (W - PAD_L - PAD_R);
}

function PanelSvg({ p, hover, onHover }: { p: Panel; hover: number | null; onHover: (h: number | null) => void }) {
  const vmax = Math.max(1e-6, ...p.obs, ...(p.hi ?? []), ...(p.mid ?? [])) * 1.08;
  const y = (v: number) => 8 + (1 - v / vmax) * (PANEL_H - 22);
  const base = y(0);
  const line = (arr: number[]) => arr.map((v, h) => `${h ? "L" : "M"}${xOf(h).toFixed(1)},${y(v).toFixed(1)}`).join("");
  const band =
    p.lo && p.hi
      ? `${line(p.hi)}${p.lo
          .map((v, h) => [h, v] as const)
          .reverse()
          .map(([h, v]) => `L${xOf(h).toFixed(1)},${y(v).toFixed(1)}`)
          .join("")}Z`
      : null;
  const ticks = [0, vmax / 2 / 1.08, vmax / 1.08];
  const bw = ((W - PAD_L - PAD_R) / (HOURS - 1)) * 0.62;
  return (
    <svg
      viewBox={`0 0 ${W} ${PANEL_H}`}
      className="w-full"
      role="img"
      aria-label={`${p.title} (${p.unit}), T+0 to T+24 h`}
      onMouseLeave={() => onHover(null)}
      onMouseMove={(e) => {
        const r = (e.currentTarget as SVGSVGElement).getBoundingClientRect();
        const px = ((e.clientX - r.left) / r.width) * W;
        const h = Math.round(((px - PAD_L) / (W - PAD_L - PAD_R)) * (HOURS - 1));
        onHover(h >= 0 && h < HOURS ? h : null);
      }}
    >
      {ticks.map((t) => (
        <g key={t}>
          <line x1={PAD_L} x2={W - PAD_R} y1={y(t)} y2={y(t)} stroke={GRID} strokeWidth={1} />
          <text x={PAD_L - 4} y={y(t) + 3} fontSize={8} fill={INK} textAnchor="end">
            {p.fmt(t)}
          </text>
        </g>
      ))}
      <text x={PAD_L} y={7} fontSize={8.5} fill="#e2e8f0">
        {p.title} <tspan fill={INK}>({p.unit})</tspan>
      </text>
      {band ? <path d={band} fill={MODEL} fillOpacity={0.22} stroke="none" /> : null}
      {p.mid ? <path d={line(p.mid)} fill="none" stroke={MODEL} strokeWidth={2} strokeLinejoin="round" /> : null}
      {p.obsBars
        ? p.obs.map((v, h) =>
            v > 0 ? (
              <rect
                key={h}
                x={xOf(h) - bw / 2}
                y={y(v)}
                width={bw}
                height={Math.max(0, base - y(v))}
                rx={1.5}
                fill={OBS}
              />
            ) : null,
          )
        : [
            <path key="l" d={line(p.obs)} fill="none" stroke={OBS} strokeWidth={2} strokeLinejoin="round" />,
            ...p.obs.map((v, h) =>
              hover === h ? <circle key={h} cx={xOf(h)} cy={y(v)} r={4} fill={OBS} stroke="#0b1220" strokeWidth={2} /> : null,
            ),
          ]}
      {hover != null ? (
        <line x1={xOf(hover)} x2={xOf(hover)} y1={8} y2={base} stroke="#cbd5e1" strokeOpacity={0.5} strokeWidth={1} />
      ) : null}
      {[0, 6, 12, 18, 24].map((h) => (
        <text key={h} x={xOf(h)} y={PANEL_H - 3} fontSize={8} fill={INK} textAnchor="middle">
          T+{h}h
        </text>
      ))}
    </svg>
  );
}

export function EnsembleVerification({ sewer }: { sewer: number }) {
  const [data, setData] = useState<EV | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [hover, setHover] = useState<number | null>(null);
  const [showTable, setShowTable] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    setData(null);
    setError(null);
    validationEnsemble(sewer)
      .then((d) => live && setData(d))
      .catch((e) => live && setError(e instanceof Error ? e.message : String(e)));
    return () => {
      live = false;
    };
  }, [sewer, attempt]);

  const panels: Panel[] = useMemo(() => {
    if (!data) return [];
    return [
      {
        key: "rain",
        title: "NYC rain rate",
        unit: "in/hr",
        lo: data.envelope.rain_in_hr.lo,
        hi: data.envelope.rain_in_hr.hi,
        mid: data.envelope.rain_in_hr.p50,
        obs: data.observed.rain_in_hr,
        fmt: (v) => v.toFixed(2),
      },
      {
        key: "depth",
        title: "Peak flood depth at FloodNet sensors",
        unit: "m",
        lo: data.envelope.depth_max_sensor_m.lo,
        hi: data.envelope.depth_max_sensor_m.hi,
        mid: data.envelope.depth_max_sensor_m.p50,
        obs: data.observed.floodnet_max_depth_m,
        fmt: (v) => v.toFixed(1),
      },
      {
        key: "311",
        title: "311 flood reports",
        unit: "per hour",
        obs: data.observed.reports_311_per_hour,
        obsBars: true,
        fmt: (v) => v.toFixed(0),
      },
    ];
  }, [data]);

  if (error)
    return (
      <div className="space-y-1">
        <p className="text-red-400">Ensemble verification failed: {error}</p>
        <button type="button" className="desk-btn !px-2 text-[10px]" onClick={() => setAttempt((a) => a + 1)}>
          Retry
        </button>
      </div>
    );
  if (!data)
    return (
      <p className="flex items-center gap-2 text-slate-400">
        <Loader2 className="h-3.5 w-3.5 animate-spin" /> Loading Ida ensemble verification…
      </p>
    );

  const rows = data.members.filter((m) => m.scenario === "S01" || m.scenario === "S06");
  const h = hover;
  return (
    <section className="space-y-2" data-testid="ensemble-verification">
      <h3 className="text-xs font-semibold text-cyan-100">Ida Hindcast Ensemble Spread &amp; Observation Verification</h3>
      <div className="flex flex-wrap items-center gap-3 font-mono text-[10px] text-slate-300">
        <span className="flex items-center gap-1">
          <span className="inline-block h-2.5 w-4 rounded-sm" style={{ background: MODEL, opacity: 0.35 }} /> P10–P90 ×
          S01–S07
        </span>
        <span className="flex items-center gap-1">
          <span className="inline-block h-0.5 w-4" style={{ background: MODEL }} /> S01 P50 baseline
        </span>
        <span className="flex items-center gap-1">
          <span className="inline-block h-0.5 w-4" style={{ background: OBS }} /> Observed Sept 1–2, 2021
        </span>
      </div>
      <div className="relative space-y-1 rounded border border-desk-border bg-[#0b1220] p-1.5">
        {panels.map((p) => (
          <PanelSvg key={p.key} p={p} hover={hover} onHover={setHover} />
        ))}
        {h != null ? (
          <div className="pointer-events-none absolute right-2 top-2 rounded border border-slate-700 bg-slate-950/95 px-2 py-1 font-mono text-[10px] text-slate-200 shadow-lg">
            <p className="text-slate-400">T+{h}h</p>
            <p>
              Rain obs {data.observed.rain_in_hr[h].toFixed(2)} · P50 {data.envelope.rain_in_hr.p50[h].toFixed(2)} in/hr
            </p>
            <p>
              Depth obs {data.observed.floodnet_max_depth_m[h].toFixed(2)} · P50{" "}
              {data.envelope.depth_max_sensor_m.p50[h].toFixed(2)} m
            </p>
            <p>311 reports {data.observed.reports_311_per_hour[h]}</p>
          </div>
        ) : null}
      </div>
      <table className="w-full font-mono text-[10px]">
        <thead className="text-slate-500">
          <tr>
            <th className="text-left font-normal">Member</th>
            <th className="text-right font-normal">Rain RMSE</th>
            <th className="text-right font-normal">Rain bias</th>
            <th className="text-right font-normal">Peak RMSE</th>
            <th className="text-right font-normal">Peak bias</th>
            <th className="text-right font-normal">CSI≥0.15</th>
          </tr>
        </thead>
        <tbody className="text-slate-200">
          {rows.map((m) => (
            <tr key={`${m.scenario}-${m.quantile}`} className="border-t border-slate-800/80">
              <td>
                {m.scenario} {m.quantile}
              </td>
              <td className="text-right">{m.metrics.rain_rmse_in_hr.toFixed(3)}</td>
              <td className="text-right">{m.metrics.rain_bias_in_hr >= 0 ? "+" : ""}{m.metrics.rain_bias_in_hr.toFixed(3)}</td>
              <td className="text-right">{m.metrics.peak_depth_rmse_m.toFixed(2)}</td>
              <td className="text-right">{m.metrics.peak_depth_bias_m >= 0 ? "+" : ""}{m.metrics.peak_depth_bias_m.toFixed(2)}</td>
              <td className="text-right">{(m.metrics.csi_0_15 ?? 0).toFixed(2)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="font-mono text-[9px] text-slate-500">
        Rain in/hr · depth m (FloodNet peak, {data.observed.floodnet_sensors.length} sensors) · CSI vs{" "}
        {data.observed.reports_311_total} 311 reports on a 0.5 km grid. S02–S05, S07 equal S01. {data.notes[2]}
      </p>
      <button type="button" className="desk-btn !px-1.5 text-[10px]" onClick={() => setShowTable((v) => !v)}>
        {showTable ? "Hide" : "Show"} hourly data table
      </button>
      {showTable ? (
        <div className="max-h-40 overflow-auto">
          <table className="w-full font-mono text-[10px] text-slate-300">
            <thead className="text-slate-500">
              <tr>
                <th className="text-left font-normal">Hour</th>
                <th className="text-right font-normal">Rain obs</th>
                <th className="text-right font-normal">Rain P50</th>
                <th className="text-right font-normal">Depth obs</th>
                <th className="text-right font-normal">Depth P50</th>
                <th className="text-right font-normal">311</th>
              </tr>
            </thead>
            <tbody>
              {data.hours.map((hh) => (
                <tr key={hh}>
                  <td>T+{hh}h</td>
                  <td className="text-right">{data.observed.rain_in_hr[hh].toFixed(2)}</td>
                  <td className="text-right">{data.envelope.rain_in_hr.p50[hh].toFixed(2)}</td>
                  <td className="text-right">{data.observed.floodnet_max_depth_m[hh].toFixed(2)}</td>
                  <td className="text-right">{data.envelope.depth_max_sensor_m.p50[hh].toFixed(2)}</td>
                  <td className="text-right">{data.observed.reports_311_per_hour[hh]}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}
