import { describe, expect, it } from 'vitest';
import type { Sensor, SensorKind, UnreachableGpu } from '../types';
import { buildZones, isFanFault, zoneSelectionIds } from '../zones';

const TS = 1_764_000_000;
let nextId = 1;

function sensor(
  partial: Partial<Sensor> & Pick<Sensor, 'host' | 'key' | 'kind' | 'label'>,
): Sensor {
  const host = partial.host;
  const gpuIndex =
    partial.gpu_index ??
    (partial.key.startsWith('gpu') ? Number(partial.key.slice(3).split('.')[0]) : null);
  return {
    id: nextId++,
    host,
    key: partial.key,
    kind: partial.kind,
    label: partial.label,
    unit:
      partial.unit ??
      (partial.kind === 'fan_rpm'
        ? 'RPM'
        : partial.kind === 'gpu_power'
          ? 'W'
          : partial.kind === 'gpu_util' || partial.kind === 'gpu_fan_pct'
            ? '%'
            : 'C'),
    gpu_index: gpuIndex,
    value: partial.value ?? null,
    ts: partial.ts ?? TS,
    bucket: partial.bucket ?? null,
    baseline: partial.baseline ?? null,
    learning: partial.learning ?? false,
    present: partial.present ?? true,
    workload: partial.workload ?? null,
    open_event: partial.open_event ?? null,
  };
}

const kinds: SensorKind[] = ['gpu_core', 'gpu_fan_pct', 'gpu_power', 'gpu_util'];

function gpu(host: string, index: number, workload: string | null, core: number): Sensor[] {
  return kinds.map((kind) => {
    const value =
      kind === 'gpu_core'
        ? core
        : kind === 'gpu_fan_pct'
          ? 45
          : kind === 'gpu_power'
            ? 402
            : 93;
    const unit =
      kind === 'gpu_core'
        ? 'C'
        : kind === 'gpu_power'
          ? 'W'
          : '%';
    return sensor({
      host,
      key: `gpu${index}.${kind === 'gpu_core' ? 'core' : kind === 'gpu_fan_pct' ? 'fan_pct' : kind === 'gpu_power' ? 'power' : 'util'}`,
      kind,
      label: kind === 'gpu_core' ? 'Core' : kind,
      unit,
      gpu_index: index,
      value,
      workload,
      bucket: 'full',
      baseline: { p05: 60, p50: 72, p95: 80 },
    });
  });
}

const gpu02Unreachable: UnreachableGpu = {
  host: 'gpu-02',
  gpu_index: 2,
  bus_id: '0000:21:00.0',
  since_ts: TS - 7200,
};

function gpu02Sensors(): Sensor[] {
  return [
    ...gpu('gpu-02', 0, 'Qwen2.5 32B', 62),
    ...gpu('gpu-02', 1, 'Qwen2.5 32B', 63),
    ...gpu('gpu-02', 3, 'Qwen2.5 32B', 61),
    ...gpu('gpu-02', 4, 'Qwen2.5 32B', 61),
    ...gpu('gpu-02', 5, 'Idle', 30),
    sensor({ host: 'gpu-02', key: 'ipmi.CPU_FAN', kind: 'fan_rpm', label: 'CPU_FAN', value: 1500, present: true, bucket: 'full' }),
    sensor({ host: 'gpu-02', key: 'ipmi.SYS_FAN1', kind: 'fan_rpm', label: 'SYS_FAN1', value: 1200, present: true, bucket: 'full' }),
    sensor({ host: 'gpu-02', key: 'ipmi.CHA_FAN3', kind: 'fan_rpm', label: 'CHA_FAN3', value: 0, present: false }),
    sensor({ host: 'gpu-02', key: 'ipmi.CPU Package Temp', kind: 'cpu_temp', label: 'CPU Package Temp', value: 52, bucket: 'full' }),
    sensor({ host: 'gpu-02', key: 'ipmi.LAN Temp', kind: 'board_temp', label: 'LAN Temp', value: 51, bucket: 'full' }),
    sensor({ host: 'gpu-02', key: 'ipmi.DIMMA1_Temp', kind: 'board_temp', label: 'DIMMA1_Temp', value: 46, bucket: 'full' }),
  ];
}

