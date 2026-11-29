// @vitest-environment jsdom
import { act, type ReactElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  GpuInfo,
  Host,
  Sensor,
  SummarySensor,
  ThermalEvent,
  UnreachableGpu,
} from '../types';
import { buildZones, type HostZones } from '../zones';
import { ServerPanel } from '../components/ServerPanel';
import {
  DEFAULT_GPU_COLUMN_WIDTHS,
  gpuColumnWidths,
  resetGpuColumnWidths,
  resizeColumnWidths,
  setGpuColumnWidths,
} from '../columnWidths';

const NOW = 1_764_000_000;
const GPU_NAME = 'NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition';
let nextId = 1;

function sensor(partial: Partial<Sensor> & Pick<Sensor, 'host' | 'key' | 'kind' | 'label'>): Sensor {
  const gpuMatch = /^gpu(\d+)\./.exec(partial.key);
  return {
    id: nextId++,
    host: partial.host,
    key: partial.key,
    kind: partial.kind,
    label: partial.label,
    unit: partial.unit ?? 'C',
    gpu_index: partial.gpu_index ?? (gpuMatch ? Number(gpuMatch[1]) : null),
    value: partial.value ?? null,
    ts: partial.ts ?? NOW,
    bucket: partial.bucket ?? null,
    baseline: partial.baseline ?? null,
    learning: partial.learning ?? false,
    present: partial.present ?? true,
    workload: partial.workload ?? null,
    open_event: partial.open_event ?? null,
  };
}

interface GpuValues {
  core: number;
  fan?: number | null;
  power: number;
  util: number;
  memUtil: number;
  vramUsed: number;
  smClock: number;
  tlimit: number;
  learning?: boolean;
  event?: ThermalEvent | null;
}

function gpuSensors(
  host: string,
  index: number,
  workload: string,
  values: GpuValues,
): Sensor[] {
  const full = workload !== 'Idle';
  const base = {
    host,
    gpu_index: index,
    ts: NOW,
    bucket: full ? ('full' as const) : ('idle' as const),
    baseline: null,
    learning: values.learning ?? false,
    present: true,
    workload,
    open_event: values.event
      ? { id: values.event.id, rule: values.event.rule, severity: values.event.severity }
      : null,
  };
  return [
    sensor({
      ...base,
      key: `gpu${index}.core`,
      kind: 'gpu_core',
      label: 'Core',
      unit: 'C',
      value: values.core,
      baseline: { p05: 64, p50: 72, p95: 80 },
    }),
    sensor({
      ...base,
      key: `gpu${index}.tlimit`,
      kind: 'gpu_tlimit',
      label: `GPU${index} to slowdown`,
      unit: 'C',
      value: values.tlimit,
    }),
    ...(values.fan === null
      ? []
      : [
          sensor({
            ...base,
            key: `gpu${index}.fan_pct`,
            kind: 'gpu_fan_pct' as const,
            label: 'Blower',
            unit: '%',
            value: values.fan ?? 45,
            baseline: { p05: 35, p50: 45, p95: 80 },
          }),
        ]),
    sensor({
      ...base,
      key: `gpu${index}.power`,
      kind: 'gpu_power',
      label: 'Power',
      unit: 'W',
      value: values.power,
    }),
    sensor({
      ...base,
      key: `gpu${index}.util`,
      kind: 'gpu_util',
      label: 'Util',
      unit: '%',
      value: values.util,
    }),
    sensor({
      ...base,
      key: `gpu${index}.mem_util`,
      kind: 'gpu_mem_util',
      label: `GPU${index} memory load`,
      unit: '%',
      value: values.memUtil,
    }),
    sensor({
      ...base,
      key: `gpu${index}.vram_used`,
      kind: 'gpu_vram',
      label: `GPU${index} VRAM`,
      unit: 'MiB',
      value: values.vramUsed,
    }),
    sensor({
      ...base,
      key: `gpu${index}.sm_clock`,
      kind: 'gpu_sm_clock',
      label: `GPU${index} SM clock`,
      unit: 'MHz',
      value: values.smClock,
    }),
  ];
}

function gpuInfo(
  host: string,
  index: number,
  values: Partial<GpuInfo> = {},
): GpuInfo {
  return {
    host,
    gpu_index: index,
    uuid: `GPU-test-${host}-${index}`,
    name: GPU_NAME,
    pstate: values.pstate ?? 'P1',
    power_limit_w: values.power_limit_w ?? 250,
    vram_total_mib: values.vram_total_mib ?? 97887,
    sm_clock_max_mhz: values.sm_clock_max_mhz ?? 3090,
    throttle_mask: values.throttle_mask ?? 4,
    throttle: values.throttle ?? ['PWR CAP'],
    pcie_gen: values.pcie_gen ?? 5,
    pcie_width: values.pcie_width ?? 16,
    updated_ts: NOW,
  };
}

