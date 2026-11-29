import { describe, expect, it } from 'vitest';
import type {
  Sensor,
  SensorKind,
  ThermalEvent,
  UnreachableGpu,
} from '../types';
import {
  applyZoneSelection,
  buildUrlSearch,
  defaultSelectionIds,
  eventWindow,
  parseUrlState,
  rangeForWindow,
  selectionForEvent,
  toggleSensor,
} from '../selection';

const TS = 1_764_000_000;
let nextId = 1;

function sensor(
  partial: Partial<Sensor> & Pick<Sensor, 'host' | 'key' | 'kind' | 'label'>,
): Sensor {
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
    bucket: partial.bucket ?? null,
    baseline: partial.baseline ?? null,
    learning: partial.learning ?? false,
    present: partial.present ?? true,
    workload: partial.workload ?? null,
    open_event: partial.open_event ?? null,
  };
}

function core(host: string, index: number, value = 70): Sensor {
  return sensor({
    host,
    key: `gpu${index}.core`,
    kind: 'gpu_core',
    label: 'Core',
    value,
    workload: 'Llama 3.3 70B',
  });
}

function fan(host: string, key: string, present = true): Sensor {
  return sensor({ host, key, kind: 'fan_rpm', label: key.replace('ipmi.', ''), present });
}

function event(partial: Partial<ThermalEvent> & Pick<ThermalEvent, 'id' | 'host'>): ThermalEvent {
  return {
    sensor_id: null,
    rule: 'gpu_abs_warn',
    severity: 'warning',
    message: 'message',
    start_ts: TS - 600,
    end_ts: null,
    last_value: null,
    acked_at: null,
    ...partial,
  };
}

describe('toggleSensor', () => {
  it('adds a sensor id once and removes it on the next click', () => {
    expect(toggleSensor([], 4)).toEqual([4]);
    expect(toggleSensor([2, 4], 7)).toEqual([2, 4, 7]);
    expect(toggleSensor([2, 4, 7], 4)).toEqual([2, 7]);
    expect(toggleSensor([4], 4)).toEqual([]);
  });

  it('does not mutate the input', () => {
    const selected = [1, 2];
    toggleSensor(selected, 3);
    expect(selected).toEqual([1, 2]);
  });
});

describe('applyZoneSelection', () => {
  it('sets the selection to the zone sensors', () => {
    expect(applyZoneSelection([1, 2], [5, 6, 7])).toEqual([5, 6, 7]);
  });

  it('clears the selection when the same zone is clicked again', () => {
    expect(applyZoneSelection([5, 6, 7], [7, 5, 6])).toEqual([]);
  });

  it('handles an empty zone without crashing', () => {
    expect(applyZoneSelection([1], [])).toEqual([]);
  });
});

describe('defaultSelectionIds', () => {
  it('selects every GPU core and every present fan for both hosts', () => {
    const rivCore0 = core('gpu-01', 0);
    const rivCore1 = core('gpu-01', 1);
    const rivFan = fan('gpu-01', 'ipmi.CPU_FAN');
    const rivAbsent = fan('gpu-01', 'ipmi.CHA_FAN1', false);
    const isCore = core('gpu-02', 0);
    const isFan = fan('gpu-02', 'ipmi.CPU_FAN');
    const sensors = [rivCore0, rivCore1, rivFan, rivAbsent, isCore, isFan];

    expect(defaultSelectionIds(sensors, 'both')).toEqual([
      rivCore0.id,
      rivCore1.id,
      rivFan.id,
      isCore.id,
      isFan.id,
    ]);
  });

  it('filters by the visible host view', () => {
    const rivCore = core('gpu-01', 0);
    const rivFan = fan('gpu-01', 'ipmi.CPU_FAN');
    const isCore = core('gpu-02', 0);
    const sensors = [rivCore, rivFan, isCore];

    expect(defaultSelectionIds(sensors, 'gpu-01')).toEqual([rivCore.id, rivFan.id]);
    expect(defaultSelectionIds(sensors, 'gpu-02')).toEqual([isCore.id]);
  });

  it('keeps a present fan whose value has not arrived yet', () => {
    const pending = fan('gpu-01', 'ipmi.CPU_FAN');
    pending.value = null;
    expect(defaultSelectionIds([pending], 'both')).toEqual([pending.id]);
  });

  it('excludes cores of unreachable GPUs', () => {
    const rivCore0 = core('gpu-01', 0);
    const rivCore1 = core('gpu-01', 1);
    const gone: UnreachableGpu = {
      host: 'gpu-01',
      gpu_index: 1,
      bus_id: '0000:21:00.0',
      since_ts: TS,
    };

    expect(defaultSelectionIds([rivCore0, rivCore1], 'both', [gone])).toEqual([rivCore0.id]);
  });

  it('selects nothing when no sensors have arrived', () => {
    expect(defaultSelectionIds([], 'both')).toEqual([]);
  });
});