describe('buildZones', () => {
  it('builds GPU Node 2 zones in workload, unavailable, chassis order', () => {
    const groups = buildZones(gpu02Sensors(), [gpu02Unreachable]);

    expect(groups.map((g) => g.host)).toEqual(['gpu-02']);
    const zones = groups[0].zones;
    expect(zones.map((z) => z.label)).toEqual([
      'Qwen2.5 32B',
      'Idle',
      'Unavailable',
      'Chassis cooling',
    ]);
    expect(zones.map((z) => z.kind)).toEqual(['gpu', 'gpu', 'unavailable', 'chassis']);
  });

  it('groups GPUs by workload and keeps GPU index order', () => {
    const zones = buildZones(gpu02Sensors(), [gpu02Unreachable])[0].zones;
    const qwen = zones[0];
    expect(qwen.gpuIndexes).toEqual([0, 1, 3, 4]);
    expect(qwen.gpus.map((g) => g.index)).toEqual([0, 1, 3, 4]);
    expect(qwen.gpus.every((g) => g.core?.kind === 'gpu_core')).toBe(true);
    expect(zones[1].gpuIndexes).toEqual([5]);
    expect(zones[2].unreachable).toEqual([gpu02Unreachable]);
    expect(zones[2].gpuIndexes).toEqual([2]);
  });

  it('puts Llama before Qwen regardless of sensor order', () => {
    const sensors = [
      ...gpu('gpu-01', 4, 'Qwen2.5 32B', 55),
      ...gpu('gpu-01', 5, 'Qwen2.5 32B', 56),
      ...gpu('gpu-01', 0, 'Llama 3.3 70B', 71),
      ...gpu('gpu-01', 1, 'Llama 3.3 70B', 72),
    ];
    const zones = buildZones(sensors, [])[0].zones;
    expect(zones.map((z) => z.label)).toEqual(['Llama 3.3 70B', 'Qwen2.5 32B']);
    expect(zones[0].gpuIndexes).toEqual([0, 1]);
  });

  it('orders Unassigned before Idle and reports a GPU with no workload once', () => {
    const sensors = [
      ...gpu('gpu-01', 0, 'Qwen2.5 32B', 71),
      ...gpu('gpu-01', 1, null, 40),
      ...gpu('gpu-01', 2, 'Idle', 35),
    ];
    const zones = buildZones(sensors, [])[0].zones;
    expect(zones.map((z) => z.label)).toEqual([
      'Qwen2.5 32B',
      'Unassigned',
      'Idle',
    ]);
  });

  it('includes only present fans, then cpu and board temps in chassis cooling', () => {
    const sensors = [
      ...gpu02Sensors(),
      sensor({ host: 'gpu-02', key: 'ipmi.BOARD2', kind: 'board_temp', label: 'BOARD2', value: 44 }),
    ];
    const zones = buildZones(sensors, [gpu02Unreachable])[0].zones;
    const chassis = zones.find((z) => z.kind === 'chassis');
    expect(chassis).toBeDefined();
    const labels = chassis!.sensors.map((s) => s.label);
    // Fans first (alphabetical), then CPU, then board temps alphabetically.
    expect(labels).toEqual([
      'CPU_FAN',
      'SYS_FAN1',
      'CPU Package Temp',
      'BOARD2',
      'DIMMA1_Temp',
      'LAN Temp',
    ]);
    expect(labels).not.toContain('CHA_FAN3');
    expect(chassis!.sensors.filter((s) => s.kind === 'fan_rpm').every((s) => s.present)).toBe(true);
  });

  it('excludes a GPU that is both unreachable and has stale sensors', () => {
    const sensors = [
      ...gpu('gpu-02', 0, 'Qwen2.5 32B', 62),
      ...gpu('gpu-02', 2, 'Qwen2.5 32B', 60),
    ];
    const zones = buildZones(sensors, [gpu02Unreachable])[0].zones;
    expect(zones[0].gpuIndexes).toEqual([0]);
    expect(zones[1].kind).toBe('unavailable');
    expect(zones[1].gpuIndexes).toEqual([2]);
  });

  it('omits a chassis zone when a host has no present chassis sensors', () => {
    const zones = buildZones(
      [
        sensor({ host: 'gpu-02', key: 'ipmi.CHA_FAN3', kind: 'fan_rpm', label: 'CHA_FAN3', value: 0, present: false }),
      ],
      [],
    )[0].zones;
    expect(zones).toEqual([]);
  });

  it('keeps hosts separate and includes hosts known only from unreachable GPUs', () => {
    const sensors = [
      ...gpu('gpu-01', 0, 'Llama 3.3 70B', 71),
      ...gpu('gpu-02', 5, 'Idle', 30),
    ];
    const groups = buildZones(sensors, [
      { host: 'gpu-02', gpu_index: 2, bus_id: '0000:21:00.0', since_ts: TS },
      { host: 'dashboard-host', gpu_index: 0, bus_id: '0000:01:00.0', since_ts: TS },
    ]);
    expect(groups.map((g) => g.host)).toEqual(['gpu-01', 'gpu-02', 'dashboard-host']);
    expect(groups.map((g) => g.zones.map((z) => z.label))).toEqual([
      ['Llama 3.3 70B'],
      ['Idle', 'Unavailable'],
      ['Unavailable'],
    ]);
  });
});