function fan(host: string, label: string, rpm: number, present = true): Sensor {
  return sensor({
    host,
    key: `ipmi.${label}`,
    kind: 'fan_rpm',
    label,
    unit: 'RPM',
    value: rpm,
    bucket: 'full',
    present,
    baseline: { p05: 1900, p50: 2200, p95: 2500 },
  });
}

const BOARD_LABELS = [
  'LAN Temp',
  'DIMMA1_Temp',
  'PCIE03 Temp',
  'PCIE04 Temp',
  'PCIE05 Temp',
];

function temps(host: string): Sensor[] {
  return [
    sensor({
      host,
      key: 'ipmi.CPU Package Temp',
      kind: 'cpu_temp',
      label: 'CPU Package Temp',
      value: 71,
      bucket: 'full',
      baseline: { p05: 52, p50: 68, p95: 74 },
    }),
    ...BOARD_LABELS.map((label, index) =>
      sensor({
        host,
        key: `ipmi.${label}`,
        kind: 'board_temp',
        label,
        value: 51 + index * 4,
        bucket: 'full',
        baseline: { p05: 34, p50: 45, p95: 58 },
      }),
    ),
  ];
}

function gpu01Sensors(): Sensor[] {
  return [
    ...gpuSensors('gpu-01', 0, 'Llama 3.3 70B', {
      core: 71,
      power: 240.2,
      util: 100,
      memUtil: 50,
      vramUsed: 91366,
      smClock: 2287,
      tlimit: 17,
    }),
    ...gpuSensors('gpu-01', 1, 'Llama 3.3 70B', {
      core: 72,
      power: 241.4,
      util: 100,
      memUtil: 50,
      vramUsed: 91366,
      smClock: 2270,
      tlimit: 17,
    }),
    ...gpuSensors('gpu-01', 2, 'Llama 3.3 70B', {
      core: 74,
      power: 239.8,
      util: 100,
      memUtil: 49,
      vramUsed: 91366,
      smClock: 2250,
      tlimit: 17,
    }),
    ...gpuSensors('gpu-01', 3, 'Llama 3.3 70B', {
      core: 73,
      power: 240.6,
      util: 100,
      memUtil: 50,
      vramUsed: 91366,
      smClock: 2260,
      tlimit: 17,
    }),
    ...gpuSensors('gpu-01', 4, 'Qwen2.5 32B', {
      core: 91,
      power: 250.06,
      util: 100,
      memUtil: 50,
      vramUsed: 91366,
      smClock: 2287,
      tlimit: 17,
      event: {
        id: 4,
        host: 'gpu-01',
        sensor_id: null,
        rule: 'gpu_abs_hot',
        severity: 'critical',
        message: 'GPU4 hot',
        start_ts: NOW - 1_500,
        end_ts: null,
        last_value: 91,
        acked_at: null,
      },
    }),
    ...gpuSensors('gpu-01', 5, 'Qwen2.5 32B', {
      core: 78,
      power: 249.99,
      util: 100,
      memUtil: 49,
      vramUsed: 91366,
      smClock: 2257,
      tlimit: 17,
    }),
    fan('gpu-01', 'CPU_FAN', 2400),
    fan('gpu-01', 'CPU_OPT', 620),
    fan('gpu-01', 'W_PUMP+', 3240),
    fan('gpu-01', 'USB4_FAN', 4440),
    fan('gpu-01', 'M.2_FAN', 4200),
    fan('gpu-01', 'CHA_FAN1', 0, false),
    ...temps('gpu-01'),
  ];
}

function gpu01Gpus(): GpuInfo[] {
  return [
    gpuInfo('gpu-01', 0),
    gpuInfo('gpu-01', 1),
    gpuInfo('gpu-01', 2),
    gpuInfo('gpu-01', 3),
    gpuInfo('gpu-01', 4),
    gpuInfo('gpu-01', 5, { pcie_width: 8 }),
  ];
}

