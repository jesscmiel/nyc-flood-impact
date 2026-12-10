import { useEffect, useRef, useState } from "react";
import { Loader2, X } from "lucide-react";
import { optimizeRouting } from "@/lib/api";
import type {
  DispatchRouteOverlay,
  EventMode,
  Quantile,
  RoutingOptimizeResult,
  ScenarioId,
  SewerClog,
  VehicleType,
} from "@/lib/types";

const VEHICLES: { id: VehicleType; label: string; limit: string }[] = [
  { id: "ambulance", label: "Ambulance", limit: "0.25 m" },
  { id: "swift_water_truck", label: "Swift-water truck", limit: "0.65 m" },
  { id: "dep_pump_truck", label: "DEP pump truck", limit: "0.45 m" },
];

const ROUTE_COLORS: [number, number, number, number][] = [
  [34, 211, 238, 230],
  [251, 191, 36, 230],
  [52, 211, 153, 230],
  [167, 139, 250, 230],
];

export function routesToOverlays(result: RoutingOptimizeResult): DispatchRouteOverlay[] {
  return (result.routes || [])
    .filter((r) => (r.coordinates || []).length >= 2)
    .map((r, i) => ({
      vehicle_id: r.vehicle_id,
      depot_name: r.depot_name,
      eta_min: r.eta_min,
      coordinates: r.coordinates,
      color: ROUTE_COLORS[i % ROUTE_COLORS.length],
    }));
}

export interface DispatchDrawerProps {
  onClose: () => void;
  eventId: string;
  mode: EventMode;
  scenario: ScenarioId;
  quantile: Quantile;
  sewer: SewerClog;
  hour: number;
  onRoutes?: (routes: DispatchRouteOverlay[]) => void;
  /** Run the optimisation once on open (Demo tour). */
  autoRun?: boolean;
  /** Vehicle profile to start with (Ops Copilot recommendation). */
  initialVehicle?: VehicleType;
  /** Start with "Apply active intervention" off, so the drawer shows the baseline the Copilot quoted. */
  initialIntervention?: boolean;
}

