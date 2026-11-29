// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Host, Sensor, ThermalEvent } from '../types';

// The fast poll would take 15 s in real time; the test shrinks only that
// interval so a second poll (and its failure) happens promptly.
const FAST_POLL_MS = 15_000;
const TEST_POLL_MS = 25;

const api = vi.hoisted(() => ({
  hosts: [] as Host[],
  sensors: [] as Sensor[],
  events: [] as ThermalEvent[],
  fail: false,
  ackFail: false,
}));

vi.mock('../api', () => ({
  getHosts: vi.fn(async () => {
    if (api.fail) throw new Error('connect ECONNREFUSED 127.0.0.1:8080');
    return api.hosts;
  }),
  getSensors: vi.fn(async () => api.sensors),
  fetchGpus: vi.fn(async () => []),
  getUnreachable: vi.fn(async () => []),
  getOpenEvents: vi.fn(async () => api.events),
  getEvents: vi.fn(async () => []),
  getWorkloads: vi.fn(async () => []),
  getSummary: vi.fn(async () => ({ from: 1, to: 2, sensors: [] })),
  getSeries: vi.fn(async () => ({ from: 1, to: 2, series: [] })),
  ackEvent: vi.fn(async () => {
    if (api.ackFail) throw new Error('POST /api/events/7/ack → HTTP 500');
  }),
  isMockMode: () => false,
  rangeWindow: () => ({ from: 1, to: 2 }),
}));

import App from '../App';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function host(name: string): Host {
  return {
    name,
    state: 'live',
    last_poll_ts: Math.floor(Date.now() / 1000),
    last_path: 'ssh',
    last_error: null,
  };
}

let sensorId = 1;

function event(id: number): ThermalEvent {
  return {
    id,
    host: 'gpu-01',
    sensor_id: null,
    rule: 'gpu_abs_warn',
    severity: 'warning',
    message: `event ${id}`,
    start_ts: Math.floor(Date.now() / 1000) - 60,
    end_ts: null,
    last_value: 88,
    acked_at: null,
  };
}

function sensor(kind: Sensor['kind'], partial: Partial<Sensor> = {}): Sensor {
  const base: Sensor = {
    id: sensorId++,
    host: 'gpu-01',
    key: kind === 'gpu_core' ? 'gpu0.core' : 'ipmi.CPU_FAN',
    kind,
    label: kind === 'gpu_core' ? 'Core' : 'CPU_FAN',
    unit: kind === 'gpu_core' ? 'C' : 'RPM',
    gpu_index: kind === 'gpu_core' ? 0 : null,
    value: kind === 'gpu_core' ? 71 : 2400,
    ts: Math.floor(Date.now() / 1000),
    bucket: 'full',
    baseline: null,
    learning: false,
    present: true,
    workload: kind === 'gpu_core' ? 'Llama 3.3 70B' : null,
    open_event: null,
  };
  return { ...base, ...partial };
}

let container: HTMLDivElement;
let root: Root;
const realSetInterval = window.setInterval.bind(window);

beforeEach(() => {
  api.hosts = [];
  api.sensors = [];
  api.events = [];
  api.fail = false;
  api.ackFail = false;
  window.localStorage.clear();
  vi.spyOn(window, 'setInterval').mockImplementation(((
    handler: TimerHandler,
    timeout?: number,
    ...args: unknown[]
  ) => realSetInterval(handler, timeout === FAST_POLL_MS ? TEST_POLL_MS : timeout, ...args)) as typeof window.setInterval);

  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
  });
  container.remove();
  vi.restoreAllMocks();
});

function render() {
  act(() => {
    root.render(<App />);
  });
}

async function waitFor(predicate: () => boolean, label: string): Promise<void> {
  const deadline = Date.now() + 3_000;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10));
    });
  }
  throw new Error(`timed out waiting for ${label}; text was: ${container.textContent ?? ''}`);
}

