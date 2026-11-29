import type {
  RangeKey,
  Sensor,
  ThermalEvent,
  Unit,
  UnreachableGpu,
  View,
} from './types';
import { DEFAULT_RANGE, RANGE_HOURS, RANGE_KEYS } from './types';

export interface UrlState {
  view: View;
  range: RangeKey;
  unit: Unit;
  /** Event id from `?event=<id>`, or null. */
  event: number | null;
}

export interface Window {
  from: number;
  to: number;
}

/** A view is `both` or a host id; host ids come from the deployment config. */
const HOST_TOKEN = /^[a-z0-9][a-z0-9._-]*$/i;

function isView(value: string | null): value is View {
  return value !== null && HOST_TOKEN.test(value);
}

function isRange(value: string | null): value is RangeKey {
  return value !== null && (RANGE_KEYS as string[]).includes(value);
}

/** Two selections are the same regardless of order. */
export function sameSelection(a: readonly number[], b: readonly number[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((id) => set.has(id));
}

/** Clicking a tile toggles exactly that sensor. */
export function toggleSensor(selected: readonly number[], sensorId: number): number[] {
  return selected.includes(sensorId)
    ? selected.filter((id) => id !== sensorId)
    : [...selected, sensorId];
}

/**
 * Clicking a zone header replaces the selection with the zone's sensors.
 * Clicking the same zone again clears it, matching the tile behaviour.
 */
export function applyZoneSelection(selected: readonly number[], ids: readonly number[]): number[] {
  if (ids.length === 0) return [];
  return sameSelection(selected, ids) ? [] : [...ids];
}

/**
 * The default chart set: every GPU core plus every fan that is actually
 * present, for the visible hosts. Unreachable GPUs have no usable series even
 * if a stale core sensor is still in the snapshot.
 */
export function defaultSelectionIds(
  sensors: Sensor[],
  view: View,
  unreachable: readonly UnreachableGpu[] = [],
): number[] {
  const gone = new Set(unreachable.map((gpu) => `${gpu.host}:${gpu.gpu_index}`));
  return sensors
    .filter((sensor) => view === 'both' || sensor.host === view)
    .filter((sensor) => sensor.kind === 'gpu_core' || (sensor.kind === 'fan_rpm' && sensor.present))
    .filter(
      (sensor) =>
        !(
          sensor.kind === 'gpu_core' &&
          sensor.gpu_index !== null &&
          gone.has(`${sensor.host}:${sensor.gpu_index}`)
        ),
    )
    .map((sensor) => sensor.id);
}

function hostSelection(host: string, sensors: Sensor[]): number[] {
  const cores = sensors
    .filter((sensor) => sensor.host === host && sensor.kind === 'gpu_core')
    .map((sensor) => sensor.id);
  const fans = sensors
    .filter((sensor) => sensor.host === host && sensor.kind === 'fan_rpm' && sensor.present)
    .map((sensor) => sensor.id);
  return [...new Set([...cores, ...fans])];
}

/**
 * `?event=<id>` or "show in chart": plot the event's sensor. Events without a
 * sensor (host_stale, gpu_unreachable) plot that host's GPUs and fans instead.
 */
export function selectionForEvent(event: ThermalEvent, sensors: Sensor[]): number[] {
  if (event.sensor_id !== null && sensors.some((sensor) => sensor.id === event.sensor_id)) {
    return [event.sensor_id];
  }
  return hostSelection(event.host, sensors);
}

/**
 * The time window the chart zooms to for an event, widened when the event was
 * shorter than a readable minimum span (15 min by default).
 */
export function eventWindow(
  event: Pick<ThermalEvent, 'start_ts' | 'end_ts'>,
  now: number,
  minSpan = 15 * 60,
): Window {
  let from = event.start_ts;
  let to = Math.max(event.end_ts ?? now, from + 1);
  const span = to - from;
  if (span < minSpan) {
    const pad = (minSpan - span) / 2;
    from -= pad;
    to += pad;
  }
  return { from: Math.max(0, Math.floor(from)), to: Math.ceil(to) };
}

/** Smallest range preset that reaches back to `from`. */
export function rangeForWindow(from: number, _to: number, now: number): RangeKey {
  const hours = Math.max(0, (now - from) / 3600);
  return RANGE_KEYS.find((key) => RANGE_HOURS[key] >= hours) ?? '7d';
}

export function parseUrlState(search: string): UrlState {
  const params = new URLSearchParams(search.startsWith('?') ? search : `?${search}`);
  const rawEvent = params.get('event');
  const event = rawEvent !== null && /^\d+$/.test(rawEvent) ? Number(rawEvent) : null;
  const view = params.get('view');
  const range = params.get('range');
  return {
    view: isView(view) ? view : 'both',
    range: isRange(range) ? range : DEFAULT_RANGE,
    unit: params.get('unit') === 'F' ? 'F' : 'C',
    event: event !== null && event > 0 ? event : null,
  };
}

export interface UrlPatch {
  view?: View;
  range?: RangeKey;
  unit?: Unit;
  event?: number | null;
}

/**
 * URL state is written with history.replaceState, so opening the dashboard
 * again (or sharing the address) restores the same host/range/event.
 */
export function buildUrlSearch(currentSearch: string, patch: UrlPatch): string {
  const params = new URLSearchParams(
    currentSearch.startsWith('?') ? currentSearch.slice(1) : currentSearch,
  );
  if (patch.view !== undefined) params.set('view', patch.view);
  if (patch.range !== undefined) params.set('range', patch.range);
  if (patch.unit !== undefined) params.set('unit', patch.unit);
  if (patch.event !== undefined) {
    if (patch.event === null) params.delete('event');
    else params.set('event', String(patch.event));
  }
  const text = params.toString();
  return text ? `?${text}` : '';
}