function gpu02Sensors(): Sensor[] {
  return [
    ...gpuSensors('gpu-02', 0, 'Idle', {
      core: 27,
      fan: null,
      power: 3.99,
      util: 0,
      memUtil: 0,
      vramUsed: 2,
      smClock: 180,
      tlimit: 65,
    }),
    ...gpuSensors('gpu-02', 1, 'Idle', {
      core: 26,
      fan: null,
      power: 7.48,
      util: 0,
      memUtil: 0,
      vramUsed: 2,
      smClock: 180,
      tlimit: 66,
    }),
    ...gpuSensors('gpu-02', 2, 'Idle', {
      core: 26,
      fan: null,
      power: 4.63,
      util: 0,
      memUtil: 0,
      vramUsed: 2,
      smClock: 180,
      tlimit: 66,
    }),
    ...gpuSensors('gpu-02', 3, 'Idle', {
      core: 26,
      fan: null,
      power: 14.55,
      util: 0,
      memUtil: 0,
      vramUsed: 2,
      smClock: 180,
      tlimit: 66,
    }),
    ...gpuSensors('gpu-02', 4, 'Mistral Small 24B (utility)', {
      core: 27,
      fan: null,
      power: 5.68,
      util: 0,
      memUtil: 0,
      vramUsed: 91260,
      smClock: 180,
      tlimit: 65,
    }),
    fan('gpu-02', 'CPU_FAN', 2100),
    fan('gpu-02', 'SYS_FAN1', 1800),
    fan('gpu-02', 'SYS_FAN2', 1750),
    fan('gpu-02', 'CHA_FAN1', 1500),
    fan('gpu-02', 'CHA_FAN2', 1450),
    ...temps('gpu-02'),
  ];
}

function gpu02Gpus(): GpuInfo[] {
  return [0, 1, 2, 3, 4].map((index) =>
    gpuInfo('gpu-02', index, {
      pstate: 'P8',
      power_limit_w: 250,
      throttle_mask: 0,
      throttle: [],
      pcie_gen: 1,
      pcie_width: 16,
    }),
  );
}

function hostInfo(name: string): Host {
  return {
    name,
    state: 'live',
    last_poll_ts: NOW - 9,
    last_path: 'ssh',
    last_error: null,
  };
}

function panel(name: string, sensors: Sensor[], unreachable: UnreachableGpu[] = []): HostZones {
  const found = buildZones(sensors, unreachable).find((group) => group.host === name);
  if (!found) throw new Error(`no panel for ${name}`);
  return found;
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  nextId = 1;
  localStorage.clear();
  resetGpuColumnWidths();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
  });
  container.remove();
});

function render(element: ReactElement) {
  act(() => {
    root.render(element);
  });
}

function renderPanel(
  name: string,
  sensors: Sensor[],
  gpus: GpuInfo[],
  overrides: Partial<Parameters<typeof ServerPanel>[0]> = {},
  unreachable: UnreachableGpu[] = [],
) {
  render(
    <ServerPanel
      host={panel(name, sensors, unreachable)}
      hostInfo={hostInfo(name)}
      sensors={sensors}
      gpus={gpus}
      summary={new Map()}
      openEvents={[]}
      unit="C"
      now={NOW}
      apiError={false}
      selected={new Set<number>()}
      onToggle={() => undefined}
      onGroup={() => undefined}
      {...overrides}
    />,
  );
}

function rowTexts(): string[] {
  return [...container.querySelectorAll('.gpu-row')].map((row) => row.textContent ?? '');
}

