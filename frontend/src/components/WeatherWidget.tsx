import { useCallback, useEffect, useMemo, useState } from "react";
import { CloudSun, ChevronDown, ChevronUp } from "lucide-react";
import { fetchWeatherLive } from "@/lib/api";
import type { EventMode, SceneData, WeatherLiveResponse } from "@/lib/types";

function windLabel(mps?: number | null, deg?: number | null): string {
  if (mps == null || !Number.isFinite(mps)) return "";
  const mph = mps * 2.23694;
  const dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  const i = deg != null && Number.isFinite(deg) ? Math.round((((deg % 360) + 360) % 360) / 45) % 8 : -1;
  return `${mph.toFixed(0)} mph${i >= 0 ? ` ${dirs[i]}` : ""}`;
}

function fmtTide(ft?: number | null): string {
  if (ft == null || !Number.isFinite(ft)) return "";
  return `${ft >= 0 ? "+" : ""}${ft.toFixed(1)}ft`;
}

function formatLead(leadMinutes: number): string {
  const hh = Math.floor(leadMinutes / 60);
  const mm = leadMinutes % 60;
  if (mm === 0) return `T+${hh}h`;
  return `T+${hh}h${mm.toString().padStart(2, "0")}m`;
}

export interface WeatherWidgetProps {
  mode: EventMode;
  hour: number;
  stepMinutes?: number;
  eventId: string;
  scene?: SceneData | null;
}

