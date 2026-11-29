import { describe, expect, it } from 'vitest';
import type { Sensor, WorkloadInterval } from '../types';
import {
  axisForSensor,
  axisPointerTimeLabel,
  buildLanes,
  chartLabel,
  displayValue,
  formatAxisTime,
  seriesColor,
  zoomPercents,
} from '../chart';

const TS = 1_764_000_000;
let nextId = 1;

function sensor(partial: Partial<Sensor> & Pick<Sensor, 'host' | 'key' | 'kind' | 'label'>): Sensor {
  const gpuIndex =
    partial.gpu_index ??
    (partial.key.startsWith('gpu') ? Number(partial.key.slice(3).split('.')[0]) : null);
  return {
    id: nextId++,
    host: partial.host,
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
    value: partial.value ?? 60,
    ts: partial.ts ?? TS,
    bucket: null,
    baseline: null,
    learning: false,
    present: partial.present ?? true,
    workload: partial.workload ?? null,
    open_event: null,
  };
}

function workload(
  host: string,
  gpuIndex: number,
  label: string,
  start: number,
  end: number | null,
): WorkloadInterval {
  return { host, gpu_index: gpuIndex, label, start_ts: start, end_ts: end };
}

describe('buildLanes', () => {
  const intervals: WorkloadInterval[] = [
    workload('gpu-01', 0, 'Llama 3.3 70B', TS - 10_800, null),
    workload('gpu-01', 1, 'Llama 3.3 70B', TS - 10_800, null),
    workload('gpu-01', 0, 'Llama 3.3 70B', TS - 70_000, TS - 60_000),
    workload('gpu-01', 4, 'Qwen2.5 32B', TS - 14_400, null),
    workload('gpu-02', 0, 'Qwen2.5 32B', TS - 7_200, null),
    workload('gpu-02', 5, 'Idle', TS - 21_600, null),
    workload('gpu-01', 2, 'Unassigned', TS - 50_000, null),
  ];

  it('groups intervals per host and workload, in the requested order', () => {
    const lanes = buildLanes(intervals, 'both');
    expect(lanes.map((lane) => lane.caption)).toEqual(['G1 · LL', 'G1 · QW', 'G2 · QW']);
    expect(lanes[0].host).toBe('gpu-01');
    expect(lanes[0].label).toBe('Llama 3.3 70B');
  });

  it('keeps every distinct interval of a lane in time order', () => {
    const lanes = buildLanes(intervals, 'both');
    expect(lanes[0].intervals).toEqual([
      { from: TS - 70_000, to: TS - 60_000 },
      { from: TS - 10_800, to: null },
    ]);
  });

  it('filters lanes to the visible host', () => {
    expect(buildLanes(intervals, 'gpu-01').map((lane) => lane.caption)).toEqual([
      'G1 · LL',
      'G1 · QW',
    ]);
    expect(buildLanes(intervals, 'gpu-02').map((lane) => lane.caption)).toEqual(['G2 · QW']);
  });

  it('omits idle and unassigned lanes', () => {
    const lanes = buildLanes(intervals, 'both');
    expect(lanes.some((lane) => /idle|unassigned/i.test(lane.label))).toBe(false);
  });

  it('returns no lanes for no workloads', () => {
    expect(buildLanes([], 'both')).toEqual([]);
  });
});