export function DispatchDrawer({
  onClose,
  eventId,
  mode,
  scenario,
  quantile,
  sewer,
  hour,
  onRoutes,
  autoRun = false,
  initialVehicle = "ambulance",
  initialIntervention = true,
}: DispatchDrawerProps) {
  const [vehicle, setVehicle] = useState<VehicleType>(initialVehicle);
  const [useIntervention, setUseIntervention] = useState(initialIntervention);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<RoutingOptimizeResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function runDispatch() {
    setLoading(true);
    setError(null);
    try {
      const res = await optimizeRouting({
        event_id: eventId,
        mode,
        scenario,
        quantile,
        sewer_clogging: sewer,
        hour: Math.min(24, Math.floor(hour / 6)),
        step: hour, // timeline.hour is a 10-minute frame index, not an hour
        vehicle_type: vehicle,
        apply_active_intervention: useIntervention,
      });
      setResult(res);
      onRoutes?.(routesToOverlays(res));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setResult(null);
    } finally {
      setLoading(false);
    }
  }

  const autoRan = useRef(false);
  useEffect(() => {
    if (!autoRun || autoRan.current) return;
    autoRan.current = true;
    void runDispatch();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun]);

  const limit = VEHICLES.find((v) => v.id === vehicle)?.limit;

  return (
    <aside className="desk-drawer right-3 top-24">
      <div className="flex items-center justify-between border-b border-desk-border px-3 py-2">
        <h2 className="text-sm font-semibold text-cyan-100">Flood-Aware Dispatch</h2>
        <button type="button" className="desk-btn !px-1.5" onClick={onClose} aria-label="Close">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      <div className="space-y-3 overflow-y-auto p-3 text-xs">
        <p className="text-slate-400">
          T+{Math.floor(hour / 6)}h{hour % 6 ? ` ${(hour % 6) * 10}m` : ""} · cuOpt routes on the SFINCS depth field. Safe depth {limit}.
        </p>
        <div className="desk-seg w-full flex-col">
          {VEHICLES.map((v) => (
            <button
              key={v.id}
              type="button"
              className="desk-seg-btn w-full justify-between"
              data-active={vehicle === v.id}
              onClick={() => setVehicle(v.id)}
            >
              <span>{v.label}</span>
              <span className="font-mono text-[10px] text-slate-400">{v.limit}</span>
            </button>
          ))}
        </div>
        <label className="flex cursor-pointer items-center gap-2 text-slate-300">
          <input
            type="checkbox"
            className="accent-cyan-500"
            checked={useIntervention}
            onChange={(e) => setUseIntervention(e.target.checked)}
          />
          Apply active intervention
        </label>
        <button type="button" className="desk-btn desk-btn-primary w-full justify-center" onClick={runDispatch}>
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
          Optimize routes
        </button>
        {error ? <p className="text-red-400">{error}</p> : null}
        {result ? (
          <div className="space-y-2 rounded border border-desk-border bg-slate-900/70 p-2 font-mono text-[11px]">
            <p className="text-cyan-200">{result.impact_summary}</p>
            <p className="text-slate-400">
              {result.solver_backend} · ETA {result.total_eta_min.toFixed(1)} min · dry{" "}
              {result.dry_baseline_eta_min.toFixed(1)} min
            </p>
            {result.solver_telemetry ? (
              <p className="text-emerald-300">
                cuOpt {result.solver_telemetry.cuopt_version} · {result.solver_telemetry.solver_status} ·{" "}
                {result.solver_telemetry.gpu_total_ms?.toFixed(0)} ms (matrix{" "}
                {result.solver_telemetry.cost_matrix_ms?.toFixed(0)} + VRP {result.solver_telemetry.vrp_solve_ms?.toFixed(0)}) ·{" "}
                {result.solver_telemetry.gpu_after?.name} {result.solver_telemetry.gpu_after?.vram_used_mib} MiB
              </p>
            ) : (
              <p className="text-amber-300">CPU solver (cuOpt not used){result.gpu_error ? ` · ${result.gpu_error}` : ""}</p>
            )}
            <p>
              Detour {result.detour_delay_min >= 0 ? "+" : ""}
              {result.detour_delay_min.toFixed(1)} min · {result.blocked_segments_count} blocked segments
            </p>
            {result.infeasible_orders?.length ? (
              <div className="space-y-1" data-testid="unreachable-list">
                <p className="text-amber-300">Unreachable ({result.infeasible_orders.length})</p>
                {result.infeasible_orders.map((o) => {
                  const access = (o.access_edges || []).filter((e) => e.blocked);
                  const corridor = (o.blocking_segments || []).slice(0, 2);
                  return (
                    <div key={o.id} className="rounded border border-amber-500/30 bg-amber-500/5 px-2 py-1">
                      <p className="text-slate-100">{o.name}</p>
                      {access.length ? (
                        <p className="text-amber-200">
                          {o.single_access ? "Only access" : "Access"} cut:{" "}
                          {access.map((e) => `${e.name} ${e.depth_m.toFixed(2)} m`).join(", ")}
                        </p>
                      ) : null}
                      {corridor.length ? (
                        <p className="text-slate-400">
                          Deepest on usual route: {corridor.map((e) => `${e.name} ${e.depth_m.toFixed(2)} m`).join(", ")}
                        </p>
                      ) : null}
                      {o.single_access ? (
                        <p className="text-slate-500">
                          Single-access node in the {result.n_nodes ?? ""}-node arterial graph (side streets not modelled)
                        </p>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            ) : null}
            <ul className="space-y-1 text-slate-300">
              {result.routes.map((route) => (
                <li key={route.vehicle_id}>
                  <span className="text-slate-100">{route.depot_name}</span>
                  <span className="text-slate-500"> · {route.eta_min.toFixed(1)} min · </span>
                  {route.stops
                    .filter((s) => s.kind !== "depot")
                    .map((s) => s.name)
                    .filter((name, i, arr) => arr.indexOf(name) === i)
                    .join(" → ") || "standby"}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>
    </aside>
  );
}
