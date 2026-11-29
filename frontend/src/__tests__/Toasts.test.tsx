// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ThermalEvent } from '../types';
import { computeToastPlacement, Toasts } from '../components/Toasts';

const TS = 1_764_000_000;

function event(
  id: number,
  severity: ThermalEvent['severity'],
  partial: Partial<ThermalEvent> = {},
): ThermalEvent {
  return {
    id,
    host: 'gpu-01',
    sensor_id: null,
    rule: 'gpu_abs_warn',
    severity,
    message: `event ${id}`,
    start_ts: TS - 600,
    end_ts: null,
    last_value: null,
    acked_at: null,
    ...partial,
  };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
});

async function show(events: ThermalEvent[]) {
  await act(async () => {
    root.render(<Toasts events={events} now={TS} onShow={() => {}} />);
  });
}

async function click(selector: string) {
  const button = container.querySelector<HTMLButtonElement>(selector);
  expect(button).not.toBeNull();
  await act(async () => {
    button!.click();
  });
}

describe('Toasts', () => {
  it('stacks at most five and offers the rest behind +N more', async () => {
    const events = Array.from({ length: 7 }, (_, index) =>
      event(index + 1, index === 0 ? 'critical' : 'warning'),
    );
    await show(events);

    expect(container.querySelectorAll('.toast')).toHaveLength(5);
    expect(container.querySelector('.toast-more')?.textContent).toBe('+2 more');
  });

  it('caps the stored stack at 20 and can collapse and dismiss all', async () => {
    const events = Array.from({ length: 22 }, (_, index) =>
      event(index + 1, 'warning'),
    );
    await show(events);

    expect(container.querySelectorAll('.toast')).toHaveLength(5);
    expect(container.querySelector('.toast-more')?.textContent).toBe('+15 more');

    await click('.toast-more');
    expect(container.querySelectorAll('.toast')).toHaveLength(20);
    expect(container.querySelector('.toast-more')?.textContent).toBe('Collapse');

    await click('.toast-more');
    expect(container.querySelectorAll('.toast')).toHaveLength(5);

    await click('.toast-clear');
    expect(container.querySelector('.toasts')).toBeNull();
  });

  it('fades warnings after 20 s but keeps a critical toast until dismissed', async () => {
    await show([event(1, 'warning'), event(2, 'critical')]);
    expect(container.querySelectorAll('.toast')).toHaveLength(2);

    await act(async () => {
      vi.advanceTimersByTime(20_001);
    });

    expect(container.querySelectorAll('.toast')).toHaveLength(1);
    expect(container.querySelector('.toast.sev-critical')).not.toBeNull();
  });

  it('does not restart an earlier toast timer when a new toast arrives', async () => {
    await show([event(1, 'warning')]);
    expect(container.querySelectorAll('.toast')).toHaveLength(1);

    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    await show([event(1, 'warning'), event(2, 'warning')]);
    expect(container.querySelectorAll('.toast')).toHaveLength(2);

    // Toast A arrived at t=0 and is gone at t=20 despite B arriving at t=15.
    await act(async () => {
      vi.advanceTimersByTime(5_001);
    });
    expect(container.querySelectorAll('.toast')).toHaveLength(1);
    expect(container.querySelector('.toast')?.textContent).toContain('event 2');

    // Toast B keeps its own 20 s clock and goes away at t=35.
    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    expect(container.querySelector('.toasts')).toBeNull();
  });

  it('does not toast events already recorded in localStorage', async () => {
    window.localStorage.setItem('lastSeenEventId', '2');
    await show([event(1, 'critical'), event(2, 'warning')]);
    expect(container.querySelectorAll('.toast')).toHaveLength(0);
  });
});

function box(top: number, bottom: number, right = 1900) {
  return { top, bottom, right, height: bottom - top };
}

/** A laid-out #detail-panel with its chart box and legend, in viewport px. */
function mountChart(panelTop: number, chartTop: number, legendTop: number, viewport: number) {
  const panel = document.createElement('section');
  panel.id = 'detail-panel';
  const chart = document.createElement('div');
  chart.className = 'chart-box';
  const legend = document.createElement('div');
  legend.className = 'chart-legend';
  panel.append(chart, legend);
  document.body.append(panel);
  const rect = (top: number, bottom: number) =>
    ({ top, bottom, left: 12, right: 1354, width: 1342, height: bottom - top, x: 12, y: top }) as DOMRect;
  panel.getBoundingClientRect = () => rect(panelTop, legendTop + 30);
  chart.getBoundingClientRect = () => rect(chartTop, legendTop - 3);
  legend.getBoundingClientRect = () => rect(legendTop, legendTop + 30);
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: viewport });
  return () => panel.remove();
}

describe('toast placement', () => {
  const view = (height: number) => ({ width: 1920, height, scrollX: 0, scrollY: 0 });

  it('anchors above the legend and caps at 45 % of the viewport', () => {
    const placement = computeToastPlacement(box(600, 1072), 1042, box(630, 1039), view(1080));
    expect(placement).toEqual({ mode: 'stack', style: { bottom: 44, maxHeight: 430 } });
  });

  it('anchors to the viewport bottom when the legend is scrolled below it, without a floor', () => {
    // Short viewport: chart top at 500, legend far below the 650 px viewport.
    // The old code clamped bottom to 0 but measured room to the legend (764 px).
    const placement = computeToastPlacement(box(500, 1300), 1270, box(530, 1267), view(650));
    expect(placement).toEqual({ mode: 'stack', style: { bottom: 6, maxHeight: 138 } });
  });

  it('collapses to a pill at the chart corner when under 90 px of chart is visible', () => {
    const placement = computeToastPlacement(box(600, 1300), 1270, box(630, 1267), view(650));
    expect(placement.mode).toBe('compact');
    if (placement.mode !== 'compact') return;
    expect(placement.style.position).toBe('absolute');
    expect(placement.style.top).toBe(636);
    expect(placement.style.right).toBe(26);
  });

  it('never overlaps the area above the chart in stack mode', () => {
    for (const [top, legend, height] of [
      [600, 1042, 1080],
      [450, 900, 768],
      [300, 1270, 650],
      [-200, 400, 650],
    ]) {
      const placement = computeToastPlacement(box(top, legend + 30), legend, null, view(height));
      if (placement.mode !== 'stack') continue;
      const bottom = height - Number(placement.style.bottom);
      const stackTop = bottom - Number(placement.style.maxHeight);
      expect(stackTop).toBeGreaterThanOrEqual(Math.max(top, 0));
    }
  });

  it('renders the compact pill and expands it on click', async () => {
    const unmount = mountChart(600, 630, 1270, 650);
    try {
      await show([event(1, 'critical'), event(2, 'warning'), event(3, 'warning')]);
      expect(container.querySelectorAll('.toast')).toHaveLength(0);
      expect(container.querySelector('.toast-pill')?.textContent).toBe('3 alerts');
      expect(container.querySelector('.toast-pill')?.className).toContain('sev-critical');

      await click('.toast-pill');
      expect(container.querySelectorAll('.toast')).toHaveLength(3);
      expect(container.querySelector('.toast-clear')).not.toBeNull();
    } finally {
      unmount();
    }
  });
});
