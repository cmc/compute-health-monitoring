// Mirrors docs/superpowers/global-constraints.md § "API contract".
// Timestamps are integer unix seconds (UTC) everywhere.

export type HostState = 'live' | 'bmc' | 'stale' | 'fans_unavailable';
export type PollPath = 'ssh' | 'bmc' | 'none';

export interface Host {
  name: string;
  state: HostState;
  last_poll_ts: number | null;
  last_path: PollPath;
  last_error: string | null;
}

export type SensorKind =
  | 'gpu_core'
  | 'gpu_memjct'
  | 'gpu_fan_pct'
  | 'gpu_power'
  | 'gpu_util'
  | 'gpu_tlimit'
  | 'gpu_mem_util'
  | 'gpu_vram'
  | 'gpu_sm_clock'
  | 'fan_rpm'
  | 'cpu_temp'
  | 'board_temp';

export type Bucket = 'idle' | 'partial' | 'full';
export type Severity = 'info' | 'warning' | 'critical';

export interface Baseline {
  p05: number;
  p50: number;
  p95: number;
}

export interface OpenEvent {
  id: number;
  rule: string;
  severity: Severity;
}

export interface Sensor {
  id: number;
  host: string;
  key: string;
  kind: SensorKind;
  label: string;
  unit: string;
  gpu_index: number | null;
  value: number | null;
  ts: number | null;
  bucket: Bucket | null;
  baseline: Baseline | null;
  learning: boolean;
  present: boolean;
  workload: string | null;
  open_event: OpenEvent | null;
}

export type SeriesPoint = [ts: number, min: number, max: number, avg: number];

export interface SensorSeries {
  id: number;
  points: SeriesPoint[];
}

export interface SeriesResponse {
  from: number;
  to: number;
  series: SensorSeries[];
}

export interface SummarySensor {
  id: number;
  min: number;
  avg: number;
  max: number;
  over_threshold_s: number;
  /** One value per requested bin, aligned to the response's from/to. */
  band: (number | null)[];
}

export interface SummaryResponse {
  from: number;
  to: number;
  sensors: SummarySensor[];
}

export interface WorkloadInterval {
  host: string;
  gpu_index: number;
  label: string;
  start_ts: number;
  end_ts: number | null;
}

export interface UnreachableGpu {
  host: string;
  gpu_index: number;
  bus_id: string;
  since_ts: number;
}

/**
 * Static nvidia-smi detail from GET /api/gpus (Task 11a). These change only
 * on driver events, not every poll, so they are joined to the live sensor
 * readings by (host, gpu_index).
 */
export interface GpuInfo {
  host: string;
  gpu_index: number;
  uuid: string | null;
  name: string | null;
  pstate: string | null;
  power_limit_w: number | null;
  vram_total_mib: number | null;
  sm_clock_max_mhz: number | null;
  throttle_mask: number | null;
  throttle: string[];
  pcie_gen: number | null;
  pcie_width: number | null;
  updated_ts: number | null;
}

export interface ThermalEvent {
  id: number;
  host: string;
  sensor_id: number | null;
  rule: string;
  severity: Severity;
  message: string;
  start_ts: number;
  end_ts: number | null;
  last_value: number | null;
  acked_at: number | null;
}

export type Unit = 'C' | 'F';
export type RangeKey = '1h' | '6h' | '24h' | '72h' | '7d';
/** `both`, or the name of a host returned by `/api/hosts`. */
export type View = 'both' | (string & {});

export const RANGE_HOURS: Record<RangeKey, number> = {
  '1h': 1,
  '6h': 6,
  '24h': 24,
  '72h': 72,
  '7d': 168,
};

export const RANGE_KEYS: RangeKey[] = ['1h', '6h', '24h', '72h', '7d'];
export const DEFAULT_RANGE: RangeKey = '72h';
