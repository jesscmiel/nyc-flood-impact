import { useCallback, useEffect, useState } from "react";
import { fetchScene } from "@/lib/api";
import type { SceneData, SceneQuery } from "@/lib/types";

export interface UseSceneResult {
  scene: SceneData | null;
  loading: boolean;
  error: string | null;
  refresh: () => void;
}

/** Fetch cockpit scene once per config — hour is animated client-side (do not refetch). */
export function useScene(query: Omit<SceneQuery, "hour"> & { hour?: number }): UseSceneResult {
  const [scene, setScene] = useState<SceneData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  const refresh = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    // Peak hour snapshot for any server-side peak fields; hourly series is in flood_cells/assets
    const q: SceneQuery = {
      event_id: query.event_id,
      scenario: query.scenario,
      quantile: query.quantile,
      sewer_clogging: query.sewer_clogging,
      assimilate_live: query.assimilate_live,
      hour: 14,
      mode: query.mode || (query.event_id === "live" ? "live" : "historical"),
      snapshot: query.snapshot,
    };
    fetchScene(q)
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
  }, [
    query.event_id,
    query.scenario,
    query.quantile,
    query.sewer_clogging,
    query.assimilate_live,
    query.mode,
    query.snapshot,
    tick,
  ]);

  return { scene, loading, error, refresh };
}
