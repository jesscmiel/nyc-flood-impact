export type EventMode = "historical" | "live";
export type ScenarioId = "S01" | "S02" | "S03" | "S04" | "S05" | "S06" | "S07";
export type Quantile = "P10" | "P50" | "P90";
export type SewerClog = 0 | 30 | 60;
export type MapViewMode = "2D" | "3D";
export type BasemapMode = "satellite" | "dark";
export type MapLayerId = "flood" | "radar" | "311";
export type DrawerId = "triage" | "cosmos" | "validation" | "dispatch";

// ── NVIDIA Agentic Decision Support (Ops Copilot) ──
export type AgentAction =
  | { id: string; type: "select_asset"; asset_id: string; label: string }
  | { id: string; type: "open_dispatch"; vehicle_profile: "swift_water" | "ambulance"; label: string }
  | { id: string; type: "set_scenario"; quantile: "P10" | "P50" | "P90"; sewer_blockage: number; step_idx: number; label: string }
  | { id: string; type: "open_cosmos"; label: string }
  | { id: string; type: "open_validation"; label: string };

export interface AgentCitation {
  id: string;
  label: string;
  value: string;
  source: string;
}

export interface AgentQueryBody {
  message: string;
  mode: "historical" | "live";
  event_id: string;
  quantile: string;
  sewer_blockage: number;
  step_idx: number;
  selected_asset_id: string | null;
}

export interface AgentResponse {
  answer: string;
  takeaways: string[];
  citations: AgentCitation[];
  recommended_actions: AgentAction[];
  intent: string;
  engine: string;
  engine_note: string | null;
  context: { scenario_label: string; mode: string; step_idx: number; quantile: string; sewer_blockage: number };
  latency_ms: number;
}
export type VehicleType = "ambulance" | "swift_water_truck" | "dep_pump_truck";

export interface SceneQuery {
  event_id: string;
  scenario: ScenarioId;
  quantile: Quantile;
  sewer_clogging: SewerClog;
  assimilate_live: boolean;
  hour: number;
  mode?: EventMode;
  /** Live: the serving StormScope snapshot — a new snapshot refetches the scene (fresh t=0). */
  snapshot?: string | null;
}

export interface HealthResponse {
  status: string;
  gpu?: string;
  dem_sha?: string;
  dem_sha_ok?: boolean;
  frontend_built?: boolean;
  mode?: string;
  development_fixture?: boolean;
  data_class?: string;
  fixture_label?: string;
  scientific_result?: boolean;
  message?: string;
}

export interface GeoFeatureCollection {
  type: "FeatureCollection";
  features?: GeoFeature[];
}

export interface GeoFeature {
  type: "Feature";
  geometry?: { type: string; coordinates: unknown };
  properties?: Record<string, unknown>;
}

export interface SceneConfig {
  hour: number;
  percentile: string;
  scenario_id: string;
  operational_mode?: string;
  event_id?: string;
}

export interface FloodOverlay {
  data_uri?: string;
  bounds?: { west: number; south: number; east: number; north: number };
  maplibre_coordinates?: number[][];
  percentile?: string;
  hour?: number;
  vmax_m?: number;
  depth_grid?: number[][];
}

export interface BuildingFootprint3D {
  id?: string;
  polygon: number[][];
  height_m: number;
  depth_hourly?: number[];
  neighborhood?: string;
}

export interface SceneData {
  config: SceneConfig;
  loss?: SceneLoss;
  flood_overlay?: FloodOverlay;
  flood_cells?: FloodCell[];
  buildings?: GeoFeatureCollection;
  critical?: GeoFeatureCollection;
  subway?: GeoFeatureCollection;
  floodnet?: GeoFeatureCollection | unknown[];
  kpis?: Record<string, unknown>;
  timeline?: { hours?: number[]; labels?: string[] };
  playback?: Record<string, unknown>;
  assets?: ClassifiedAsset[];
  classified_assets?: ClassifiedAsset[];
  hydrograph?: Record<string, unknown>;
  ensemble_hydrograph?: Record<string, unknown>;
  earth2_forcing?: Record<string, unknown>;
  validation_metrics?: Record<string, unknown>;
  live_telemetry?: {
    assimilated?: boolean;
    rmse_badge?: string;
    error?: string;
    mode?: string;
    reason?: string;
    n_obs?: number;
    when_utc?: string;
    applied_to_cells?: boolean;
    sources?: Record<string, number>;
  };
  live_status?: LiveStatus;
  building_footprints_3d?: BuildingFootprint3D[];
  sewer_clogging?: { blockage_pct: number; mean_delta_m?: number };
  reports_311?: Reports311Collection;
  compromised_roads_geojson?: GeoFeatureCollection;
  dem_sha?: string;
  meta?: { serve_ms?: number; cached?: boolean; n_flood_cells?: number; n_assets?: number; mode?: string };
}

