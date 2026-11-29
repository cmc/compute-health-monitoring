import type { Sensor, UnreachableGpu } from './types';

export type ZoneKind = 'gpu' | 'unavailable' | 'chassis';

export interface GpuGroup {
  index: number;
  workload: string | null;
  core: Sensor | null;
  fanPct: Sensor | null;
  power: Sensor | null;
  util: Sensor | null;
  memJct: Sensor | null;
}

export interface Zone {
  id: string;
  host: string;
  kind: ZoneKind;
  /** Workload label for a GPU zone; "Unavailable"; "Chassis cooling". */
  label: string;
  gpuIndexes: number[];
  gpus: GpuGroup[];
  /** Chassis sensors in display order (fans, CPU, then board). */
  sensors: Sensor[];
  unreachable: UnreachableGpu[];
}

export interface HostZones {
  host: string;
  zones: Zone[];
}

const DEEPSEEK = 'Llama 3.3 70B';
const QWEN = 'Qwen2.5 32B';
const UNASSIGNED = 'Unassigned';
const IDLE = 'Idle';
const UNAVAILABLE = 'Unavailable';
const CHASSIS = 'Chassis cooling';

/** The order requested for workload zones, then everything else. */
export function workloadRank(label: string): number {
  if (label === DEEPSEEK) return 0;
  if (label === QWEN) return 1;
  if (label === UNASSIGNED) return 100;
  if (label === IDLE) return 101;
  return 2;
}

export function workloadLabel(workload: string | null | undefined): string {
  const trimmed = (workload ?? '').trim();
  if (!trimmed) return UNASSIGNED;
  if (trimmed.toLowerCase() === 'idle') return IDLE;
  return trimmed;
}

function slug(label: string): string {
  return label
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '');
}

function byLabel(a: { label: string }, b: { label: string }): number {
  return a.label.localeCompare(b.label, 'en');
}

function collectHosts(sensors: Sensor[], unreachable: UnreachableGpu[]): string[] {
  const order: string[] = [];
  const seen = new Set<string>();
  const add = (host: string) => {
    if (!seen.has(host)) {
      seen.add(host);
      order.push(host);
    }
  };
  for (const sensor of sensors) add(sensor.host);
  for (const gpu of unreachable) add(gpu.host);
  return order;
}

function gpuGroup(index: number, sensors: Sensor[]): GpuGroup {
  const find = (kind: Sensor['kind']) => sensors.find((s) => s.kind === kind) ?? null;
  const core = find('gpu_core');
  return {
    index,
    workload: core?.workload ?? sensors.find((s) => s.workload !== null)?.workload ?? null,
    core,
    fanPct: find('gpu_fan_pct'),
    power: find('gpu_power'),
    util: find('gpu_util'),
    memJct: find('gpu_memjct'),
  };
}

function chassisSensors(sensors: Sensor[]): Sensor[] {
  const fans = sensors
    .filter((s) => s.kind === 'fan_rpm' && s.present)
    .sort(byLabel);
  const cpu = sensors.filter((s) => s.kind === 'cpu_temp').sort(byLabel);
  const board = sensors.filter((s) => s.kind === 'board_temp').sort(byLabel);
  return [...fans, ...cpu, ...board];
}

/**
 * Build the workload zones for every host seen in `sensors`/`unreachable`.
 *
 * GPU zones are one per distinct workload label (Llama, Qwen, other,
 * Unassigned, Idle), then the unreachable GPUs, then Chassis cooling with
 * present fans and CPU/board temperatures only.
 */