describe('chart metadata', () => {
  it('maps sensor kinds to the chart axes', () => {
    const core = sensor({ host: 'gpu-01', key: 'gpu0.core', kind: 'gpu_core', label: 'Core' });
    const mem = sensor({ host: 'gpu-01', key: 'gpu0.memjct', kind: 'gpu_memjct', label: 'Memory' });
    const cpu = sensor({ host: 'gpu-01', key: 'ipmi.CPU Package Temp', kind: 'cpu_temp', label: 'CPU Package Temp' });
    const board = sensor({ host: 'gpu-01', key: 'ipmi.DIMMA1_Temp', kind: 'board_temp', label: 'DIMMA1_Temp' });
    const fan = sensor({ host: 'gpu-01', key: 'ipmi.CPU_FAN', kind: 'fan_rpm', label: 'CPU_FAN' });
    const blower = sensor({ host: 'gpu-01', key: 'gpu0.fan_pct', kind: 'gpu_fan_pct', label: 'Blower' });
    const power = sensor({ host: 'gpu-01', key: 'gpu0.power', kind: 'gpu_power', label: 'Power' });
    const util = sensor({ host: 'gpu-01', key: 'gpu0.util', kind: 'gpu_util', label: 'Util' });

    expect(axisForSensor(core)).toBe('temp');
    expect(axisForSensor(mem)).toBe('temp');
    expect(axisForSensor(cpu)).toBe('temp');
    expect(axisForSensor(board)).toBe('temp');
    expect(axisForSensor(fan)).toBe('rpm');
    expect(axisForSensor(blower)).toBe('other');
    expect(axisForSensor(power)).toBe('other');
    expect(axisForSensor(util)).toBe('other');
  });

  it('labels a chip with the host and the sensor', () => {
    expect(
      chartLabel(sensor({ host: 'gpu-01', key: 'gpu4.core', kind: 'gpu_core', label: 'Core' })),
    ).toBe('G1 GPU4 core');
    expect(
      chartLabel(sensor({ host: 'gpu-02', key: 'gpu0.core', kind: 'gpu_core', label: 'Core' })),
    ).toBe('G2 GPU0 core');
    expect(
      chartLabel(sensor({ host: 'gpu-01', key: 'ipmi.CPU_FAN', kind: 'fan_rpm', label: 'CPU_FAN' })),
    ).toBe('G1 CPU_FAN');
    expect(
      chartLabel(sensor({ host: 'gpu-01', key: 'ipmi.DIMMA1_Temp', kind: 'board_temp', label: 'DIMMA1_Temp' })),
    ).toBe('G1 DIMMA1');
  });

  it('gives a sensor a stable colour', () => {
    const a = sensor({ host: 'gpu-01', key: 'gpu0.core', kind: 'gpu_core', label: 'Core' });
    const b = sensor({ host: 'gpu-01', key: 'ipmi.CPU_FAN', kind: 'fan_rpm', label: 'CPU_FAN' });
    expect(seriesColor(a)).toBe(seriesColor(a));
    expect(seriesColor(a)).toMatch(/^#[0-9a-f]{6}$/i);
    expect(seriesColor(a)).not.toBe(seriesColor(b));
  });

  it('converts temperatures for the Fahrenheit axis and leaves other units alone', () => {
    expect(displayValue(80, 'C')).toBe(80);
    expect(displayValue(80, 'F')).toBe(176);
    const fan = sensor({ host: 'gpu-01', key: 'ipmi.CPU_FAN', kind: 'fan_rpm', label: 'CPU_FAN' });
    expect(displayValue(2_400, 'F', fan)).toBe(2_400);
  });

  it('formats an axis tick as weekday and HH:mm', () => {
    expect(formatAxisTime(new Date(2026, 10, 23, 14, 5).getTime())).toBe('Mon 14:05');
    expect(formatAxisTime(new Date(2026, 10, 23, 9, 0).getTime())).toBe('Mon 09:00');
  });

  it('reads the ECharts 6 axisPointer params object, not a raw number', () => {
    const ts = new Date(2026, 10, 23, 14, 5).getTime();
    expect(
      axisPointerTimeLabel({ value: ts, axisDimension: 'x', axisIndex: 1, seriesData: [] }),
    ).toBe('Mon 14:05');
    expect(axisPointerTimeLabel(ts)).toBe('Mon 14:05');
    expect(axisPointerTimeLabel({ value: undefined })).toBe('');
    expect(axisPointerTimeLabel(null)).toBe('');
  });
});

describe('zoomPercents', () => {
  it('maps a window onto the data-zoom percentages', () => {
    expect(zoomPercents(250, 750, 0, 1_000)).toEqual({ start: 25, end: 75 });
  });

  it('clamps a window that sticks out of the chart', () => {
    expect(zoomPercents(-100, 200, 0, 1_000)).toEqual({ start: 0, end: 20 });
    expect(zoomPercents(900, 1_200, 0, 1_000)).toEqual({ start: 90, end: 100 });
  });

  it('shows everything when the base window is empty or inverted', () => {
    expect(zoomPercents(10, 20, 0, 0)).toEqual({ start: 0, end: 100 });
    expect(zoomPercents(10, 20, 100, 50)).toEqual({ start: 0, end: 100 });
  });

  it('keeps a tiny window at least one percent wide', () => {
    const { start, end } = zoomPercents(500, 501, 0, 1_000);
    expect(end - start).toBeGreaterThanOrEqual(1);
  });
});