export interface ClassifiedAsset {
  id: string;
  name: string;
  type?: string;
  tier?: string;
  depth_m?: number;
  peak_depth_m?: number;
  lon?: number;
  lat?: number;
  depth_hourly?: number[];
  hourly_depth_m?: number[];
  status_at_peak?: string;
  /** Continuous road polyline [[lon,lat], ...] for PathLayer */
  path?: number[][];
  /** Building footprint ring [[lon,lat], ...] for PolygonLayer */
  polygon?: number[][];
  height_m?: number;
  asset_threshold_m?: number;
  /** Borough from NYC DCP borough polygons (server-side point-in-polygon). */
  borough_name?: string;
  borough?: string;
  /** Street address (facilities) or line + routes (subway). */
  locator?: string | null;
  /** HAZUS-style damage at the asset's forecast peak (see scene.loss.basis). */
  damage_usd?: number;
  damage_usd_bias_adjusted?: number;
  replacement_usd?: number;
  damage_ratio?: number;
  loss_sector?: "buildings" | "lifelines_transit" | "arterial_roads";
}

export interface LossSector {
  label: string;
  musd: number;
  n_assets: number;
  n_damaged: number;
}

export interface SceneLoss {
  method?: string;
  evaluated_at?: string;
  total_musd?: number;
  total_by_step?: number[];
  n_damaged_by_step?: number[];
  sectors?: Record<"buildings" | "lifelines_transit" | "arterial_roads", LossSector>;
  basis?: string[];
  bias_adjusted?: { depth_bias_m: number; total_musd: number; sectors: Record<string, LossSector> };
  bias_source?: string;
  error?: string;
  citywide_reference?: {
    source?: string;
    damaged_buildings?: number;
    repair_recovery_musd?: number;
  };
}

export interface FloodCell {
  id?: string;
  lon: number;
  lat: number;
  basin?: string;
  h_hourly: number[];
  susceptibility_hourly?: number[];
  radar_hourly?: number[];
  radar_dbz_hourly?: number[];
  precip_hourly?: number[];
  precip_mmhr_hourly?: number[];
}

export interface LiveStatus {
  mode?: string;
  model_engine?: string;
  nowcast_engine?: string;
  nws_headline?: string;
  live_weather_summary?: string;
  storm_date_label?: string;
  storm_start_iso?: string;
  observed_tide_m?: number;
  peak_radar_dbz?: number;
  peak_radar_hour?: number;
  demo_mode?: boolean;
  dry_clear?: boolean;
  stress_test_label?: string;
  alerts?: string[];
  temp_c?: number;
  temp_f?: number;
  humidity_pct?: number;
  wind_mps?: number;
  wind_dir_deg?: number;
  qpf_mmhr?: number;
  qpf_in_hr?: number;
  qpf_hourly?: number[];
  qpf_mmhr_hourly?: number[];
  surge_hourly_m?: number[];
  short_forecast?: string;
  nexrad_tiles?: string;
  goes_tiles?: string;
  nowcast_tile_url?: string;
  nowcast_step_minutes?: number;
  nowcast_max_lead_minutes?: number;
  nowcast_n_steps?: number;
  lead_minutes?: number[];
  skill_window_hours?: number[];
  valid_time_utc?: string;
  timeline_mode?: string;
  peak_step?: number;
}

