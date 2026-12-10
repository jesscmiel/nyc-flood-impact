import type {
  ZeroShotAudit,
  AgentQueryBody,
  AgentResponse,
  AppConfig,
  ArchiveSnapshotBody,
  ArchiveSnapshotResult,
  BlockScene,
  CosmosAnalyzeBody,
  CosmosAnalyzeResult,
  HealthResponse,
  InterventionSimulateBody,
  InterventionSimulateResult,
  SceneData,
  SceneQuery,
  RoutingOptimizeBody,
  RoutingOptimizeResult,
  StreetDepthFloodBody,
  StreetDepthFloodResult,
  StreetPhotorealBody,
  StreetPhotorealResult,
  WeatherLiveResponse,
  Reports311Collection,
  EnsembleVerification,
} from "./types";

/** Content-Type-safe fetch: never opaque-crash on HTML / Streamlit responses. */
/** Network-level failure ("Failed to fetch": server restarting / connection dropped) — not an HTTP error. */
function isNetworkError(e: unknown): boolean {
  return e instanceof TypeError || (e instanceof Error && /failed to fetch|networkerror|load failed/i.test(e.message));
}

/** Idempotent requests retry twice (0.8 s, 2 s backoff) on network errors; POSTs never auto-retry. */
async function fetchWithRetry(input: string, init?: RequestInit): Promise<Response> {
  const method = (init?.method || "GET").toUpperCase();
  const attempts = method === "GET" || method === "HEAD" ? 3 : 1;
  let last: unknown;
  for (let i = 0; i < attempts; i++) {
    try {
      return await fetch(input, init);
    } catch (e) {
      last = e;
      if (!isNetworkError(e) || init?.signal?.aborted || i === attempts - 1) break;
      await new Promise((r) => window.setTimeout(r, i === 0 ? 800 : 2000));
    }
  }
  if (isNetworkError(last)) {
    throw new Error(
      `Flood desk server unreachable (${input.split("?")[0]}) after ${attempts} attempt${attempts > 1 ? "s" : ""} — ` +
        "the backend may be restarting; retry in a few seconds.",
    );
  }
  throw last;
}

export async function apiFetch<T>(input: string, init?: RequestInit): Promise<T> {
  const res = await fetchWithRetry(input, init);
  const contentType = res.headers.get("content-type") || "";
  const text = await res.text();
  const preview = text.slice(0, 240).replace(/\s+/g, " ").trim();

  if (!contentType.includes("application/json")) {
    throw new Error(
      `Expected JSON from ${input} but got Content-Type="${contentType || "unknown"}" ` +
        `HTTP ${res.status}. Preview: ${preview}`,
    );
  }

  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch (e) {
    throw new Error(
      `Failed to parse JSON from ${input} (HTTP ${res.status}): ${
        e instanceof Error ? e.message : String(e)
      }. Preview: ${preview}`,
    );
  }

  if (!res.ok) {
    const errObj = body as { error?: string; detail?: string };
    const msg = errObj?.error || errObj?.detail || preview;
    throw new Error(
      `HTTP ${res.status} from ${input}: ${typeof msg === "string" ? msg : JSON.stringify(msg)}`,
    );
  }

  return body as T;
}

function sceneParams(q: SceneQuery): string {
  const p = new URLSearchParams({
    event_id: q.event_id,
    scenario: q.scenario,
    quantile: q.quantile,
    sewer_clogging: String(q.sewer_clogging),
    assimilate_live: String(q.assimilate_live),
    hour: String(q.hour),
    mode: q.mode || (q.event_id === "live" ? "live" : "historical"),
  });
  if (q.snapshot) p.set("snapshot", q.snapshot);
  return p.toString();
}

export async function fetchHealth(): Promise<HealthResponse> {
  return apiFetch("/api/health");
}

export interface NowcastStatus {
  ok?: boolean;
  state?: "idle" | "fetching_obs" | "running_dit" | "committing_icechunk" | "rendering_frames" | "ready" | string;
  progress_pct?: number;
  snapshot_id?: string | null;
  observation_window?: {
    t_minus_10m_utc?: string | null;
    t0_utc?: string | null;
    requested_at_utc?: string | null;
    fetched_at_utc?: string | null;
    /** Age of the newest complete GOES-19/MRMS scan when it was fetched (NOAA upstream latency). */
    upstream_latency_min?: number | null;
    fetch_s?: number | null;
    probes?: { t0_utc: string; ok: boolean; reason?: string }[];
  };
  t_minus_10m_utc?: string | null;
  t0_utc?: string | null;
  steps_ready?: number;
  n_steps?: number;
  running?: boolean;
  tiles_done?: number;
  tiles_total?: number;
  engine?: string;
  error?: string | null;
  /** Provenance of the model run that produced the serving snapshot. */
  inference?: NowcastInference | null;
}

