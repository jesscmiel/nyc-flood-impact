import { useEffect, useMemo, useRef, useState } from "react";
import { Loader2, X } from "lucide-react";
import { cosmosAnalyze, cosmosAssimilate } from "@/lib/api";
import type { CosmosAnalyzeResult, CosmosDetection, CosmosModelId } from "@/lib/types";

export interface CosmosDrawerProps {
  hour: number;
  onClose: () => void;
  eventId: string;
  /** Analyse the default route on open, reusing a pre-started run (Demo tour). */
  autoRun?: boolean;
}

const DEFAULT_ROUTE = "B61";
const DEFAULT_MODEL: CosmosModelId = "nvidia/Cosmos-Reason2-2B";
const SHARED = new Map<string, Promise<CosmosAnalyzeResult>>();

function defaultBody(hour: number, eventId: string) {
  return {
    route_id: DEFAULT_ROUTE,
    hour: Math.min(24, Math.floor(hour / 6)),
    step: hour,
    max_frames: 10,
    event_id: eventId,
    model_id: DEFAULT_MODEL,
  };
}

/** Start (or join) the default-route Cosmos analysis — the tour kicks this off one step early. */
export function prefetchCosmos(hour: number, eventId: string): Promise<CosmosAnalyzeResult> {
  const body = defaultBody(hour, eventId);
  const key = JSON.stringify(body);
  let p = SHARED.get(key);
  if (!p) {
    p = cosmosAnalyze(body).catch((err) => {
      SHARED.delete(key);
      throw err;
    });
    SHARED.set(key, p);
    window.setTimeout(() => SHARED.delete(key), 10 * 60_000); // a fresh run after 10 min
  }
  return p;
}

const DEMO_YT = "https://www.youtube.com/watch?v=P6Sqi2XoPJY";

const MODEL_PILLS: { id: CosmosModelId; label: string }[] = [
  { id: "nvidia/Cosmos-Reason2-2B", label: "Cosmos-Reason2-2B (RTX 4090)" },
];