export interface WeatherLiveResponse {
  ok?: boolean;
  mode?: EventMode;
  header?: string;
  storm_date_label?: string;
  event_id?: string;
  hour?: number;
  temp_c?: number | null;
  temp_f?: number | null;
  short_forecast?: string;
  humidity_pct?: number | null;
  wind_mps?: number | null;
  wind_dir_deg?: number | null;
  qpf_mmhr?: number;
  qpf_in_hr?: number;
  qpf_hourly?: number[];
  qpf_mmhr_hourly?: number[];
  surge_hourly_m?: number[];
  observed_tide_m?: number;
  tide_ft?: number;
  nws_headline?: string;
  dry_clear?: boolean;
  radar_dbz_now?: number | null;
  alerts?: string[];
  source?: string;
  obs_station?: string;
}

export interface Report311Feature {
  type: "Feature";
  geometry?: { type: string; coordinates: number[] };
  properties?: {
    id?: string;
    created_date?: string;
    address?: string;
    descriptor?: string;
    status?: string;
    borough?: string;
    is_catch_basin?: boolean;
  };
}

export interface Reports311Collection {
  type?: string;
  features?: Report311Feature[];
  n_reports?: number;
  n_catch_basin?: number;
  source?: string;
}

export interface BlockBuilding {
  bin?: string;
  name?: string;
  footprint_local_m?: number[][];
  footprint_lonlat?: number[][];
  height_roof_m?: number;
  height_m?: number;
  typology?: string;
  facade_style?: string;
  roof_style?: string;
  frontage_m?: number;
  hmax_m?: number;
  depth_hourly_m?: number[];
  h_hourly?: number[];
}

export interface BlockInfra {
  kind: string;
  id?: string;
  name?: string;
  dx: number;
  dz: number;
  hmax_m?: number;
  compromised?: boolean;
}

export interface BlockScene {
  lon?: number;
  lat?: number;
  origin?: { lon: number; lat: number };
  address?: string;
  location_name?: string;
  neighborhood?: string;
  neighborhood_typology?: string;
  buildings?: BlockBuilding[] | GeoFeatureCollection;
  infrastructure?: BlockInfra[];
  street?: {
    bearing_deg?: number;
    street_bearing_deg?: number;
    road_width_m?: number;
    sidewalk_width_m?: number;
    curb_height_m?: number;
  };
  street_bearing_deg?: number;
  road_width_m?: number;
  street_mesh?: Record<string, unknown>;
  water_level_m?: number;
  depth_hourly_m?: number[];
  h_hourly?: number[];
  curb_height_m?: number;
  n_buildings?: number;
  source?: string;
  street_names?: string[];
  roads?: { id?: string; name?: string; coordinates?: number[][] }[];
  trees?: { id?: string; dx: number; dz: number; lon?: number; lat?: number }[];
  interventions?: unknown[];
  interventions_available?: string[];
  telemetry?: { water_depth_m?: number; curb_height_m?: number; status?: string };
  hour?: number;
}

export interface StreetDepthFloodBody {
  lon: number;
  lat: number;
  water_depth_m?: number;
  curb_height_m?: number;
  location_name?: string;
  hour?: number;
  event_id?: string;
}

export interface StreetDepthFloodResult {
  ok?: boolean;
  source?: string;
  photo_title?: string;
  photo_url?: string;
  depth_engine?: string;
  water_depth_m?: number;
  image_png_b64: string;
  width?: number;
  height?: number;
  error?: string;
}

export interface StreetPhotorealBody {
  canvas_png_b64: string;
  depth_mask_b64?: string | null;
  lon?: number;
  lat?: number;
  location_name?: string;
  facade_style?: string;
  water_depth_m?: number;
  rain_mmhr?: number;
  model_id?: string;
  hour?: number;
  event_id?: string;
}

export interface StreetPhotorealResult {
  ok?: boolean;
  source?: string;
  model_id?: string;
  model_badge?: string;
  image_png_b64: string;
  width?: number;
  height?: number;
  latency_ms?: number;
}

export interface AppConfig {
  has_nvidia_api?: boolean;
  cosmos_transfer_model?: string;
  street_engine?: string;
}

