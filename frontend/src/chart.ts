import type { Sensor, Unit, View, WorkloadInterval } from './types';
import { shortBoardLabel } from './format';
import { workloadRank } from './zones';

/** Which y axis a sensor belongs to in the detail chart. */
export type ChartAxis = 'temp' | 'rpm' | 'other';

export interface LaneInterval {
  from: number;
  to: number | null;
}

export interface Lane {
  key: string;
  host: string;
  label: string;
  /** Short axis caption, e.g. "RIV · DS". */
  caption: string;
  intervals: LaneInterval[];
  color: string;
}

const LANE_COLORS = ['#a78bfa', '#22d3ee', '#4ade80', '#f472b6', '#fbbf24', '#93c5fd'];

const CORE_COLORS = ['#fca5a5', '#fb923c', '#fbbf24', '#f472b6', '#ef4444', '#e879f9'];
const FAN_COLORS = ['#38bdf8', '#2dd4bf', '#4ade80', '#60a5fa', '#93c5fd', '#06b6d4'];
const OTHER_COLORS = ['#cbd5e1', '#f0c38f', '#86efac', '#67e8f9', '#f9a8d4'];

/** Short lane label for a host id, e.g. `gpu-01` -> `G1`. Derived, not hardcoded. */
function hostShort(host: string): string {
  const parts = host.split(/[-_]/);
  const head = parts[0]?.[0] ?? '';
  const tail = parts.length > 1 ? parts[parts.length - 1].replace(/^0+/, '') : '';
  return (head + tail).toUpperCase() || host.slice(0, 2).toUpperCase();
}

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

/** Stable per-sensor colour shared by the ECharts lines and the legend chips. */
export function seriesColor(sensor: Sensor): string {
  const slot = sensor.gpu_index ?? sensor.id;
  if (sensor.kind === 'gpu_core') return CORE_COLORS[Math.abs(slot) % CORE_COLORS.length];
  if (sensor.kind === 'fan_rpm') return FAN_COLORS[Math.abs(slot) % FAN_COLORS.length];
  if (sensor.kind === 'cpu_temp' || sensor.kind === 'board_temp') return '#f0c38f';
  return OTHER_COLORS[Math.abs(slot) % OTHER_COLORS.length];
}

export function axisForSensor(sensor: Sensor): ChartAxis {
  if (sensor.kind === 'fan_rpm') return 'rpm';
  if (
    sensor.kind === 'gpu_core' ||
    sensor.kind === 'gpu_memjct' ||
    sensor.kind === 'gpu_tlimit' ||
    sensor.kind === 'cpu_temp' ||
    sensor.kind === 'board_temp'
  ) {
    return 'temp';
  }
  return 'other';
}

/** Compact legend/tooltip name: "G1 GPU4 core", "G2 CPU_FAN". */
export function chartLabel(sensor: Sensor): string {
  const host = hostShort(sensor.host);
  if (sensor.kind === 'gpu_core') return `${host} GPU${sensor.gpu_index ?? '?'} core`;
  if (sensor.kind === 'board_temp') return `${host} ${shortBoardLabel(sensor.label)}`;
  return `${host} ${sensor.label}`;
}

/** Temperatures are stored in Celsius; only the chart/axis converts. */
export function displayValue(value: number, unit: Unit, sensor?: Sensor): number {
  if (unit === 'C') return value;
  if (sensor && axisForSensor(sensor) !== 'temp') return value;
  return (value * 9) / 5 + 32;
}

/** x-axis tick label: weekday plus local HH:mm (timestamps cross as ms). */
export function formatAxisTime(tsMs: number): string {
  const date = new Date(tsMs);
  return `${DAYS[date.getDay()]} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

/**
 * ECharts 6 calls an axisPointer label formatter with a params object
 * (`{value, axisDimension, axisIndex, seriesData}`), not the raw value.
 * Accept a plain number too so the helper stays usable in tests.
 */
export function axisPointerTimeLabel(params: unknown): string {
  const raw =
    typeof params === 'number'
      ? params
      : (params as { value?: unknown } | null | undefined)?.value;
  return typeof raw === 'number' && Number.isFinite(raw) ? formatAxisTime(raw) : '';
}

function shortWorkload(label: string): string {
  const first = label.trim().split(/[\s.]+/)[0] ?? label;
  return first.slice(0, 2).toUpperCase();
}

function shortHost(host: string): string {
  return hostShort(host);
}

/**
 * Workload lanes above the plot: one per host + workload label, active jobs
 * only (Idle and Unassigned do not get a lane).
 */
export function buildLanes(workloads: readonly WorkloadInterval[], view: View): Lane[] {
  const lanes = new Map<string, Lane>();
  for (const interval of workloads) {
    if (view !== 'both' && interval.host !== view) continue;
    if (/^(idle|unassigned)$/i.test(interval.label.trim())) continue;
    const key = `${interval.host}:${interval.label}`;
    let lane = lanes.get(key);
    if (!lane) {
      lane = {
        key,
        host: interval.host,
        label: interval.label,
        caption: `${shortHost(interval.host)} · ${shortWorkload(interval.label)}`,
        intervals: [],
        color: '#a78bfa',
      };
      lanes.set(key, lane);
    }
    lane.intervals.push({ from: interval.start_ts, to: interval.end_ts });
  }

  for (const lane of lanes.values()) {
    // /api/workloads returns one row per GPU; GPUs in the same job would draw
    // the same band several times. Collapse identical spans.
    const seen = new Set<string>();
    lane.intervals = lane.intervals
      .filter((span) => {
        const key = `${span.from}:${span.to ?? 'open'}`;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort((a, b) => a.from - b.from);
  }

  return [...lanes.values()]
    .sort((a, b) => {
      const rank = workloadRank(a.label) - workloadRank(b.label);
      if (rank !== 0) return rank;
      const host = a.host.localeCompare(b.host, 'en');
      return host !== 0 ? host : a.label.localeCompare(b.label, 'en');
    })
    .map((lane, index) => ({ ...lane, color: LANE_COLORS[index % LANE_COLORS.length] }));
}

export function laneColor(index: number): string {
  return LANE_COLORS[index % LANE_COLORS.length];
}

/**
 * dataZoom works in percentages of the requested series window. A tiny event
 * window is widened to one percent so ECharts has something to draw.
 */
export function zoomPercents(
  windowFrom: number,
  windowTo: number,
  baseFrom: number,
  baseTo: number,
): { start: number; end: number } {
  if (!(baseTo > baseFrom) || !(windowTo > windowFrom)) return { start: 0, end: 100 };
  const clamp = (value: number) => Math.min(100, Math.max(0, value));
  let start = clamp(((windowFrom - baseFrom) / (baseTo - baseFrom)) * 100);
  let end = clamp(((windowTo - baseFrom) / (baseTo - baseFrom)) * 100);
  if (end - start < 1) {
    end = Math.min(100, start + 1);
    start = Math.max(0, end - 1);
  }
  return { start, end };
}
