// Hand-written sample data for `?mock=1`, following the API contract exactly.
// This is only for viewing the page without a backend; it is not a generator
// for the real dashboard (see mocks/mock-f-workload-zones.html for that).

import type {
  GpuInfo,
  Host,
  OpenEvent,
  Sensor,
  SensorSeries,
  SeriesPoint,
  SeriesResponse,
  SummaryResponse,
  SummarySensor,
  ThermalEvent,
  UnreachableGpu,
  WorkloadInterval,
} from './types';

const NOW = Math.floor(Date.now() / 1000);

export const mockHosts: Host[] = [
  {
    name: 'gpu-01',
    state: 'live',
    last_poll_ts: NOW - 9,
    last_path: 'ssh',
    last_error: null,
  },
  {
    name: 'gpu-02',
    state: 'live',
    last_poll_ts: NOW - 21,
    last_path: 'ssh',
    last_error: null,
  },
];

let nextId = 1;

function sensor(input: Omit<Sensor, 'id'>): Sensor {
  return { id: nextId++, ...input };
}

interface GpuValues {
  /** null mirrors nvidia-smi "N/A" (a card with no fan reading). */
  fan: number | null;
  power: number;
  util: number;
  tlimit: number;
  memUtil: number;
  vramUsed: number;
  smClock: number;
  usualCore?: number;
  usualFan?: number;
  learning?: boolean;
  coreEvent?: OpenEvent | null;
}

