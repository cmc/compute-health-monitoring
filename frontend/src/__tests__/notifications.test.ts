import { describe, expect, it } from 'vitest';
import type { ThermalEvent } from '../types';
import {
  capToastItems,
  LAST_SEEN_KEY,
  MAX_STORED_TOASTS,
  maxEventId,
  nextLastSeen,
  openEventCount,
  pickToastEvents,
  readLastSeen,
  writeLastSeen,
  type StorageLike,
} from '../notifications';

const TS = 1_764_000_000;

function event(partial: Partial<ThermalEvent> & Pick<ThermalEvent, 'id' | 'severity'>): ThermalEvent {
  return {
    host: 'gpu-01',
    sensor_id: null,
    rule: 'gpu_abs_warn',
    message: 'message',
    start_ts: TS - 600,
    end_ts: null,
    last_value: null,
    acked_at: null,
    ...partial,
  };
}

function memory(initial: Record<string, string> = {}): StorageLike & { dump(): Record<string, string> } {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (key) => map.get(key) ?? null,
    setItem: (key, value) => {
      map.set(key, value);
    },
    dump: () => Object.fromEntries(map.entries()),
  };
}

describe('readLastSeen / writeLastSeen', () => {
  it('uses the exact lastSeenEventId key', () => {
    expect(LAST_SEEN_KEY).toBe('lastSeenEventId');
    const storage = memory();
    writeLastSeen(42, storage);
    expect(storage.dump()).toEqual({ lastSeenEventId: '42' });
  });

  it('reads a stored integer', () => {
    expect(readLastSeen(memory({ lastSeenEventId: '17' }))).toBe(17);
  });

  it('falls back to zero for missing or broken values', () => {
    expect(readLastSeen(memory())).toBe(0);
    expect(readLastSeen(memory({ lastSeenEventId: 'nope' }))).toBe(0);
    expect(readLastSeen(memory({ lastSeenEventId: '-4' }))).toBe(0);
  });
});

describe('pickToastEvents', () => {
  const events = [
    event({ id: 3, severity: 'warning' }),
    event({ id: 1, severity: 'critical' }),
    event({ id: 2, severity: 'info' }),
    event({ id: 4, severity: 'warning', acked_at: TS - 60 }),
    event({ id: 5, severity: 'warning', end_ts: TS - 120 }),
    event({ id: 6, severity: 'critical' }),
  ];

  it('returns unacknowledged open events of any severity newer than lastSeen', () => {
    expect(pickToastEvents(events, 0).map((entry) => entry.id)).toEqual([1, 2, 3, 6]);
    expect(pickToastEvents(events, 3).map((entry) => entry.id)).toEqual([6]);
  });

  it('never repeats an event once lastSeen has moved past every event', () => {
    expect(pickToastEvents(events, 6)).toEqual([]);
  });

  it('does not mutate the input', () => {
    const copy = events.slice();
    pickToastEvents(events, 0);
    expect(events).toEqual(copy);
  });
});

describe('nextLastSeen / maxEventId', () => {
  it('tracks the highest event id, including info and closed events', () => {
    const events = [
      event({ id: 2, severity: 'info' }),
      event({ id: 9, severity: 'warning', end_ts: TS - 1 }),
      event({ id: 5, severity: 'critical' }),
    ];
    expect(maxEventId(events)).toBe(9);
    expect(nextLastSeen(events, 4)).toBe(9);
  });

  it('never moves backwards', () => {
    expect(nextLastSeen([event({ id: 2, severity: 'warning' })], 7)).toBe(7);
    expect(maxEventId([])).toBe(0);
  });
});

describe('openEventCount', () => {
  it('counts open events only', () => {
    const events = [
      event({ id: 1, severity: 'warning', end_ts: null }),
      event({ id: 2, severity: 'warning', end_ts: TS - 5 }),
      event({ id: 3, severity: 'info', end_ts: null }),
    ];
    expect(openEventCount(events)).toBe(2);
  });
});

describe('capToastItems', () => {
  const warnings = (count: number, start = 1) =>
    Array.from({ length: count }, (_, index) =>
      event({ id: start + index, severity: 'warning' }),
    );

  it('caps an oldest-first list by dropping the oldest warnings first', () => {
    const capped = capToastItems(warnings(22));
    expect(MAX_STORED_TOASTS).toBe(20);
    expect(capped).toHaveLength(20);
    expect(capped.map((entry) => entry.id)).toEqual(
      Array.from({ length: 20 }, (_, index) => index + 3),
    );
  });

  it('keeps criticals while warnings remain to evict', () => {
    const items = [
      event({ id: 1, severity: 'warning' }),
      event({ id: 2, severity: 'critical' }),
      ...warnings(19, 3),
      event({ id: 22, severity: 'critical' }),
    ];
    const capped = capToastItems(items);
    expect(capped).toHaveLength(20);
    expect(capped.map((entry) => entry.id)).toContain(2);
    expect(capped.map((entry) => entry.id)).toContain(22);
    expect(capped.map((entry) => entry.id)).not.toContain(1);
  });
});
