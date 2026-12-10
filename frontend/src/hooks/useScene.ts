import { useCallback, useEffect, useRef, useState } from "react";
import { fetchScene } from "@/lib/api";
import type { SceneData, SceneQuery } from "@/lib/types";

export interface UseSceneResult {
  scene: SceneData | null;
  loading: boolean;
  error: string | null;
  refresh: () => void;
}

type SceneConfigQuery = Omit<SceneQuery, "hour"> & { hour?: number };

/** Scene requests are pinned to hour 14 (the hourly series is animated client-side). */
function normalize(query: SceneConfigQuery): SceneQuery {
  return {
    event_id: query.event_id,
    scenario: query.scenario,
    quantile: query.quantile,
    sewer_clogging: query.sewer_clogging,
    assimilate_live: query.assimilate_live,
    hour: 14,
    mode: query.mode || (query.event_id === "live" ? "live" : "historical"),
    snapshot: query.snapshot ?? null,
  };
}

function keyOf(q: SceneQuery): string {
  return JSON.stringify([q.event_id, q.scenario, q.quantile, q.sewer_clogging, q.assimilate_live, q.mode, q.snapshot ?? null]);
}

/** In-memory scene cache shared by every mode: a mode switch to a warmed scene renders immediately. */
const SCENES = new Map<string, { promise: Promise<SceneData>; data: SceneData | null }>();

function loadScene(q: SceneQuery, force = false): Promise<SceneData> {
  const k = keyOf(q);
  const hit = SCENES.get(k);
  if (hit && !force) return hit.promise;
  const entry: { promise: Promise<SceneData>; data: SceneData | null } = { promise: fetchScene(q), data: null };
  entry.promise = entry.promise.then(
    (d) => {
      entry.data = d;
      return d;
    },
    (err) => {
      if (SCENES.get(k) === entry) SCENES.delete(k); // never cache a failure
      throw err;
    },
  );
  SCENES.set(k, entry);
  return entry.promise;
}

/** Warm a scene in the background (e.g. the inactive mode at boot). Errors are left for the real load to surface. */
export function prefetchScene(query: SceneConfigQuery): void {
  void loadScene(normalize(query)).catch(() => undefined);
}

/** Debug / verification hook: which scenes are resident. */
export function sceneCacheKeys(): string[] {
  return [...SCENES.entries()].filter(([, e]) => e.data).map(([k]) => k);
}
(window as unknown as { __sceneCache?: () => string[] }).__sceneCache = sceneCacheKeys;

/** Fetch cockpit scene once per config — hour is animated client-side (do not refetch). */
export function useScene(query: SceneConfigQuery, enabled = true): UseSceneResult {
  const [scene, setScene] = useState<SceneData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  const refresh = useCallback(() => setTick((t) => t + 1), []);
  const servedTick = useRef(0);

  useEffect(() => {
    if (!enabled) return; // stays in its loading state until the query is complete
    let cancelled = false;
    const q = normalize(query);
    const force = tick !== servedTick.current; // Retry → bypass the cache once
    servedTick.current = tick;
    const cached = force ? null : SCENES.get(keyOf(q))?.data;
    if (cached) {
      // Warmed scene: swap synchronously, no loading state, no network.
      setScene(cached);
      setError(null);
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    loadScene(q, force)
      .then((data) => {
        if (!cancelled) {
          setScene(data);
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
          // Keep prior scene if any so the map does not go blank on transient errors
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    query.event_id,
    query.scenario,
    query.quantile,
    query.sewer_clogging,
    query.assimilate_live,
    query.mode,
    query.snapshot,
    tick,
    enabled,
  ]);

  return { scene, loading, error, refresh };
}
