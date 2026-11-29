import type { ThermalEvent } from './types';

/** The spec-pinned localStorage key; changing it would re-toast old events. */
export const LAST_SEEN_KEY = 'lastSeenEventId';

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

function defaultStorage(): StorageLike | null {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    // Safari private mode can throw on access.
    return null;
  }
}

export function readLastSeen(storage: StorageLike | null = defaultStorage()): number {
  if (!storage) return 0;
  const raw = storage.getItem(LAST_SEEN_KEY);
  if (raw === null || !/^\d+$/.test(raw)) return 0;
  const value = Number(raw);
  return Number.isSafeInteger(value) && value > 0 ? value : 0;
}

export function writeLastSeen(id: number, storage: StorageLike | null = defaultStorage()): void {
  if (!storage) return;
  try {
    storage.setItem(LAST_SEEN_KEY, String(Math.max(0, Math.floor(id))));
  } catch {
    // A full or blocked localStorage must never break the dashboard.
  }
}

/**
 * Events that become a toast on load: open, unacknowledged events the page has
 * not seen yet, of any severity. Critical ones stay, the rest fade.
 */
export function pickToastEvents(events: readonly ThermalEvent[], lastSeenId: number): ThermalEvent[] {
  return events
    .filter(
      (event) => event.id > lastSeenId && event.end_ts === null && event.acked_at === null,
    )
    .slice()
    .sort((a, b) => a.id - b.id);
}

export function maxEventId(events: readonly ThermalEvent[]): number {
  return events.reduce((max, event) => (event.id > max ? event.id : max), 0);
}

/** Never move the bookmark backwards when an older page of events arrives. */
export function nextLastSeen(events: readonly ThermalEvent[], current: number): number {
  return Math.max(current, maxEventId(events));
}

/** Bell count: every event still open, acknowledged or not. */
export function openEventCount(events: readonly ThermalEvent[]): number {
  return events.filter((event) => event.end_ts === null).length;
}

/** Oldest-first toast list cap; criticals are protected while warnings remain. */
export const MAX_STORED_TOASTS = 20;

/**
 * Trim an oldest-first toast list. Old non-critical entries go first; a
 * critical toast is only evicted when the list is all critical.
 */
export function capToastItems<T extends { severity: ThermalEvent['severity'] }>(
  items: readonly T[],
  max = MAX_STORED_TOASTS,
): T[] {
  if (items.length <= max) return items.slice();
  const capped = items.slice();
  for (let index = 0; capped.length > max && index < capped.length; ) {
    if (capped[index].severity !== 'critical') capped.splice(index, 1);
    else index += 1;
  }
  while (capped.length > max) capped.shift();
  return capped;
}