export function buildZones(sensors: Sensor[], unreachable: UnreachableGpu[]): HostZones[] {
  return collectHosts(sensors, unreachable).map((host) => {
    const hostSensors = sensors.filter((s) => s.host === host);
    const gone = unreachable
      .filter((gpu) => gpu.host === host)
      .slice()
      .sort((a, b) => a.gpu_index - b.gpu_index);
    const goneIndexes = new Set(gone.map((gpu) => gpu.gpu_index));

    const gpuIndexes = new Set<number>();
    for (const sensor of hostSensors) {
      if (sensor.gpu_index !== null && sensor.kind.startsWith('gpu_')) {
        gpuIndexes.add(sensor.gpu_index);
      }
    }

    const byWorkload = new Map<string, number[]>();
    for (const index of [...gpuIndexes].sort((a, b) => a - b)) {
      if (goneIndexes.has(index)) continue;
      const group = gpuGroup(
        index,
        hostSensors.filter((s) => s.gpu_index === index),
      );
      const label = workloadLabel(group.workload);
      const list = byWorkload.get(label) ?? [];
      list.push(index);
      byWorkload.set(label, list);
    }

    const zones: Zone[] = [];
    for (const label of [...byWorkload.keys()].sort((a, b) => {
      const rank = workloadRank(a) - workloadRank(b);
      return rank !== 0 ? rank : a.localeCompare(b, 'en');
    })) {
      const indexes = byWorkload.get(label)!;
      const gpus = indexes.map((index) =>
        gpuGroup(
          index,
          hostSensors.filter((s) => s.gpu_index === index),
        ),
      );
      zones.push({
        id: `${host}:gpu:${slug(label)}`,
        host,
        kind: 'gpu',
        label,
        gpuIndexes: indexes,
        gpus,
        sensors: gpus.flatMap((gpu) =>
          [gpu.core, gpu.fanPct, gpu.power, gpu.util, gpu.memJct].filter(
            (s): s is Sensor => s !== null,
          ),
        ),
        unreachable: [],
      });
    }

    if (gone.length > 0) {
      zones.push({
        id: `${host}:unavailable`,
        host,
        kind: 'unavailable',
        label: UNAVAILABLE,
        gpuIndexes: gone.map((gpu) => gpu.gpu_index),
        gpus: [],
        sensors: [],
        unreachable: gone,
      });
    }

    const chassis = chassisSensors(hostSensors);
    if (chassis.length > 0) {
      zones.push({
        id: `${host}:chassis`,
        host,
        kind: 'chassis',
        label: CHASSIS,
        gpuIndexes: [],
        gpus: [],
        sensors: chassis,
        unreachable: [],
      });
    }

    return { host, zones };
  });
}

/**
 * A fan's value is shown bright red when the rules say it is stuck or dead.
 * A present fan reading zero counts even before the two-poll fan_dead event
 * has opened, so a stopped fan is obvious immediately. A null value means
 * the fan has not reported in this poll yet (or reported nothing), which is
 * "—", not a fault: only 0 RPM or an open fan_dead/fan_stuck event counts.
 */
export function isFanFault(sensor: Sensor): boolean {
  if (sensor.kind !== 'fan_rpm') return false;
  const rule = sensor.open_event?.rule;
  if (rule === 'fan_dead' || rule === 'fan_stuck') return true;
  return sensor.present && sensor.value === 0;
}

/** A chassis fan's average RPM, ignoring fans that have no reading yet. */
export function fanAverage(fans: readonly Sensor[]): number | null {
  const values = fans
    .filter((sensor) => sensor.kind === 'fan_rpm')
    .map((sensor) => sensor.value)
    .filter((value): value is number => value !== null && Number.isFinite(value));
  if (values.length === 0) return null;
  return values.reduce((sum, value) => sum + value, 0) / values.length;
}

/** Sensor ids plotted when a zone header is clicked (Task 9 uses this too). */
export function zoneSelectionIds(zone: Zone, hostSensors: Sensor[]): number[] {
  if (zone.kind === 'chassis') return zone.sensors.map((s) => s.id);
  if (zone.kind === 'unavailable') return [];
  const cores = zone.gpus
    .map((gpu) => gpu.core)
    .filter((s): s is Sensor => s !== null)
    .map((s) => s.id);
  const fans = hostSensors
    .filter((s) => s.host === zone.host && s.kind === 'fan_rpm' && s.present)
    .map((s) => s.id);
  return [...new Set([...cores, ...fans])];
}