export interface InterventionSimulateBody {
  preset_id?: string;
  custom_type?: string | null;
  neighborhood?: string;
  crest_height_m?: number;
  cn_reduction?: number;
  mode?: "surrogate" | "exact";
  rain_peak?: number;
  surge_peak?: number;
  event_id?: string;
  lon?: number;
  lat?: number;
  length_m?: number;
  height_m?: number;
}

export interface InterventionDeltaCell {
  lon: number;
  lat: number;
  delta_h_m: number;
}

export interface InterventionSimulateResult {
  run_id: string;
  mode: string;
  latency_ms?: number;
  scorecard?: Record<string, unknown>;
  delta_h?: number[][];
  delta_cells?: InterventionDeltaCell[];
  delta_overlay_data_uri?: string;
  protected_buildings?: number;
  impacted_blocks?: number;
  avoided_loss_usd?: number;
  capex_usd?: number;
  bcr?: number;
  usda_url?: string;
  usd_stage_path?: string;
  capex_bcr?: Record<string, unknown>;
  preset_id?: string;
}

export type CosmosModelId =
  | "nvidia/Cosmos-Reason2-2B"
  | "nvidia/Cosmos-Reason2-8B"
  | "nvidia/Cosmos3-Edge"
  | "nvidia/Cosmos3-Nano"
  | "grounded-cv-fast";

export interface CosmosAnalyzeBody {
  source_url?: string | null;
  route_id?: string;
  camera_id?: string | null;
  hour?: number;
  step?: number;
  max_frames?: number;
  event_id?: string;
  model_id?: CosmosModelId | string;
}

export interface CosmosAnalyzeResult {
  ingestion_status?: Record<string, unknown>;
  ingestion_banner?: string;
  source_type?: string;
  resolution?: string;
  peak_depth_m?: number;
  best_flood_frame_index?: number;
  worst_frame_index?: number;
  detections?: CosmosDetection[];
  camera_id?: string;
  model_id?: string;
  model_badge?: string;
  model_label?: string;
  inference?: {
    real_model?: boolean;
    model_id?: string;
    device?: string;
    dtype?: string;
    load_ms?: number;
    infer_ms?: number;
    ms_per_frame?: number;
    n_frames?: number;
    source_type?: string;
    source_label?: string;
    geotagged?: boolean;
    vram_peak_mib?: number;
    vram_release?: { released?: boolean; freed_mib?: number };
    gpu_after_release?: { vram_used_mib?: number };
  };
}

export interface CosmosDetection {
  timestamp_label?: string;
  estimated_depth_m?: number;
  hazard_class?: string;
  passability?: string;
  confidence?: number;
  raw_frame_b64?: string;
  annotated_frame_b64?: string;
  scene?: Record<string, unknown>;
  water?: Record<string, unknown>;
  safety_hazard?: Record<string, unknown>;
  mechanism?: Record<string, unknown>;
  reasoning_trace?: string;
  recommended_reroute?: string;
}

export interface ArchiveSnapshotBody {
  event_id?: string;
  sewer_blockage_pct?: number;
  hour?: number;
}

export interface ArchiveSnapshotResult {
  path?: string;
  manifest?: Record<string, unknown>;
  metrics?: Record<string, unknown>;
  dem_sha?: string;
}

export interface StreetViewSelection {
  lon: number;
  lat: number;
  label?: string;
}

export interface RoutingOptimizeBody {
  event_id: string;
  mode: EventMode;
  scenario: ScenarioId;
  quantile: Quantile;
  sewer_clogging: number;
  hour: number;
  /** 10-minute timeline frame (Historical 0..144, Live 0..n-1) — authoritative over ``hour``. */
  step?: number;
  vehicle_type: VehicleType;
  apply_active_intervention: boolean;
}

export interface DispatchStop {
  id: string;
  name: string;
  kind?: string;
  lon: number;
  lat: number;
  eta_min: number;
}

export interface DispatchRoute {
  vehicle_id: string;
  depot_id: string;
  depot_name: string;
  order_ids: string[];
  stops: DispatchStop[];
  coordinates: number[][];
  eta_min: number;
  street_legs?: string[];
}