export interface NowcastInference {
  real_model: boolean;
  synthetic_fallback: boolean;
  goes_model_class?: string;
  mrms_model_class?: string;
  model_name?: string;
  checkpoint?: string;
  device?: string;
  device_name?: string;
  precision?: string;
  n_steps?: number;
  load_s?: number;
  fetch_s?: number;
  rollout_s?: number;
  per_step_s?: number | null;
  total_s?: number;
  coverage?: string;
  tile_count?: number;
  tiles_planned?: number;
  tiles_failed?: { name: string; error: string }[];
  tiles?: { name: string; anchor: boolean; rollout_s: number; per_step_s: number | null; first_step_s: number | null }[];
  vram_peak_gb?: number;
  vram_after_release_gb?: number;
  t0_utc?: string | null;
}

export async function fetchNowcastStatus(): Promise<NowcastStatus> {
  return apiFetch("/api/nowcast/status");
}

export async function reloadNowcast(): Promise<NowcastStatus> {
  return apiFetch("/api/nowcast/reload", { method: "POST" });
}

export async function warmTiles(opts?: {
  mode?: "live" | "historical";
  run_or_scenario?: string;
  snapshot_id?: string;
  layers?: string[];
}): Promise<{ ok?: boolean; n_tiles?: number; ms?: number }> {
  return apiFetch("/api/tiles/warm", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mode: opts?.mode || "live",
      run_or_scenario: opts?.run_or_scenario || opts?.snapshot_id || "latest",
      snapshot_id: opts?.snapshot_id,
      layers: opts?.layers || ["cloud", "radar"],
    }),
  });
}

export async function fetchWeatherLive(opts?: {
  mode?: "live" | "historical";
  event_id?: string;
  hour?: number;
  step_minutes?: number;
}): Promise<WeatherLiveResponse> {
  const p = new URLSearchParams({
    mode: opts?.mode || "live",
    event_id: opts?.event_id || "ida_2021",
    hour: String(opts?.hour ?? 0),
  });
  if (opts?.step_minutes != null) p.set("step_minutes", String(opts.step_minutes));
  return apiFetch(`/api/weather/live?${p}`);
}

export async function fetchFlood311(): Promise<Reports311Collection> {
  return apiFetch("/api/311/flood");
}

export async function fetchScene(query: SceneQuery): Promise<SceneData> {
  return apiFetch(`/api/scene?${sceneParams(query)}`);
}

export async function fetchBlock(
  lon: number,
  lat: number,
  event_id: string,
  hour: number,
): Promise<BlockScene> {
  const p = new URLSearchParams({
    lon: String(lon),
    lat: String(lat),
    event_id,
    hour: String(hour),
  });
  return apiFetch(`/api/block?${p}`);
}

export async function simulateInterventions(
  body: InterventionSimulateBody,
): Promise<InterventionSimulateResult> {
  return apiFetch("/api/interventions/simulate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function cosmosAnalyze(body: CosmosAnalyzeBody): Promise<CosmosAnalyzeResult> {
  return apiFetch("/api/cosmos/analyze", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function agentQuery(body: AgentQueryBody): Promise<AgentResponse> {
  return apiFetch("/api/agent/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function zeroShotAudit(): Promise<ZeroShotAudit> {
  return apiFetch("/api/validation/zero-shot");
}

export async function validationEnsemble(sewer: number): Promise<EnsembleVerification> {
  return apiFetch(`/api/validation/ensemble?sewer_clogging=${encodeURIComponent(String(sewer))}`);
}

export async function cosmosAssimilate(eventId: string): Promise<{
  assimilated?: boolean;
  rmse_badge?: string;
  reason?: string;
  error?: string;
  sources?: Record<string, number>;
}> {
  return apiFetch("/api/cosmos/assimilate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ event_id: eventId }),
  });
}

export async function archiveSnapshot(
  body: ArchiveSnapshotBody,
): Promise<ArchiveSnapshotResult> {
  return apiFetch("/api/archive/snapshot", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function optimizeRouting(body: RoutingOptimizeBody): Promise<RoutingOptimizeResult> {
  return apiFetch("/api/routing/optimize", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function fetchAppConfig(): Promise<AppConfig> {
  return apiFetch("/api/config");
}

export async function streetPhotoreal(body: StreetPhotorealBody): Promise<StreetPhotorealResult> {
  return apiFetch("/api/street/photoreal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function streetDepthFlood(body: StreetDepthFloodBody): Promise<StreetDepthFloodResult> {
  return apiFetch("/api/street/depth-flood", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}