export function WeatherWidget({ mode, hour, stepMinutes, eventId, scene }: WeatherWidgetProps) {
  const [open, setOpen] = useState(false);
  const [wx, setWx] = useState<WeatherLiveResponse | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const leadM = stepMinutes ?? (mode === "live" ? hour * 10 : hour * 10);

  const load = useCallback(() => {
    fetchWeatherLive({
      mode,
      event_id: eventId,
      hour: mode === "historical" ? Math.min(144, Math.round(leadM / 10)) : Math.min(12, Math.floor(leadM / 60)),
      step_minutes: mode === "historical" ? leadM : undefined,
    })
      .then((d) => {
        setWx(d);
        setErr(null);
      })
      .catch((e) => setErr(e instanceof Error ? e.message : String(e)));
  }, [mode, eventId, leadM]);

  useEffect(() => {
    load();
    if (mode !== "live") return;
    const id = window.setInterval(load, 120_000);
    return () => window.clearInterval(id);
  }, [load, mode]);

  // Prefer scene hydrograph for historical scrub sync (instant, no round-trip lag)
  const histSeries = useMemo(() => {
    if (mode !== "historical") return null;
    const hg = scene?.hydrograph || scene?.ensemble_hydrograph;
    const rain =
      (hg?.rain_mmhr as number[] | undefined) ||
      (scene?.earth2_forcing?.rain_mm_hr as number[] | undefined) ||
      wx?.qpf_hourly ||
      [];
    const surge =
      (hg?.surge_m as number[] | undefined) ||
      (scene?.earth2_forcing?.surge_m_navd88 as number[] | undefined) ||
      wx?.surge_hourly_m ||
      [];
    return { rain, surge };
  }, [mode, scene, wx]);

  const isLive = mode === "live";
  const stepIdx = Math.max(0, Math.min((histSeries?.rain?.length || 145) - 1, Math.round(leadM / 10)));
  const liveFallback = scene?.live_status;
  // Live: NYC rain = StormScope anchor-tile NYC mean at the scrubbed 10-min lead (mm/hr); NWS now-cast is only the
  // fallback before a snapshot exists. Tide = CO-OPS observed (held over the horizon — no invented surge).
  const liveRainSeries = (liveFallback?.qpf_mmhr_hourly ?? liveFallback?.qpf_hourly) as number[] | undefined;
  const liveStep = Math.max(0, Math.min((liveRainSeries?.length ?? 1) - 1, Math.round(leadM / 10)));
  const rainNowMm = isLive
    ? Number(liveRainSeries?.[liveStep] ?? liveFallback?.qpf_mmhr ?? wx?.qpf_mmhr ?? 0)
    : Number(histSeries?.rain?.[stepIdx] ?? wx?.qpf_mmhr ?? 0);
  const qpfIn = rainNowMm / 25.4;
  const surgeM = isLive
    ? Number(liveFallback?.surge_hourly_m?.[liveStep] ?? wx?.observed_tide_m ?? liveFallback?.observed_tide_m ?? 0)
    : Number(histSeries?.surge?.[stepIdx] ?? wx?.observed_tide_m ?? 0);
  const tideFt = surgeM * 3.28084;
  const live = scene?.live_status;
  const tempF =
    wx?.temp_f ??
    (wx?.temp_c != null ? wx.temp_c * 1.8 + 32 : null) ??
    live?.temp_f ??
    (live?.temp_c != null ? live.temp_c * 1.8 + 32 : null);
  const humidity = wx?.humidity_pct;
  const wind = windLabel(wx?.wind_mps, wx?.wind_dir_deg);

  const stormLabel =
    wx?.storm_date_label ||
    scene?.live_status?.storm_date_label ||
    (eventId === "ida_2021" ? "SEPT 1, 2021" : eventId.toUpperCase().replace(/_/g, " "));

  const tLabel = formatLead(leadM);
  const header = isLive
    ? wx?.header || "LIVE · KNYC / BATTERY PARK"
    : wx?.header || `HIST · ${stormLabel} · ${tLabel}`;

  const hyeto = (isLive ? liveRainSeries ?? wx?.qpf_hourly : histSeries?.rain || wx?.qpf_hourly) || Array.from({ length: 145 }, () => 0);
  // Compact hyetograph: show ~25 hour-bucket maxes for the card bars
  const bars = useMemo(() => {
    if (isLive) {
      // StormScope NYC series is 10-min: show hourly maxima so bars stay readable (≤ 6 bars for the 3–6 h horizon)
      const hb: number[] = [];
      for (let i = 0; i < hyeto.length; i += 6) hb.push(Math.max(...hyeto.slice(i, i + 6).map((v) => Number(v) || 0)));
      return hb.slice(0, 13);
    }
    const out: number[] = [];
    for (let h = 0; h < 25; h++) {
      const i0 = h * 6;
      const slice = hyeto.slice(i0, i0 + 6);
      out.push(slice.length ? Math.max(...slice.map((v) => Number(v) || 0)) : 0);
    }
    return out;
  }, [hyeto, isLive]);
  const maxMm = Math.max(1, ...bars.map((v) => Number(v) || 0));
  const activeHourBar = Math.floor(leadM / 60);

  // Compact pill — no ellipsis truncation; whitespace-nowrap keeps full labels
  const sky = (wx?.short_forecast || live?.short_forecast || live?.nws_headline || "NWS KOKX").slice(0, 22);
  const tideLabel = fmtTide(Number.isFinite(tideFt) ? tideFt : Number(live?.observed_tide_m ?? 0) * 3.28084) || "+0.0ft";
  const pill = isLive
    ? `NYC · ${tempF != null ? `${tempF.toFixed(0)}°F` : "—"} · ${sky} · ${qpfIn.toFixed(2)}in/hr · ${tideLabel}`
    : `NYC · ${stormLabel} · ${tLabel} · ${qpfIn.toFixed(2)}in/hr · ${surgeM.toFixed(2)}m`;

  return (
    <div className="w-full">
      <button
        type="button"
        className="flex w-full max-w-full items-center gap-2 whitespace-nowrap rounded-full border border-slate-700/80 bg-slate-950/95 px-3 py-1.5 text-left font-mono text-[11px] text-slate-100 shadow-2xl backdrop-blur-md"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        data-testid="weather-pill"
        title={err || "NWS KOKX · NOAA Battery Park"}
      >
        <CloudSun className="h-3.5 w-3.5 shrink-0 text-sky-300" />
        <span className="min-w-0 flex-1 whitespace-nowrap">{pill}</span>
        {open ? <ChevronUp className="h-3.5 w-3.5 shrink-0 text-slate-400" /> : <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />}
      </button>
      {open ? (
        <div className="mt-2 rounded-xl border border-slate-700/80 bg-slate-950/95 p-3 text-xs text-slate-200 shadow-2xl backdrop-blur-md">
          <p className="mb-2 whitespace-nowrap font-mono text-[10px] uppercase tracking-wider text-cyan-400/90">{header}</p>
          <div className="grid grid-cols-2 gap-2 font-mono text-[11px]">
            {isLive ? (
              <>
                <div>
                  <div className="text-slate-500">Temp</div>
                  <div>{tempF != null ? `${tempF.toFixed(0)}°F` : "n/a"}</div>
                </div>
                <div>
                  <div className="text-slate-500">Wind</div>
                  <div>{wind || "n/a"}</div>
                </div>
                {humidity != null && Number.isFinite(humidity) ? (
                  <div>
                    <div className="text-slate-500">Humidity</div>
                    <div>{humidity.toFixed(0)}%</div>
                  </div>
                ) : null}
                <div>
                  <div className="text-slate-500">Precip now</div>
                  <div>
                    {qpfIn.toFixed(2)} in/hr · {rainNowMm.toFixed(1)} mm/hr
                  </div>
                </div>
              </>
            ) : (
              <>
                <div>
                  <div className="text-slate-500">Rain @ {tLabel}</div>
                  <div>
                    {rainNowMm.toFixed(1)} mm/hr · {qpfIn.toFixed(2)} in/hr
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Surge @ {tLabel}</div>
                  <div>
                    {surgeM.toFixed(2)} m · {tideFt.toFixed(1)} ft
                  </div>
                </div>
              </>
            )}
            <div className="col-span-2">
              <div className="text-slate-500">{isLive ? "Tide 8518750" : "Storm surge (NAVD88)"}</div>
              <div>
                {Number.isFinite(tideFt) ? `${tideFt >= 0 ? "+" : ""}${tideFt.toFixed(2)} ft` : "n/a"}
                {Number.isFinite(surgeM) ? ` · ${surgeM.toFixed(2)} m` : ""}
              </div>
            </div>
          </div>
          <p className="mb-1 mt-3 font-mono text-[10px] uppercase tracking-wider text-slate-500">
            {isLive ? "Hourly precip T+0h → T+12h" : "24-hour storm hyetograph (10m peak/hr)"}
          </p>
          <div className="flex h-12 items-end gap-px">
            {bars.map((mm, i) => {
              const v = Number(mm) || 0;
              const h = Math.max(2, Math.round((v / maxMm) * 40));
              const active = !isLive && i === activeHourBar;
              return (
                <div key={i} className="flex flex-1 flex-col items-center justify-end">
                  <div
                    className={`w-full rounded-sm ${active ? "bg-amber-400" : "bg-cyan-400/75"}`}
                    style={{ height: h, minHeight: 2 }}
                    title={`T+${i}h · ${v.toFixed(1)} mm/hr`}
                  />
                </div>
              );
            })}
          </div>
          <div className="mt-1 flex justify-between font-mono text-[8px] text-slate-500">
            {(isLive ? [0, 3, 6, 9, 12] : [0, 6, 12, 18, 24]).map((t) => (
              <span key={t}>T+{t}</span>
            ))}
          </div>
          {wx?.nws_headline ? <p className="mt-2 text-[10px] leading-snug text-slate-400">{wx.nws_headline}</p> : null}
        </div>
      ) : null}
    </div>
  );
}