export interface RoutingOptimizeResult {
  solver_backend: string;
  hour: number;
  vehicle_type: VehicleType | string;
  h_max_m?: number;
  total_eta_min: number;
  dry_baseline_eta_min: number;
  detour_delay_min: number;
  blocked_segments_count: number;
  segments_flooded_over_0_30m?: number;
  blocked_corridors?: { name: string; depth_m: number }[];
  rerouted_orders?: { id: string; name: string }[];
  infeasible_orders?: {
    id: string;
    name: string;
    kind?: string;
    reason?: string;
    blocking_segments?: { name: string; edge_id: string; depth_m: number }[];
    access_edges?: { name: string; depth_m: number; blocked: boolean }[];
    access_degree?: number;
    single_access?: boolean;
    dry_path_min?: number | null;
  }[];
  hospitals_reachable_pct?: number;
  n_nodes?: number;
  n_edges?: number;
  impact_summary: string;
  routes: DispatchRoute[];
  gpu_error?: string | null;
  matrix_source?: string;
  solver_telemetry?: {
    solver_status?: string;
    gpu_total_ms?: number;
    cost_matrix_ms?: number;
    vrp_solve_ms?: number;
    cuopt_version?: string;
    gpu_before?: { name?: string; vram_used_mib?: number; util_pct?: number };
    gpu_after?: { name?: string; vram_used_mib?: number; util_pct?: number };
  };
}

export interface DispatchRouteOverlay {
  vehicle_id: string;
  depot_name: string;
  eta_min: number;
  coordinates: number[][];
  color: [number, number, number, number];
}
export interface EnsembleMember {
  scenario: string;
  quantile: string;
  depth_scale: number;
  rain_in_hr: number[];
  depth_max_sensor_m: number[];
  metrics: {
    rain_rmse_in_hr: number;
    rain_bias_in_hr: number;
    depth_rmse_m: number;
    depth_bias_m: number;
    peak_depth_rmse_m: number;
    peak_depth_bias_m: number;
    csi_0_05?: number;
    csi_0_15?: number;
    csi_0_5?: number;
  };
}

export interface EnsembleVerification {
  event_id: string;
  hours: number[];
  observed: {
    rain_in_hr: number[];
    floodnet_max_depth_m: number[];
    floodnet_sensors: { sensor_id: string; obs_peak_m: number; model_raster_m: number }[];
    reports_311_per_hour: number[];
    reports_311_total: number;
  };
  envelope: {
    rain_in_hr: { lo: number[]; p50: number[]; hi: number[] };
    depth_max_sensor_m: { lo: number[]; p50: number[]; hi: number[] };
  };
  members: EnsembleMember[];
  notes: string[];
}

// ── Blind / zero-shot Ida audit (data/validation/ida_asset_validation.json → headline) ──
export interface ZeroShotCorridor {
  name: string;
  "first_h_ge_0.30m": number | null;
  peak_m: number;
  n_311_within_400m: number;
}
export interface ZeroShotAudit {
  generated_utc: string;
  provenance: Record<string, string>;
  headline: {
    corridors: Record<
      string,
      {
        documented: string[];
        n_scorable: number;
        not_scorable: string[];
        "flagged_by_T+6h": number;
        "flagged_by_T+14h": number;
        missed: string[];
        detail: ZeroShotCorridor[];
      }
    >;
    lifeline_ranking: Record<
      string,
      {
        n_assets: number;
        base_rate_311: number;
        auc: number | null;
        auc_by_type: Record<string, number | null>;
        "recall_T+6h": number;
        "recall_T+14h": number;
        "precision_T+14h": number;
        "lift_T+14h": number;
        median_lead_vs_first_311_h: number | null;
        "recall_T+14h_with_in_sample_offset": number;
      }
    >;
    hospital_first_flagged: Record<string, Record<string, string>>;
    onset_vs_floodnet: {
      "n_sensors_crossing_0.30m": number;
      model_early_by_h: number[];
      median_model_early_h: number | null;
      first_floodnet_reading_h: number | null;
    };
    sensors: { peak_rmse_m: number; peak_bias_m: number; loo_bias_range_m: number[]; n: number };
    assimilation: {
      status?: string;
      n_pairs?: number;
      rmse_prior_m?: number;
      rmse_assimilated_m?: number;
      rmse_reduction_pct?: number;
      first_floodnet_reading_h: number | null;
    };
  };
}