export function CosmosDrawer({ hour, onClose, eventId, autoRun = false }: CosmosDrawerProps) {
  const [routeId, setRouteId] = useState(DEFAULT_ROUTE);
  const [sourceUrl, setSourceUrl] = useState("");
  const autoRan = useRef(false);
  const resultsRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!autoRun || autoRan.current) return;
    autoRan.current = true;
    void runAnalyze(undefined, true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun]);
  const [modelId, setModelId] = useState<CosmosModelId>(DEFAULT_MODEL);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<CosmosAnalyzeResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [frameIdx, setFrameIdx] = useState(0);
  const [cotOpen, setCotOpen] = useState(false);
  const [assim, setAssim] = useState<string | null>(null);
  const [assimBusy, setAssimBusy] = useState(false);

  async function runAssimilate() {
    setAssimBusy(true);
    setAssim(null);
    try {
      const r = await cosmosAssimilate(eventId);
      const src = r.sources ? JSON.stringify(r.sources) : "";
      setAssim(r.assimilated ? `${r.rmse_badge} · ${src} · diagnostic (not applied to cells)` : r.reason || r.error || "no observations");
    } catch (e) {
      setAssim(e instanceof Error ? e.message : String(e));
    } finally {
      setAssimBusy(false);
    }
  }

  const detections = result?.detections ?? [];
  const active: CosmosDetection | undefined = detections[frameIdx] ?? detections[0];
  const activeBadge =
    result?.model_badge ||
    result?.model_label ||
    MODEL_PILLS.find((m) => m.id === (result?.model_id || modelId))?.label ||
    modelId;

  const banner = useMemo(() => {
    const status = result?.ingestion_status as Record<string, unknown> | undefined;
    if (result?.ingestion_banner) return String(result.ingestion_banner);
    if (!status) return null;
    const st = String(status.source_type || "");
    const title = String(status.video_title || "clip");
    const res = String(status.resolution || "");
    const n = Number(status.total_frames_extracted || detections.length || 0);
    if (st === "fallback_synthetic" && status.error_reason) {
      return `FALLBACK SYNTHETIC · ${status.error_reason}`;
    }
    if (st.startsWith("youtube")) {
      return `LIVE YOUTUBE INGESTED · ${title} · ${res} · ${n} Frames Extracted`;
    }
    return `${st.toUpperCase()} · ${title} · ${res} · ${n} Frames`;
  }, [result, detections.length]);

  const bannerTone =
    String((result?.ingestion_status as Record<string, unknown> | undefined)?.source_type || "").includes(
      "fallback",
    )
      ? "border-amber-500/40 bg-amber-950/50 text-amber-100"
      : "border-emerald-500/40 bg-emerald-950/40 text-emerald-100";

  async function runAnalyze(url?: string, shared = false) {
    setLoading(true);
    setError(null);
    try {
      const res = shared
        ? await prefetchCosmos(hour, eventId)
        : await cosmosAnalyze({
            source_url: url ?? (sourceUrl.trim() || undefined),
            route_id: routeId,
            hour: Math.min(24, Math.floor(hour / 6)),
            step: hour,
            max_frames: 10,
            event_id: eventId,
            model_id: modelId,
          });
      setResult(res);
      const best =
        typeof res.best_flood_frame_index === "number"
          ? res.best_flood_frame_index
          : typeof res.worst_frame_index === "number"
            ? res.worst_frame_index
            : 0;
      setFrameIdx(Math.max(0, best));
      // Demo tour: bring the annotated frame (not the input form) into view once results land.
      if (shared) window.setTimeout(() => resultsRef.current?.scrollIntoView({ block: "start" }), 60);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setResult(null);
    } finally {
      setLoading(false);
    }
  }

  return (
    <aside className="desk-drawer right-3 top-24 w-[min(460px,92vw)]">
      <div className="flex items-center justify-between border-b border-desk-border px-3 py-2">
        <h2 className="text-sm font-semibold text-cyan-100">Cosmos Live Cams</h2>
        <button type="button" className="desk-btn !px-1.5" onClick={onClose} aria-label="Close">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="space-y-3 overflow-y-auto p-3 text-xs">
        <div>
          <p className="mb-1 text-slate-500">Cosmos model</p>
          <div className="flex flex-wrap gap-1">
            {MODEL_PILLS.map((m) => (
              <button
                key={m.id}
                type="button"
                className={`rounded border px-2 py-1 font-mono text-[10px] ${
                  modelId === m.id
                    ? "border-cyan-400/60 bg-cyan-500/15 text-cyan-100"
                    : "border-desk-border bg-slate-900 text-slate-400"
                }`}
                onClick={() => setModelId(m.id)}
              >
                {m.label}
              </button>
            ))}
          </div>
        </div>

        <label className="block">
          <span className="text-slate-500">Route / corridor</span>
          <input
            className="mt-1 w-full rounded border border-desk-border bg-slate-900 px-2 py-1.5 font-mono text-slate-200"
            value={routeId}
            onChange={(e) => setRouteId(e.target.value)}
          />
        </label>

        <label className="block">
          <span className="text-slate-500">YouTube URL</span>
          <input
            className="mt-1 w-full rounded border border-desk-border bg-slate-900 px-2 py-1.5 font-mono text-slate-200"
            placeholder="https://www.youtube.com/watch?v=…"
            value={sourceUrl}
            onChange={(e) => setSourceUrl(e.target.value)}
          />
        </label>

        <button
          type="button"
          className="desk-btn w-full justify-center text-left"
          onClick={() => {
            setSourceUrl(DEMO_YT);
            void runAnalyze(DEMO_YT);
          }}
        >
          NYC Street Flooding Demo Clip (P6Sqi2XoPJY)
        </button>

        <button
          type="button"
          className="desk-btn desk-btn-primary w-full justify-center"
          onClick={() => void runAnalyze()}
          disabled={loading}
        >
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
          Analyze with Cosmos-Reason2-2B
        </button>

        {banner ? <p className={`rounded border p-2 font-mono text-[11px] ${bannerTone}`}>{banner}</p> : null}
        {result?.inference ? (
          <p className="rounded border border-emerald-500/30 bg-slate-900/70 p-2 font-mono text-[10px] text-emerald-200">
            REAL {result.inference.model_id} · {result.inference.device} {result.inference.dtype} · load{" "}
            {result.inference.load_ms?.toFixed(0)} ms · inference {result.inference.infer_ms?.toFixed(0)} ms (
            {result.inference.ms_per_frame?.toFixed(0)} ms/frame × {result.inference.n_frames}) · peak{" "}
            {result.inference.vram_peak_mib?.toFixed(0)} MiB · VRAM released{" "}
            {result.inference.vram_release?.freed_mib?.toFixed(0) ?? 0} MiB
          </p>
        ) : null}
        {error ? (
          <p className="rounded border border-red-500/40 bg-red-950/40 p-2 text-red-200">{error}</p>
        ) : null}

        {detections.length > 0 ? (
          <>
            <div ref={resultsRef}>
              <p className="mb-1 text-slate-500">Frame filmstrip</p>
              <div className="flex gap-1.5 overflow-x-auto pb-1">
                {detections.map((d, i) => {
                  const thumb = d.annotated_frame_b64 || d.raw_frame_b64;
                  return (
                    <button
                      key={`f-${i}`}
                      type="button"
                      className={`shrink-0 rounded border p-0.5 ${
                        i === frameIdx ? "border-cyan-400" : "border-desk-border"
                      }`}
                      onClick={() => setFrameIdx(i)}
                    >
                      {thumb ? (
                        <img
                          alt={`Frame ${i + 1}`}
                          className="h-14 w-20 object-cover"
                          src={`data:image/png;base64,${thumb}`}
                        />
                      ) : (
                        <div className="flex h-14 w-20 items-center justify-center bg-slate-900 text-[10px] text-slate-500">
                          F{i + 1}
                        </div>
                      )}
                      <div className="truncate px-0.5 text-[9px] text-slate-400">
                        {d.timestamp_label || `F${i + 1}`}
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>

            {active ? (
              <>
                <div className="grid grid-cols-2 gap-2">
                  <div>
                    <p className="mb-1 text-slate-500">Raw ingested frame</p>
                    {active.raw_frame_b64 ? (
                      <img
                        alt="Raw frame"
                        className="w-full rounded border border-desk-border"
                        src={`data:image/png;base64,${active.raw_frame_b64}`}
                      />
                    ) : (
                      <p className="text-slate-500">No raw frame</p>
                    )}
                  </div>
                  <div>
                    <div className="mb-1 flex items-center justify-between gap-2">
                      <p className="text-slate-500">Annotated detection</p>
                      <span className="rounded border border-cyan-500/40 bg-cyan-950/50 px-1.5 py-0.5 font-mono text-[9px] text-cyan-200">
                        {activeBadge}
                      </span>
                    </div>
                    {active.annotated_frame_b64 ? (
                      <img
                        alt="Annotated frame"
                        className="w-full rounded border border-desk-border"
                        src={`data:image/png;base64,${active.annotated_frame_b64}`}
                      />
                    ) : (
                      <p className="text-slate-500">No annotated frame</p>
                    )}
                  </div>
                </div>

                {String(active.hazard_class || "").includes("REJECTED") ||
                String((active.scene as Record<string, unknown> | undefined)?.status || "") ===
                  "REJECTED_NON_STREET" ? (
                  <p
                    className="rounded border border-amber-500/40 bg-amber-950/40 p-2 font-mono text-[11px] text-amber-100"
                    data-testid="cosmos-rejected"
                  >
                    REJECTED_NON_STREET ·{" "}
                    {String(
                      (active.scene as Record<string, unknown> | undefined)?.summary ||
                        "Non-street / studio / cabin frame rejected by Cosmos-Reason2-2B",
                    )}
                  </p>
                ) : null}

                <div className="grid grid-cols-2 gap-2">
                  <Card title="Scene" data={active.scene} />
                  <Card title="Water" data={active.water} />
                  <Card title="Safety Hazard" data={active.safety_hazard} />
                  <Card title="Physical Mechanism" data={active.mechanism} />
                </div>

                <button
                  type="button"
                  className="desk-btn w-full justify-between"
                  onClick={() => setCotOpen((v) => !v)}
                >
                  Chain-of-Thought Reasoning
                  <span className="text-slate-500">{cotOpen ? "▾" : "▸"}</span>
                </button>
                {cotOpen ? (
                  <pre className="max-h-40 overflow-auto rounded border border-desk-border bg-slate-950/80 p-2 font-mono text-[10px] text-slate-300 whitespace-pre-wrap">
                    {active.reasoning_trace || "—"}
                  </pre>
                ) : null}

                <p className="font-mono text-cyan-300" data-testid="cosmos-depth">
                  Detected depth {Number(active.estimated_depth_m ?? 0).toFixed(2)} m · confidence{" "}
                  {Number(active.confidence ?? 0).toFixed(2)} · {active.passability || active.hazard_class || "—"}
                  {result?.inference ? ` · ${result.inference.model_id} ${result.inference.ms_per_frame?.toFixed(0)} ms/frame` : ""}
                </p>

                <button
                  type="button"
                  className="desk-btn desk-btn-primary w-full justify-center disabled:cursor-not-allowed disabled:opacity-50"
                  disabled={assimBusy || !result?.inference?.geotagged}
                  title={
                    result?.inference?.geotagged
                      ? "Nudge the live flood field with this camera's Cosmos-Reason2-2B depth (plus NOAA tide + FloodNet)"
                      : "Archived Ida footage is not geotagged — only live NYC DOT camera results can be assimilated"
                  }
                  onClick={() => void runAssimilate()}
                >
                  {assimBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
                  Assimilate Video Depth into Live Nowcast
                </button>
                {assim ? (
                  <p className="font-mono text-[10px] text-slate-300" data-testid="cosmos-assimilate-result">
                    {assim}
                  </p>
                ) : null}
              </>
            ) : null}
          </>
        ) : null}
      </div>
    </aside>
  );
}

function Card({ title, data }: { title: string; data?: Record<string, unknown> }) {
  return (
    <div className="rounded border border-desk-border bg-slate-950/60 p-2">
      <p className="mb-1 font-semibold text-cyan-100/90">{title}</p>
      {data && Object.keys(data).length ? (
        <ul className="space-y-0.5 text-[10px] text-slate-300">
          {Object.entries(data)
            .slice(0, 6)
            .map(([k, v]) => (
              <li key={k}>
                <span className="text-slate-500">{k}: </span>
                {typeof v === "object" ? JSON.stringify(v) : String(v)}
              </li>
            ))}
        </ul>
      ) : (
        <p className="text-[10px] text-slate-500">—</p>
      )}
    </div>
  );
}