describe('ServerPanel GPU table', () => {
  it('renders one row per card with PWR CAP on every loaded GPU Node 1 GPU', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    const rows = container.querySelectorAll('.gpu-row');
    expect(rows).toHaveLength(6);
    expect(container.querySelectorAll('.gpu-row .thr.pwr-cap')).toHaveLength(6);
    for (const text of rowTexts()) expect(text).toContain('PWR CAP');
  });

  it('shows the amber 5×8 link on GPU5 and the idle 1×16 link without amber', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    const gpu5 = container.querySelectorAll('.gpu-row')[5];
    expect(gpu5.textContent).toContain('5×8');
    expect(gpu5.querySelector('.pcie')?.classList.contains('amber')).toBe(true);
    expect(container.querySelectorAll('.pcie.amber')).toHaveLength(1);

    renderPanel('gpu-02', gpu02Sensors(), gpu02Gpus());
    expect(container.querySelectorAll('.pcie.amber')).toHaveLength(0);
    for (const text of rowTexts()) expect(text).toContain('1×16');
  });

  it('marks idle GPU Node 2 cards as none held back, at P8', () => {
    renderPanel('gpu-02', gpu02Sensors(), gpu02Gpus());
    expect(container.querySelectorAll('.gpu-row')).toHaveLength(5);
    for (const row of container.querySelectorAll('.gpu-row')) {
      expect(row.querySelector('.thr.none')?.textContent).toBe('none');
      expect(row.querySelector('.pstate')?.textContent).toBe('P8');
    }
  });

  it('formats VRAM as MiB / 1000 GB with one decimal', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    expect(container.querySelectorAll('.gpu-row')[4].textContent).toContain(
      '91.4 / 97.9 GB',
    );
  });

  it('toggles the row’s core sensor when the row is clicked', () => {
    const sensors = gpu01Sensors();
    const onToggle = vi.fn();
    renderPanel('gpu-01', sensors, gpu01Gpus(), { onToggle });
    const target = sensors.find((entry) => entry.key === 'gpu1.core');
    if (!target) throw new Error('fixture is missing gpu1.core');

    act(() => {
      container.querySelectorAll<HTMLElement>('.gpu-row')[1].click();
    });

    expect(onToggle).toHaveBeenCalledWith(target.id);
  });

  it('renders an unreachable GPU as one spanning row', () => {
    const unreachable: UnreachableGpu = {
      host: 'gpu-02',
      gpu_index: 2,
      bus_id: '0000:21:00.0',
      since_ts: NOW - 19_800,
    };
    const sensors = gpu02Sensors().filter(
      (entry) => !(entry.gpu_index === 2 && entry.kind.startsWith('gpu_')),
    );
    renderPanel('gpu-02', sensors, gpu02Gpus(), {}, [unreachable]);

    const rows = container.querySelectorAll('.gpu-row');
    expect(rows).toHaveLength(5);
    const gone = container.querySelector('.gpu-row.unreachable');
    expect(gone).not.toBeNull();
    expect(gone?.textContent).toContain('GPU2');
    expect(gone?.textContent).toContain('unreachable since');
    expect(gone?.textContent).toContain('0000:21:00.0');
  });

  it('shows fan min–max from the summary band', () => {
    const sensors = gpu01Sensors();
    const cpuFan = sensors.find((entry) => entry.key === 'ipmi.CPU_FAN');
    if (!cpuFan) throw new Error('fixture is missing CPU_FAN');
    const summary = new Map<number, SummarySensor>([
      [
        cpuFan.id,
        { id: cpuFan.id, min: 1850, avg: 2200, max: 2400, over_threshold_s: 0, band: [2000, 2200] },
      ],
    ]);
    renderPanel('gpu-01', sensors, gpu01Gpus(), { summary });

    const row = [...container.querySelectorAll('.fan-row')].find((entry) =>
      (entry.textContent ?? '').includes('CPU_FAN'),
    );
    expect(row).toBeDefined();
    expect(row?.textContent).toContain('1,850–2,400');
  });

  it('summarises the model, summed power cap and power-cap count in the header', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    const header = container.querySelector('.sp-head')?.textContent ?? '';
    expect(header).toContain('6 × RTX PRO 6000 Blackwell Max-Q');
    expect(header).toContain('1,500 W');
    expect(header).toContain('6 held by power cap');
  });

  it('tags a learning card and dims rows while frozen', () => {
    const sensors = gpu01Sensors();
    const core = sensors.find((entry) => entry.key === 'gpu0.core');
    if (!core) throw new Error('fixture is missing gpu0.core');
    core.learning = true;

    renderPanel('gpu-01', sensors, gpu01Gpus(), { apiError: true });
    expect(container.querySelectorAll('.gpu-row')[0].textContent).toContain('LEARN');
    expect(container.querySelectorAll('.gpu-row.frozen')).toHaveLength(6);
    expect(container.querySelectorAll('.fan-row.frozen')).toHaveLength(5);
  });

  it('shows "—", not the green "none", for a card without GpuInfo', () => {
    const gpus = gpu01Gpus().filter((gpu) => gpu.gpu_index !== 2);
    renderPanel('gpu-01', gpu01Sensors(), gpus);
    const row = container.querySelectorAll('.gpu-row')[2];
    expect(row.querySelector('.thr.none')).toBeNull();
    expect(row.querySelector('.thr-unknown')?.textContent).toBe('—');
    expect(row.querySelector('.pstate')?.textContent).toBe('—');

    renderPanel('gpu-02', gpu02Sensors(), []);
    expect(container.querySelectorAll('.thr.none')).toHaveLength(0);
    expect(container.querySelectorAll('.thr-unknown')).toHaveLength(5);
  });

  it('paints THERMAL, SLOWDOWN and BRAKE badges red', () => {
    const gpus = gpu01Gpus();
    gpus[4] = { ...gpus[4], throttle: ['PWR CAP', 'SW THERMAL', 'HW SLOWDOWN', 'HW POWER BRAKE'] };
    renderPanel('gpu-01', gpu01Sensors(), gpus);
    const row = container.querySelectorAll('.gpu-row')[4];
    expect(row.querySelectorAll('.thr.pwr-cap')).toHaveLength(1);
    const severe = [...row.querySelectorAll('.thr.severe')].map((badge) => badge.textContent);
    expect(severe).toEqual(['SW THERMAL', 'HW SLOWDOWN', 'HW POWER BRAKE']);
  });

  it('keeps LEARN inline after the core value', () => {
    const sensors = gpu01Sensors();
    const core = sensors.find((entry) => entry.key === 'gpu0.core');
    if (!core) throw new Error('fixture is missing gpu0.core');
    core.learning = true;
    renderPanel('gpu-01', sensors, gpu01Gpus());
    const wrap = container.querySelector('.gpu-row .core-wrap');
    expect(wrap?.children[0].className).toContain('core-value');
    expect(wrap?.children[1].className).toContain('learn-tag');
  });

  it('leaves unreachable and stale cards out of the header count, cap and power-cap tally', () => {
    const unreachable: UnreachableGpu = {
      host: 'gpu-01',
      gpu_index: 5,
      bus_id: '0000:F1:00.0',
      since_ts: NOW - 600,
    };
    const gpus = gpu01Gpus();
    // GPU3's row is from an older poll than the host's last SSH poll (NOW - 9).
    gpus[3] = { ...gpus[3], updated_ts: NOW - 3_600 };
    const sensors = gpu01Sensors().filter(
      (entry) => !(entry.gpu_index === 5 && entry.kind.startsWith('gpu_')),
    );
    renderPanel('gpu-01', sensors, gpus, {}, [unreachable]);
    const header = container.querySelector('.sp-head')?.textContent ?? '';
    expect(header).toContain('4 × RTX PRO 6000 Blackwell Max-Q');
    expect(header).toContain('1,000 W');
    expect(header).toContain('4 held by power cap');
  });

  it('labels the range columns with the selected range', () => {
    const sensors = gpu01Sensors();
    renderPanel('gpu-01', sensors, gpu01Gpus(), { rangeLabel: '6 h' });
    const gpuHeads = [...container.querySelectorAll('.gpu-table th')].map((th) => th.textContent);
    const fanHeads = [...container.querySelectorAll('.fan-table th')].map((th) => th.textContent);
    expect(gpuHeads.at(-1)).toBe('6 h');
    expect(fanHeads.at(-1)).toBe('6 h min–max');
  });

  it('gives every GPU column a resize handle and applies the shared widths', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    expect(container.querySelectorAll('.gpu-table th .col-resize')).toHaveLength(13);

    const widths = resizeColumnWidths(DEFAULT_GPU_COLUMN_WIDTHS, 1, 0.05);
    act(() => {
      setGpuColumnWidths(widths);
    });
    const cols = [...container.querySelectorAll('.gpu-table colgroup col')];
    expect(cols).toHaveLength(13);
    expect(Number.parseFloat((cols[1] as HTMLElement).style.width)).toBeCloseTo(
      widths[1] * 100,
      6,
    );
  });

  it('resets every GPU column to the default width on a handle double-click', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    act(() => {
      setGpuColumnWidths(resizeColumnWidths(DEFAULT_GPU_COLUMN_WIDTHS, 4, -0.05));
    });
    const handle = container.querySelector('.gpu-table th .col-resize');
    if (!handle) throw new Error('no resize handle');

    act(() => {
      handle.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    });

    expect(gpuColumnWidths()).toEqual([...DEFAULT_GPU_COLUMN_WIDTHS]);
  });

  it('narrows a column with the arrow keys when its handle has focus', () => {
    renderPanel('gpu-01', gpu01Sensors(), gpu01Gpus());
    const handles = container.querySelectorAll('.gpu-table th .col-resize');
    const handle = handles[7] as HTMLElement;

    act(() => {
      handle.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
    });

    const widths = gpuColumnWidths();
    expect(widths[7]).toBeGreaterThan(DEFAULT_GPU_COLUMN_WIDTHS[7]);
    expect(widths.reduce((sum, width) => sum + width, 0)).toBeCloseTo(1, 5);
  });
});