describe('isFanFault', () => {
  it('flags fans with a stuck or dead open event', () => {
    const stuck = sensor({
      host: 'gpu-01',
      key: 'ipmi.CPU_OPT',
      kind: 'fan_rpm',
      label: 'CPU_OPT',
      value: 620,
      present: true,
      open_event: { id: 4, rule: 'fan_stuck', severity: 'warning' },
    });
    const dead = sensor({
      host: 'gpu-01',
      key: 'ipmi.M.2_FAN',
      kind: 'fan_rpm',
      label: 'M.2_FAN',
      value: 0,
      present: true,
      open_event: { id: 5, rule: 'fan_dead', severity: 'critical' },
    });
    expect(isFanFault(stuck)).toBe(true);
    expect(isFanFault(dead)).toBe(true);
  });

  it('flags a present fan reading zero even without an event', () => {
    const stopped = sensor({
      host: 'gpu-01',
      key: 'ipmi.CPU_FAN',
      kind: 'fan_rpm',
      label: 'CPU_FAN',
      value: 0,
      present: true,
    });
    expect(isFanFault(stopped)).toBe(true);
  });

  it('does not flag a present fan whose value has not arrived (null)', () => {
    const notReported = sensor({
      host: 'gpu-01',
      key: 'ipmi.CPU_FAN',
      kind: 'fan_rpm',
      label: 'CPU_FAN',
      value: null,
      present: true,
    });
    expect(isFanFault(notReported)).toBe(false);
  });

  it('still flags a null-value fan with an open fan_stuck event', () => {
    const stuckNoValue = sensor({
      host: 'gpu-01',
      key: 'ipmi.CPU_OPT',
      kind: 'fan_rpm',
      label: 'CPU_OPT',
      value: null,
      present: true,
      open_event: { id: 7, rule: 'fan_stuck', severity: 'warning' },
    });
    expect(isFanFault(stuckNoValue)).toBe(true);
  });

  it('does not flag a healthy fan or a fan-high event', () => {
    const healthy = sensor({
      host: 'gpu-01',
      key: 'ipmi.CPU_FAN',
      kind: 'fan_rpm',
      label: 'CPU_FAN',
      value: 2300,
      present: true,
      open_event: { id: 6, rule: 'fan_high_vs_normal', severity: 'info' },
    });
    expect(isFanFault(healthy)).toBe(false);
  });
});

describe('zoneSelectionIds', () => {
  it('selects the zone GPU cores plus every present host fan for a GPU zone', () => {
    const sensors = gpu02Sensors();
    const zones = buildZones(sensors, [gpu02Unreachable])[0].zones;
    const ids = zoneSelectionIds(zones[0], sensors);
    const expectedCores = sensors
      .filter((s) => s.kind === 'gpu_core' && [0, 1, 3, 4].includes(s.gpu_index!))
      .map((s) => s.id);
    const expectedFans = sensors
      .filter((s) => s.kind === 'fan_rpm' && s.present)
      .map((s) => s.id);
    expect(ids).toEqual([...expectedCores, ...expectedFans]);
  });

  it('selects every sensor in a chassis zone', () => {
    const sensors = gpu02Sensors();
    const zones = buildZones(sensors, [gpu02Unreachable])[0].zones;
    const chassis = zones.find((z) => z.kind === 'chassis')!;
    expect(zoneSelectionIds(chassis, sensors)).toEqual(chassis.sensors.map((s) => s.id));
  });
});