describe('App connection states', () => {
  it('shows the zone learning skeleton when hosts exist but sensors are empty', async () => {
    api.hosts = [host('gpu-01'), host('gpu-02')];
    render();

    await waitFor(
      () => (container.textContent ?? '').includes('No sensors yet'),
      'the learning skeleton',
    );

    const text = container.textContent ?? '';
    expect(text).toContain('No sensors yet · learning');
    expect(text).not.toContain('Connecting…');
    expect(text).not.toContain('Cannot reach the API');
  });

  it('marks the page stale after a failed poll instead of keeping a green live badge and dot', async () => {
    api.hosts = [host('gpu-01')];
    api.sensors = [];
    render();

    await waitFor(
      () => (container.textContent ?? '').includes('No sensors yet'),
      'the first successful poll',
    );
    expect(container.querySelector('.badge')?.textContent).toBe('Live');

    api.fail = true;
    await waitFor(
      () => container.querySelector('.badge')?.textContent === 'STALE',
      'the stale header badge',
    );

    const badge = container.querySelector('.badge');
    expect(badge?.textContent).toBe('STALE');
    expect(badge?.className).toContain('badge-stale');

    const snap = container.querySelector('.snap')?.textContent ?? '';
    expect(snap).toContain('API unreachable');
    expect(snap).toContain('updated');

    const dot = container.querySelector('.sp-fresh .dot');
    expect(dot).not.toBeNull();
    expect(dot?.className).toContain('stale');
    expect(dot?.className).not.toContain('live');

    // The last good host list is still shown rather than replaced by "Connecting…".
    expect(container.textContent).toContain('GPU 01');
    expect(container.textContent).not.toContain('Connecting…');
  });

  it('dims the GPU cells and fan gauges while the API is unreachable', async () => {
    api.hosts = [host('gpu-01')];
    api.sensors = [sensor('gpu_core'), sensor('fan_rpm')];
    render();

    await waitFor(() => container.querySelectorAll('.gpu-row, .fan-row').length >= 2, 'the table rows');
    expect(container.querySelectorAll('.gpu-row.frozen, .fan-row.frozen')).toHaveLength(0);

    api.fail = true;
    await waitFor(
      () => container.querySelectorAll('.gpu-row.frozen').length >= 1,
      'the dimmed rows while the API is unreachable',
    );
    expect(container.querySelectorAll('.gpu-row.frozen').length).toBe(1);
    expect(container.querySelectorAll('.fan-row.frozen').length).toBe(1);
  });

  it('rolls back an optimistic acknowledge and reports it when the request fails', async () => {
    api.hosts = [host('gpu-01')];
    api.sensors = [sensor('gpu_core')];
    api.events = [event(7)];
    api.ackFail = true;
    // One open-event poll only: no 25 ms repoll can restore the unacked state
    // on its own, so the assertion below proves the rollback path.
    vi.mocked(window.setInterval).mockRestore();
    render();

    await waitFor(() => container.querySelector('.bell.has') !== null, 'the open-event bell count');

    act(() => {
      container.querySelector<HTMLButtonElement>('.bell')?.click();
    });
    await waitFor(
      () => (container.textContent ?? '').includes('Acknowledge'),
      'the notification panel to open with the open event',
    );

    const ackButton = (): HTMLButtonElement | undefined =>
      [...container.querySelectorAll<HTMLButtonElement>('.np-acts .abtn')].find(
        (button) => button.textContent === 'Acknowledge',
      );
    await act(async () => {
      ackButton()?.click();
      await Promise.resolve();
    });

    await waitFor(
      () => (container.textContent ?? '').includes('still unacknowledged'),
      'the acknowledge failure in the header',
    );

    expect(container.textContent).toContain('still unacknowledged');
    expect(container.querySelector('.snap-error')).not.toBeNull();
    // The optimistic ACKED tag is gone and the action is available again.
    expect(container.querySelector('.np-ev.acked')).toBeNull();
    expect(ackButton()).not.toBeUndefined();
  });
});
