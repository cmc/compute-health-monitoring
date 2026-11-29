import { useSyncExternalStore } from 'react';

/**
 * GPU table column widths, as fractions of the table width, in the 13-column
 * order of GpuTable. Every server panel shares them so the hosts line up, and
 * they survive a reload in localStorage.
 */
export const DEFAULT_GPU_COLUMN_WIDTHS: readonly number[] = [
  0.045, 0.095, 0.06, 0.07, 0.06, 0.105, 0.1, 0.12, 0.11, 0.09, 0.045, 0.03, 0.07,
];

const STORAGE_KEY = 'thermal.gpu-columns.v1';

/** Below this a header is unreadable, so a drag stops there. */
export const MIN_COLUMN_WIDTH = 0.025;

function isWidths(value: unknown): value is number[] {
  return (
    Array.isArray(value) &&
    value.length === DEFAULT_GPU_COLUMN_WIDTHS.length &&
    value.every((entry) => typeof entry === 'number' && Number.isFinite(entry) && entry > 0)
  );
}

function normalise(widths: number[]): number[] {
  const total = widths.reduce((sum, width) => sum + width, 0);
  return total === 1 ? widths : widths.map((width) => width / total);
}

function read(): number[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === null) return [...DEFAULT_GPU_COLUMN_WIDTHS];
    const parsed: unknown = JSON.parse(raw);
    return isWidths(parsed) ? normalise(parsed) : [...DEFAULT_GPU_COLUMN_WIDTHS];
  } catch {
    return [...DEFAULT_GPU_COLUMN_WIDTHS];
  }
}

let currentWidths: number[] = read();
const listeners = new Set<() => void>();

function emit(): void {
  for (const listener of listeners) listener();
}

/**
 * Move one column by `delta` (a fraction of the table width) and take the
 * difference from — or give it to — the others in proportion to their width,
 * so the row keeps filling the table exactly.
 */
export function resizeColumnWidths(
  widths: readonly number[],
  index: number,
  delta: number,
): number[] {
  if (index < 0 || index >= widths.length) return [...widths];
  if (!Number.isFinite(delta) || delta === 0) return [...widths];

  const next = [...widths];
  const max = 1 - MIN_COLUMN_WIDTH * (next.length - 1);
  const target = Math.min(max, Math.max(MIN_COLUMN_WIDTH, next[index] + delta));
  const taking = target > next[index];
  let need = Math.abs(target - next[index]);
  next[index] = target;

  const others = next.map((_, position) => position).filter((position) => position !== index);
  // Each pass moves its share; a pass clipped at the minimum leaves a
  // remainder that the next pass spreads over the columns still able to give.
  for (let pass = 0; pass < 10 && need > 1e-6; pass += 1) {
    const eligible = taking
      ? others.filter((position) => next[position] > MIN_COLUMN_WIDTH)
      : others;
    const total = eligible.reduce((sum, position) => sum + next[position], 0);
    if (eligible.length === 0 || total <= 0) break;
    let moved = 0;
    for (const position of eligible) {
      let share = need * (next[position] / total);
      if (taking) share = Math.min(share, next[position] - MIN_COLUMN_WIDTH);
      next[position] += taking ? -share : share;
      moved += share;
    }
    if (moved <= 0) break;
    need -= moved;
  }

  return normalise(next);
}

export function gpuColumnWidths(): readonly number[] {
  return currentWidths;
}

export function setGpuColumnWidths(widths: readonly number[]): void {
  currentWidths = [...widths];
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(currentWidths));
  } catch {
    // Private mode or a full quota: the widths still apply for this visit.
  }
  emit();
}

export function resetGpuColumnWidths(): void {
  setGpuColumnWidths(DEFAULT_GPU_COLUMN_WIDTHS);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useGpuColumnWidths(): readonly number[] {
  return useSyncExternalStore(subscribe, gpuColumnWidths, gpuColumnWidths);
}