describe('parseUrlState', () => {
  it('defaults to both hosts, 72h, Celsius and no event', () => {
    expect(parseUrlState('')).toEqual({ view: 'both', range: '72h', unit: 'C', event: null });
    expect(parseUrlState('?mock=1')).toEqual({ view: 'both', range: '72h', unit: 'C', event: null });
  });

  it('reads a host view, range, unit and event id', () => {
    expect(parseUrlState('?view=gpu-02&range=7d&unit=F&event=42&mock=1')).toEqual({
      view: 'gpu-02',
      range: '7d',
      unit: 'F',
      event: 42,
    });
  });

  it('falls back for unknown or malformed values', () => {
    expect(parseUrlState('?view=dashboard-host&range=30d&unit=K&event=abc')).toEqual({
      view: 'dashboard-host',
      range: '72h',
      unit: 'C',
      event: null,
    });
    expect(parseUrlState('?event=0')).toMatchObject({ event: null });
    expect(parseUrlState('?event=-3')).toMatchObject({ event: null });
    expect(parseUrlState('?event=3.5')).toMatchObject({ event: null });
  });

  it('accepts a search string without the question mark', () => {
    expect(parseUrlState('view=gpu-01&range=24h').view).toBe('gpu-01');
    expect(parseUrlState('view=gpu-01&range=24h').range).toBe('24h');
  });
});

describe('buildUrlSearch', () => {
  it('keeps unrelated parameters such as mock=1', () => {
    const search = buildUrlSearch('?mock=1&view=both', { view: 'gpu-02', range: '7d' });
    const params = new URLSearchParams(search);
    expect(params.get('mock')).toBe('1');
    expect(params.get('view')).toBe('gpu-02');
    expect(params.get('range')).toBe('7d');
  });

  it('adds, replaces and removes the event parameter', () => {
    expect(new URLSearchParams(buildUrlSearch('?event=3', { event: 9 })).get('event')).toBe('9');
    expect(new URLSearchParams(buildUrlSearch('?event=3', { event: null })).has('event')).toBe(false);
  });

  it('writes the unit only when given', () => {
    const search = buildUrlSearch('?mock=1', { unit: 'F' });
    expect(new URLSearchParams(search).get('unit')).toBe('F');
    expect(new URLSearchParams(search).get('mock')).toBe('1');
  });

  it('returns a search string with a leading question mark', () => {
    expect(buildUrlSearch('', { view: 'both' }).startsWith('?')).toBe(true);
  });
});

describe('rangeForWindow', () => {
  const now = 1_000_000;

  it('picks the smallest range that covers the window', () => {
    expect(rangeForWindow(now - 1_800, now, now)).toBe('1h');
    expect(rangeForWindow(now - 3 * 3_600, now, now)).toBe('6h');
    expect(rangeForWindow(now - 20 * 3_600, now, now)).toBe('24h');
    expect(rangeForWindow(now - 100 * 3_600, now, now)).toBe('7d');
  });

  it('caps at 7d and handles a future window', () => {
    expect(rangeForWindow(now - 200 * 3_600, now, now)).toBe('7d');
    expect(rangeForWindow(now + 60, now + 120, now)).toBe('1h');
  });
});

describe('selectionForEvent', () => {
  const sensors = [
    core('gpu-01', 0),
    core('gpu-01', 1),
    fan('gpu-01', 'ipmi.CPU_FAN'),
    fan('gpu-01', 'ipmi.CHA_FAN1', false),
    core('gpu-02', 0),
  ];

  it('selects only the event sensor when it has one', () => {
    const target = event({ id: 7, host: 'gpu-01', sensor_id: sensors[1].id });
    expect(selectionForEvent(target, sensors)).toEqual([sensors[1].id]);
  });

  it('falls back to the host cores and present fans for a host event', () => {
    const target = event({ id: 8, host: 'gpu-01', sensor_id: null, rule: 'host_stale' });
    expect(selectionForEvent(target, sensors)).toEqual([
      sensors[0].id,
      sensors[1].id,
      sensors[2].id,
    ]);
  });

  it('returns nothing for an event whose sensor and host are unknown', () => {
    const target = event({ id: 9, host: 'dashboard-host', sensor_id: 9999 });
    expect(selectionForEvent(target, sensors)).toEqual([]);
  });
});

describe('eventWindow', () => {
  it('uses the open window for an ongoing event', () => {
    const open = event({ id: 1, host: 'gpu-01', start_ts: TS - 3_600, end_ts: null });
    expect(eventWindow(open, TS)).toEqual({ from: TS - 3_600, to: TS });
  });

  it('uses the end for a closed event', () => {
    const closed = event({
      id: 2,
      host: 'gpu-01',
      start_ts: TS - 7_200,
      end_ts: TS - 3_600,
    });
    expect(eventWindow(closed, TS)).toEqual({ from: TS - 7_200, to: TS - 3_600 });
  });

  it('widens a very short event to a readable minimum span', () => {
    const blink = event({ id: 3, host: 'gpu-01', start_ts: TS - 60, end_ts: TS - 30 });
    const window = eventWindow(blink, TS, 900);
    expect(window.to - window.from).toBeGreaterThanOrEqual(900);
    expect(window.from).toBeLessThanOrEqual(TS - 60);
    expect(window.to).toBeGreaterThanOrEqual(TS - 30);
  });

  it('never returns a negative start', () => {
    const ancient = event({ id: 4, host: 'gpu-01', start_ts: 10, end_ts: 20 });
    expect(eventWindow(ancient, TS, 900).from).toBe(0);
  });
});

// Keep the SensorKind import exercised so the fixture stays honest about the
// contract's enum (a typo in a test key would otherwise compile silently).
describe('sensor kinds', () => {
  it('covers the eight contract kinds', () => {
    const kinds: SensorKind[] = [
      'gpu_core',
      'gpu_memjct',
      'gpu_fan_pct',
      'gpu_power',
      'gpu_util',
      'fan_rpm',
      'cpu_temp',
      'board_temp',
    ];
    expect(kinds).toHaveLength(8);
  });
});