function gpuSensors(
  host: string,
  index: number,
  workload: string,
  core: number,
  values: GpuValues,
): Sensor[] {
  const idle = workload === 'Idle';
  const base = {
    host,
    gpu_index: index,
    value: null,
    ts: NOW,
    bucket: idle ? ('idle' as const) : ('full' as const),
    baseline: null,
    learning: values.learning ?? false,
    present: true,
    workload,
    open_event: null,
  };
  return [
    sensor({
      ...base,
      key: `gpu${index}.core`,
      kind: 'gpu_core',
      label: 'Core',
      unit: 'C',
      value: core,
      baseline: { p05: (values.usualCore ?? 72) - 6, p50: values.usualCore ?? 72, p95: 80 },
      open_event: values.coreEvent ?? null,
    }),
    sensor({
      ...base,
      key: `gpu${index}.fan_pct`,
      kind: 'gpu_fan_pct',
      label: 'Blower',
      unit: '%',
      value: values.fan,
      baseline: { p05: 42, p50: values.usualFan ?? 55, p95: 78 },
    }),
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
      key: `gpu${index}.tlimit`,
      kind: 'gpu_tlimit',
      label: `GPU${index} to slowdown`,
      unit: 'C',
      value: values.tlimit,
      baseline: { p05: values.tlimit, p50: values.tlimit, p95: values.tlimit },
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

function chassisSensor(
  host: string,
  key: string,
  kind: 'fan_rpm' | 'cpu_temp' | 'board_temp',
  label: string,
  value: number,
  unit: string,
  options: { present?: boolean; learning?: boolean; usual?: number; event?: OpenEvent | null } = {},
): Sensor {
  return sensor({
    host,
    key,
    kind,
    label,
    unit,
    gpu_index: null,
    value,
    ts: NOW,
    bucket: 'full',
    baseline:
      options.usual === undefined
        ? null
        : {
            p05: Math.round((options.usual - (kind === 'fan_rpm' ? 80 : 6)) * 10) / 10,
            p50: options.usual,
            p95: Math.round((options.usual + (kind === 'fan_rpm' ? 120 : 5)) * 10) / 10,
          },
    learning: options.learning ?? false,
    present: options.present ?? true,
    workload: null,
    open_event: options.event ?? null,
  });
}

export const mockSensors: Sensor[] = [
  // GPU Node 1: GPU0–3 Llama (DP4/EP), GPU4–5 Qwen2.5 (TP2). All six are
  // loaded like the captured GPU4/5: P1, ~240 W, throttle mask 0x4 (PWR CAP).
  ...gpuSensors('gpu-01', 0, 'Llama 3.3 70B', 71, {
    fan: 46,
    power: 240.2,
    util: 100,
    tlimit: 17,
    memUtil: 50,
    vramUsed: 91366,
    smClock: 2270,
  }),
  ...gpuSensors('gpu-01', 1, 'Llama 3.3 70B', 72, {
    fan: 47,
    power: 241.4,
    util: 100,
    tlimit: 17,
    memUtil: 50,
    vramUsed: 91366,
    smClock: 2250,
  }),
  ...gpuSensors('gpu-01', 2, 'Llama 3.3 70B', 74, {
    fan: 48,
    power: 239.8,
    util: 100,
    tlimit: 17,
    memUtil: 49,
    vramUsed: 91366,
    smClock: 2287,
  }),
  ...gpuSensors('gpu-01', 3, 'Llama 3.3 70B', 73, {
    fan: 46,
    power: 240.6,
    util: 100,
    tlimit: 17,
    memUtil: 50,
    vramUsed: 91366,
    smClock: 2260,
  }),
  ...gpuSensors('gpu-01', 4, 'Qwen2.5 32B', 91, {
    fan: 62,
    power: 250.06,
    util: 100,
    tlimit: 17,
    memUtil: 50,
    vramUsed: 91366,
    smClock: 2287,
    usualCore: 72,
    coreEvent: { id: 4, rule: 'gpu_abs_hot', severity: 'critical' },
  }),
  ...gpuSensors('gpu-01', 5, 'Qwen2.5 32B', 78, {
    fan: 58,
    power: 249.99,
    util: 100,
    tlimit: 17,
    memUtil: 49,
    vramUsed: 91366,
    smClock: 2257,
    coreEvent: { id: 2, rule: 'gpu_hot_vs_normal', severity: 'warning' },
  }),

  // GPU Node 1 fans. Only these have present=true; CHA_FAN* read "na" and
  // VRME/VRMW_HS_FAN read a constant 0, so they never appear on the page.
  chassisSensor('gpu-01', 'ipmi.CPU_FAN', 'fan_rpm', 'CPU_FAN', 2400, 'RPM', { usual: 2050 }),
  chassisSensor('gpu-01', 'ipmi.CPU_OPT', 'fan_rpm', 'CPU_OPT', 620, 'RPM', {
    usual: 2050,
    event: { id: 1, rule: 'fan_stuck', severity: 'warning' },
  }),
  chassisSensor('gpu-01', 'ipmi.W_PUMP+', 'fan_rpm', 'W_PUMP+', 3240, 'RPM', { usual: 3240 }),
  chassisSensor('gpu-01', 'ipmi.USB4_FAN', 'fan_rpm', 'USB4_FAN', 4440, 'RPM', { usual: 4260 }),
  chassisSensor('gpu-01', 'ipmi.M.2_FAN', 'fan_rpm', 'M.2_FAN', 4200, 'RPM', {
    usual: 4100,
    learning: true,
  }),
  // Two fans the BMC reports as "na": never present, so they stay off the page.
  chassisSensor('gpu-01', 'ipmi.CHA_FAN1', 'fan_rpm', 'CHA_FAN1', 0, 'RPM', {
    present: false,
  }),
  chassisSensor('gpu-01', 'ipmi.CHA_FAN2', 'fan_rpm', 'CHA_FAN2', 0, 'RPM', {
    present: false,
  }),
  chassisSensor('gpu-01', 'ipmi.CPU Package Temp', 'cpu_temp', 'CPU Package Temp', 71, 'C', {
    usual: 68,
  }),
  // Every degrees-C row except "CPU Package Temp" becomes a board sensor.
  ...(
    [
      ['LAN Temp', 51, 48],
      ['DIMMA1_Temp', 46, 43],
      ['DIMMB1_Temp', 45, 42],
      ['DIMMC1_Temp', 45, 42],
      ['DIMMD1_Temp', 42, 39],
      ['DIMME1_Temp', 42, 39],
      ['DIMMF1_Temp', 42, 39],
      ['DIMMG1_Temp', 41, 38],
      ['DIMMH1_Temp', 40, 37],
      ['PCIE01 Temp', 38, 36],
      ['PCIE02 Temp', 43, 40],
      ['PCIE03 Temp', 64, 59],
      ['PCIE04 Temp', 63, 58],
      ['PCIE05 Temp', 55, 51],
      ['PCIE06 Temp', 47, 44],
      ['PCIE07 Temp', 51, 48],
      ['TR1 Temperature', 44, 41],
    ] as const
  ).map(([label, value, usual]) =>
    chassisSensor('gpu-01', `ipmi.${label}`, 'board_temp', label, value, 'C', {
      usual,
      learning: label === 'PCIE03 Temp',
    }),
  ),

  // GPU Node 2 mirrors the v2 idle capture: P8, ~4–15 W, throttle mask 0,
  // PCIe gen 1 × 16, and nvidia-smi fan speed N/A (no blower reading).
  ...gpuSensors('gpu-02', 0, 'Idle', 27, {
    fan: null,
    power: 3.99,
    util: 0,
    tlimit: 65,
    memUtil: 0,
    vramUsed: 2,
    smClock: 180,
    usualCore: 27,
  }),
  ...gpuSensors('gpu-02', 1, 'Idle', 26, {
    fan: null,
    power: 7.48,
    util: 0,
    tlimit: 66,
    memUtil: 0,
    vramUsed: 2,
    smClock: 180,
    usualCore: 26,
  }),
  ...gpuSensors('gpu-02', 2, 'Idle', 26, {
    fan: null,
    power: 4.63,
    util: 0,
    tlimit: 66,
    memUtil: 0,
    vramUsed: 2,
    smClock: 180,
    usualCore: 26,
  }),
  ...gpuSensors('gpu-02', 3, 'Idle', 26, {
    fan: null,
    power: 14.55,
    util: 0,
    tlimit: 66,
    memUtil: 0,
    vramUsed: 2,
    smClock: 180,
    usualCore: 26,
  }),
  ...gpuSensors('gpu-02', 4, 'Mistral Small 24B (utility)', 27, {
    fan: null,
    power: 5.68,
    util: 0,
    tlimit: 65,
    memUtil: 0,
    vramUsed: 91260,
    smClock: 180,
    usualCore: 27,
  }),

  // GPU Node 2 chassis: five present fans and the full IPMI temperature set.
  chassisSensor('gpu-02', 'ipmi.CPU_FAN', 'fan_rpm', 'CPU_FAN', 2100, 'RPM', { usual: 2050 }),
  chassisSensor('gpu-02', 'ipmi.SYS_FAN1', 'fan_rpm', 'SYS_FAN1', 1800, 'RPM', { usual: 1800 }),
  chassisSensor('gpu-02', 'ipmi.SYS_FAN2', 'fan_rpm', 'SYS_FAN2', 1750, 'RPM', { usual: 1780 }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN1', 'fan_rpm', 'CHA_FAN1', 1500, 'RPM', { usual: 1520 }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN2', 'fan_rpm', 'CHA_FAN2', 1450, 'RPM', { usual: 1500 }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN3', 'fan_rpm', 'CHA_FAN3', 0, 'RPM', { present: false }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN4', 'fan_rpm', 'CHA_FAN4', 0, 'RPM', { present: false }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN5', 'fan_rpm', 'CHA_FAN5', 0, 'RPM', { present: false }),
  chassisSensor('gpu-02', 'ipmi.CHA_FAN6', 'fan_rpm', 'CHA_FAN6', 0, 'RPM', { present: false }),
  chassisSensor('gpu-02', 'ipmi.CPU Package Temp', 'cpu_temp', 'CPU Package Temp', 58, 'C', {
    usual: 57,
  }),
  ...(
    [
      ['LAN Temp', 47, 45],
      ['DIMMA1_Temp', 42, 40],
      ['DIMMB1_Temp', 41, 39],
      ['DIMMC1_Temp', 41, 39],
      ['DIMMD1_Temp', 39, 37],
      ['DIMME1_Temp', 39, 37],
      ['DIMMF1_Temp', 38, 36],
      ['DIMMG1_Temp', 38, 36],
      ['DIMMH1_Temp', 37, 35],
      ['PCIE01 Temp', 36, 34],
      ['PCIE02 Temp', 40, 38],
      ['PCIE03 Temp', 59, 55],
      ['PCIE04 Temp', 58, 54],
      ['PCIE05 Temp', 52, 49],
      ['PCIE06 Temp', 45, 43],
      ['PCIE07 Temp', 48, 46],
      ['TR1 Temperature', 42, 40],
    ] as const
  ).map(([label, value, usual]) =>
    chassisSensor('gpu-02', `ipmi.${label}`, 'board_temp', label, value, 'C', { usual }),
  ),
];

const GPU_NAME = 'NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition';

const GPU_01_UUIDS = [
  'GPU-b8756943-7480-50ef-aedd-c199ca7b9239',
  'GPU-76fcafac-cc3d-55a7-9812-7852094727ae',
  'GPU-9f82b6d5-9963-5137-aadd-17dcc5e9356a',
  'GPU-b8d215b1-d523-5d38-a4b2-1d43507cd263',
  'GPU-876e9413-cfd0-58ee-8365-a68b633c202e',
  'GPU-cae62c98-5ec6-57e5-ac19-fb1742c9bbe3',
];

const GPU_02_UUIDS = [
  'GPU-d9f545c2-15ba-560f-9ce4-7f3abde836d7',
  'GPU-33e6c315-2188-5d88-ac6f-78adf6d85919',
  'GPU-0ffe275d-12a4-5859-bb96-a14456d396d1',
  'GPU-da058950-f9cb-5500-a530-d9a6c65ca6be',
  'GPU-cda3ac1f-7beb-505e-97c0-1978d26ff302',
];

/** GET /api/gpus sample, mirroring backend/tests/fixtures/*.nvidia_gpu_v2.txt. */
export const mockGpus: GpuInfo[] = [
  ...GPU_01_UUIDS.map((uuid, index) => ({
    host: 'gpu-01',
    gpu_index: index,
    uuid,
    name: GPU_NAME,
    pstate: 'P1',
    power_limit_w: 250,
    vram_total_mib: 97887,
    sm_clock_max_mhz: 3090,
    throttle_mask: 4,
    throttle: ['PWR CAP'],
    pcie_gen: 5,
    pcie_width: index === 5 ? 8 : 16,
    updated_ts: NOW - 9,
  })),
  ...GPU_02_UUIDS.map((uuid, index) => ({
    host: 'gpu-02',
    gpu_index: index,
    uuid,
    name: GPU_NAME,
    pstate: 'P8',
    power_limit_w: 250,
    vram_total_mib: 97887,
    sm_clock_max_mhz: 3090,
    throttle_mask: 0,
    throttle: [],
    pcie_gen: 1,
    pcie_width: 16,
    updated_ts: NOW - 21,
  })),
];

export const mockUnreachable: UnreachableGpu[] = [];

function sensorId(key: string): number {
  const found = mockSensors.find((s) => s.key === key);
  if (!found) throw new Error(`mock sensor not found: ${key}`);
  return found.id;
}

export const mockEvents: ThermalEvent[] = [
  {
    id: 1,
    host: 'gpu-01',
    sensor_id: sensorId('ipmi.CPU_OPT'),
    rule: 'fan_stuck',
    severity: 'warning',
    message:
      'CPU_OPT is stuck at 620 RPM while Llama GPU0–3 is at 74 °C. Its usual full-load speed is 2,050 RPM.',
    start_ts: NOW - 19_800,
    end_ts: null,
    last_value: 620,
    acked_at: null,
  },
  {
    id: 2,
    host: 'gpu-01',
    sensor_id: sensorId('gpu5.core'),
    rule: 'gpu_hot_vs_normal',
    severity: 'warning',
    message:
      'GPU5 is running 78 °C at full load. Its usual full-load temperature is 72 °C (14-day median).',
    start_ts: NOW - 5_400,
    end_ts: null,
    last_value: 78,
    acked_at: null,
  },
  {
    id: 3,
    host: 'gpu-02',
    sensor_id: null,
    rule: 'gpu_unreachable',
    severity: 'warning',
    message: 'GPU Node 2 GPU2 (0000:21:00.0) left the NVIDIA bus and came back after a reset.',
    start_ts: NOW - 19_800,
    end_ts: NOW - 8_000,
    last_value: null,
    acked_at: NOW - 7_000,
  },
  {
    id: 4,
    host: 'gpu-01',
    sensor_id: sensorId('gpu4.core'),
    rule: 'gpu_abs_hot',
    severity: 'critical',
    message:
      'GPU4 is at 91 °C, above the 90 °C absolute limit. Nearby CPU_OPT is stuck at 620 RPM — a failed or stuck fan is the likely cause.',
    start_ts: NOW - 1_500,
    end_ts: null,
    last_value: 91,
    acked_at: null,
  },
  {
    id: 5,
    host: 'gpu-01',
    sensor_id: sensorId('ipmi.CPU_OPT'),
    rule: 'fan_low_vs_normal',
    severity: 'warning',
    message: 'CPU_OPT averaged 640 RPM, 69 % of its usual 2,050 RPM at this load.',
    start_ts: NOW - 55_000,
    end_ts: NOW - 46_000,
    last_value: 640,
    acked_at: NOW - 45_000,
  },
  {
    id: 6,
    host: 'gpu-01',
    sensor_id: sensorId('gpu0.core'),
    rule: 'gpu_abs_warn',
    severity: 'warning',
    message: 'GPU0 reached 84 °C, above the 83 °C warning limit.',
    start_ts: NOW - 31_000,
    end_ts: NOW - 28_600,
    last_value: 84,
    acked_at: null,
  },
  {
    id: 7,
    host: 'gpu-01',
    sensor_id: null,
    rule: 'host_stale',
    severity: 'warning',
    message: 'GPU Node 1 did not answer three polls in a row; readings are frozen.',
    start_ts: NOW - 101_000,
    end_ts: NOW - 99_500,
    last_value: null,
    acked_at: NOW - 98_000,
  },
];

export const mockWorkloads: WorkloadInterval[] = [
  // Llama keeps GPU0–3 busy; earlier blocks make the lane readable.
  { host: 'gpu-01', gpu_index: 0, label: 'Llama 3.3 70B', start_ts: NOW - 10_800, end_ts: null },
  { host: 'gpu-01', gpu_index: 1, label: 'Llama 3.3 70B', start_ts: NOW - 10_800, end_ts: null },
  { host: 'gpu-01', gpu_index: 2, label: 'Llama 3.3 70B', start_ts: NOW - 10_800, end_ts: null },
  { host: 'gpu-01', gpu_index: 3, label: 'Llama 3.3 70B', start_ts: NOW - 10_800, end_ts: null },
  { host: 'gpu-01', gpu_index: 0, label: 'Llama 3.3 70B', start_ts: NOW - 70_000, end_ts: NOW - 62_000 },
  { host: 'gpu-01', gpu_index: 1, label: 'Llama 3.3 70B', start_ts: NOW - 70_000, end_ts: NOW - 62_000 },
  { host: 'gpu-01', gpu_index: 2, label: 'Llama 3.3 70B', start_ts: NOW - 70_000, end_ts: NOW - 62_000 },
  { host: 'gpu-01', gpu_index: 3, label: 'Llama 3.3 70B', start_ts: NOW - 70_000, end_ts: NOW - 62_000 },
  { host: 'gpu-01', gpu_index: 0, label: 'Llama 3.3 70B', start_ts: NOW - 42_000, end_ts: NOW - 35_000 },
  { host: 'gpu-01', gpu_index: 1, label: 'Llama 3.3 70B', start_ts: NOW - 42_000, end_ts: NOW - 35_000 },
  { host: 'gpu-01', gpu_index: 2, label: 'Llama 3.3 70B', start_ts: NOW - 42_000, end_ts: NOW - 35_000 },
  { host: 'gpu-01', gpu_index: 3, label: 'Llama 3.3 70B', start_ts: NOW - 42_000, end_ts: NOW - 35_000 },

  { host: 'gpu-01', gpu_index: 4, label: 'Qwen2.5 32B', start_ts: NOW - 14_400, end_ts: null },
  { host: 'gpu-01', gpu_index: 5, label: 'Qwen2.5 32B', start_ts: NOW - 14_400, end_ts: null },
  { host: 'gpu-01', gpu_index: 4, label: 'Qwen2.5 32B', start_ts: NOW - 52_000, end_ts: NOW - 44_000 },
  { host: 'gpu-01', gpu_index: 5, label: 'Qwen2.5 32B', start_ts: NOW - 52_000, end_ts: NOW - 44_000 },
  { host: 'gpu-01', gpu_index: 4, label: 'Qwen2.5 32B', start_ts: NOW - 30_000, end_ts: NOW - 24_000 },
  { host: 'gpu-01', gpu_index: 5, label: 'Qwen2.5 32B', start_ts: NOW - 30_000, end_ts: NOW - 24_000 },

  // GPU Node 2: GPU0–3 idle for the last six hours, GPU4 serving the 27B utility.
  ...([0, 1, 2, 3] as const).flatMap((index) => [
    { host: 'gpu-02', gpu_index: index, label: 'Idle', start_ts: NOW - 21_600, end_ts: null },
    { host: 'gpu-02', gpu_index: index, label: 'Idle', start_ts: NOW - 48_000, end_ts: NOW - 26_000 },
  ]),
  { host: 'gpu-02', gpu_index: 4, label: 'Mistral Small 24B (utility)', start_ts: NOW - 7_200, end_ts: null },
  { host: 'gpu-02', gpu_index: 4, label: 'Mistral Small 24B (utility)', start_ts: NOW - 48_000, end_ts: NOW - 40_000 },
  { host: 'gpu-02', gpu_index: 4, label: 'Mistral Small 24B (utility)', start_ts: NOW - 27_000, end_ts: NOW - 20_000 },
];

const SPREAD: Record<Sensor['kind'], number> = {
  gpu_core: 6,
  gpu_memjct: 6,
  gpu_fan_pct: 8,
  gpu_power: 10,
  gpu_util: 8,
  gpu_tlimit: 2,
  gpu_mem_util: 6,
  gpu_vram: 800,
  gpu_sm_clock: 35,
  fan_rpm: 320,
  cpu_temp: 4,
  board_temp: 4,
};

function spreadFor(sensor: Sensor): number {
  return SPREAD[sensor.kind];
}

function bandFor(sensor: Sensor, bins: number): (number | null)[] {
  const base = sensor.value ?? 0;
  const spread = spreadFor(sensor);
  const waves = (sensor.id % 5) + 2;
  return Array.from({ length: bins }, (_, i) => {
    const wave = Math.sin((i / Math.max(1, bins)) * Math.PI * waves) * spread;
    return Math.max(0, Math.round((base + wave) * 10) / 10);
  });
}

function overThreshold(sensor: Sensor): number {
  if (sensor.kind === 'fan_rpm' && (sensor.value ?? 0) > 2400) return 1_800;
  if (sensor.kind === 'gpu_core' && (sensor.value ?? 0) > 80) return 2_700;
  if (sensor.kind === 'cpu_temp' && (sensor.value ?? 0) > 80) return 900;
  return 0;
}

export function mockSummary(
  ids: number[],
  from: number,
  to: number,
  bins: number,
): SummaryResponse {
  const sensors: SummarySensor[] = ids.flatMap((id) => {
    const found = mockSensors.find((s) => s.id === id);
    if (!found) return [];
    const value = found.value ?? 0;
    const spread = spreadFor(found);
    return [
      {
        id,
        min: Math.max(0, Math.round((value - spread) * 10) / 10),
        avg: value,
        max: Math.round((value + spread) * 10) / 10,
        over_threshold_s: overThreshold(found),
        band: bandFor(found, bins),
      },
    ];
  });
  return { from, to, sensors };
}

export function mockSeries(
  ids: number[],
  from: number,
  to: number,
  points: number,
): SeriesResponse {
  // 288 samples over 72 h ≈ one point per 15 min; enough to look like a chart
  // without shipping a wall of literal numbers.
  const count = Math.max(2, Math.min(points, 288));
  const span = Math.max(1, to - from);
  const series: SensorSeries[] = ids.flatMap((id) => {
    const found = mockSensors.find((s) => s.id === id);
    if (!found) return [];
    const value = found.value ?? 0;
    const spread = spreadFor(found);
    const stuckFrom = NOW - 19_800;
    const pts: SeriesPoint[] = Array.from({ length: count }, (_, i) => {
      const ts = Math.round(from + (span * i) / (count - 1));
      const phase = (i / count) * Math.PI * 2;
      const slow = Math.sin(phase * 3 + (id % 7)) * spread;
      const fast = Math.sin(phase * 11 + id * 0.7) * spread * 0.3;

      let avg: number;
      if (found.key === 'ipmi.CPU_OPT') {
        // The planted fault: normal until it goes flat at ~620 RPM.
        avg = ts < stuckFrom ? 2050 + slow * 0.25 + fast : 620 + fast * 0.15;
      } else if (found.key === 'gpu4.core') {
        // The critical GPU climbs with the fan fault instead of following load.
        const climb = Math.min(1, Math.max(0, (ts - (NOW - 30_000)) / 20_000));
        avg = 76 + 15 * climb + slow * 0.35 + fast;
      } else if (found.kind === 'gpu_core' || found.kind === 'cpu_temp' || found.kind === 'board_temp') {
        avg = value + slow * 0.5 + fast;
      } else {
        avg = value + slow + fast;
      }
      avg = Math.max(0, Math.round(avg * 10) / 10);
      return [
        ts,
        Math.round((avg - spread * 0.35) * 10) / 10,
        Math.round((avg + spread * 0.35) * 10) / 10,
        avg,
      ];
    });
    return [{ id, points: pts }];
  });
  return { from, to, series };
}
