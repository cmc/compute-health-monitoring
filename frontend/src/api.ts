import type {
  GpuInfo,
  Host,
  RangeKey,
  Sensor,
  SeriesResponse,
  SummaryResponse,
  ThermalEvent,
  UnreachableGpu,
  WorkloadInterval,
} from './types';
import { RANGE_HOURS } from './types';
import {
  mockEvents,
  mockGpus,
  mockHosts,
  mockSensors,
  mockSeries,
  mockSummary,
  mockUnreachable,
  mockWorkloads,
} from './mockData';

const MOCK =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).get('mock') === '1';

/** True when the page was opened with ?mock=1 (dev sample data, no backend). */
export function isMockMode(): boolean {
  return MOCK;
}

async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(path, { headers: { accept: 'application/json' } });
  if (!response.ok) {
    throw new Error(`${path} → HTTP ${response.status} ${response.statusText}`);
  }
  return (await response.json()) as T;
}

export function getHosts(): Promise<Host[]> {
  if (MOCK) return Promise.resolve(mockHosts);
  return getJson<Host[]>('/api/hosts');
}

export function getSensors(): Promise<Sensor[]> {
  if (MOCK) return Promise.resolve(mockSensors);
  return getJson<Sensor[]>('/api/sensors');
}

export function getUnreachable(): Promise<UnreachableGpu[]> {
  if (MOCK) return Promise.resolve(mockUnreachable);
  return getJson<UnreachableGpu[]>('/api/unreachable');
}

/**
 * Static per-GPU nvidia-smi detail. An older backend has no /api/gpus: a 404
 * (or an empty list) means every static cell simply renders "—", while the
 * live sensor readings keep the table useful.
 */
export async function fetchGpus(): Promise<GpuInfo[]> {
  if (MOCK) return Promise.resolve(mockGpus);
  const response = await fetch('/api/gpus', { headers: { accept: 'application/json' } });
  if (response.status === 404) return [];
  if (!response.ok) {
    throw new Error(`/api/gpus → HTTP ${response.status} ${response.statusText}`);
  }
  const body = (await response.json()) as GpuInfo[];
  return Array.isArray(body) ? body : [];
}

export interface EventQuery {
  from?: number;
  to?: number;
  open?: boolean;
}

export function getEvents(query: EventQuery = {}): Promise<ThermalEvent[]> {
  if (MOCK) {
    return Promise.resolve(
      query.open ? mockEvents.filter((event) => event.end_ts === null) : mockEvents,
    );
  }
  const params = new URLSearchParams();
  if (query.from !== undefined) params.set('from', String(query.from));
  if (query.to !== undefined) params.set('to', String(query.to));
  if (query.open !== undefined) params.set('open', query.open ? '1' : '0');
  const suffix = params.toString();
  return getJson<ThermalEvent[]>(`/api/events${suffix ? `?${suffix}` : ''}`);
}

export function getOpenEvents(): Promise<ThermalEvent[]> {
  return getEvents({ open: true });
}

/** /api/summary has no ids parameter: it returns every sensor. */
export function getSummary(from: number, to: number, bins = 300): Promise<SummaryResponse> {
  if (MOCK) {
    return Promise.resolve(
      mockSummary(
        mockSensors.map((sensor) => sensor.id),
        from,
        to,
        bins,
      ),
    );
  }
  const params = new URLSearchParams({
    from: String(Math.floor(from)),
    to: String(Math.floor(to)),
    bins: String(bins),
  });
  return getJson<SummaryResponse>(`/api/summary?${params.toString()}`);
}

export function getSeries(
  ids: number[],
  from: number,
  to: number,
  points = 2000,
): Promise<SeriesResponse> {
  if (MOCK) return Promise.resolve(mockSeries(ids, from, to, points));
  const params = new URLSearchParams({
    ids: ids.join(','),
    from: String(Math.floor(from)),
    to: String(Math.floor(to)),
    points: String(points),
  });
  return getJson<SeriesResponse>(`/api/series?${params.toString()}`);
}

export function getWorkloads(from: number, to: number): Promise<WorkloadInterval[]> {
  if (MOCK) return Promise.resolve(mockWorkloads);
  const params = new URLSearchParams({ from: String(from), to: String(to) });
  return getJson<WorkloadInterval[]>(`/api/workloads?${params.toString()}`);
}

export async function ackEvent(id: number): Promise<void> {
  if (MOCK) return;
  const response = await fetch(`/api/events/${id}/ack`, { method: 'POST' });
  if (!response.ok) {
    throw new Error(`/api/events/${id}/ack → HTTP ${response.status} ${response.statusText}`);
  }
}

/** Unix-second window for a header range, ending now. */
export function rangeWindow(range: RangeKey, nowSeconds = Math.floor(Date.now() / 1000)): {
  from: number;
  to: number;
} {
  return { from: nowSeconds - RANGE_HOURS[range] * 3600, to: nowSeconds };
}
