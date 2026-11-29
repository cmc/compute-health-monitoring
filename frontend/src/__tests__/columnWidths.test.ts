// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from 'vitest';
import {
  DEFAULT_GPU_COLUMN_WIDTHS,
  MIN_COLUMN_WIDTH,
  gpuColumnWidths,
  resetGpuColumnWidths,
  resizeColumnWidths,
  setGpuColumnWidths,
} from '../columnWidths';

const STORAGE_KEY = 'thermal.gpu-columns.v1';
const DEFAULT = DEFAULT_GPU_COLUMN_WIDTHS;
const sum = (values: readonly number[]) => values.reduce((total, value) => total + value, 0);

describe('GPU table column widths', () => {
  beforeEach(() => {
    localStorage.clear();
    resetGpuColumnWidths();
  });

  it('starts from the approved 13-column layout', () => {
    expect(DEFAULT).toHaveLength(13);
    expect(sum(DEFAULT)).toBeCloseTo(1, 6);
    expect(gpuColumnWidths()).toEqual([...DEFAULT]);
  });

  it('widens the dragged column and takes the space from the others', () => {
    const next = resizeColumnWidths(DEFAULT, 1, 0.05);
    expect(next[1]).toBeCloseTo(DEFAULT[1] + 0.05, 5);
    expect(next[0]).toBeLessThan(DEFAULT[0]);
    expect(next[2]).toBeLessThan(DEFAULT[2]);
    expect(sum(next)).toBeCloseTo(1, 5);
  });

  it('shrinks the dragged column and gives the space to the others', () => {
    const next = resizeColumnWidths(DEFAULT, 7, -0.04);
    expect(next[7]).toBeCloseTo(DEFAULT[7] - 0.04, 5);
    expect(next[8]).toBeGreaterThan(DEFAULT[8]);
    expect(sum(next)).toBeCloseTo(1, 5);
  });

  it('never pushes a column below the minimum, even on a big drag', () => {
    const next = resizeColumnWidths(DEFAULT, 1, -0.5);
    expect(next[1]).toBeCloseTo(MIN_COLUMN_WIDTH, 5);
    for (const width of next) expect(width).toBeGreaterThanOrEqual(MIN_COLUMN_WIDTH - 1e-9);
    expect(sum(next)).toBeCloseTo(1, 5);
  });

  it('leaves the widths alone for a zero or non-finite delta', () => {
    expect(resizeColumnWidths(DEFAULT, 3, 0)).toEqual([...DEFAULT]);
    expect(resizeColumnWidths(DEFAULT, 3, Number.NaN)).toEqual([...DEFAULT]);
  });

  it('keeps the widths in localStorage and restores the defaults on reset', () => {
    setGpuColumnWidths(resizeColumnWidths(DEFAULT, 0, 0.03));
    expect(JSON.parse(localStorage.getItem(STORAGE_KEY) ?? 'null')).toEqual(
      gpuColumnWidths(),
    );
    resetGpuColumnWidths();
    expect(gpuColumnWidths()).toEqual([...DEFAULT]);
    expect(JSON.parse(localStorage.getItem(STORAGE_KEY) ?? 'null')).toEqual([...DEFAULT]);
  });
});
