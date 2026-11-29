import type { Unit } from './types';

const EM_DASH = '—';

function round(value: number): number {
  return Math.round(value);
}

/** 85 °C -> "185 °F"; the API always speaks Celsius. */
export function fmtTemp(celsius: number | null, unit: Unit): string {
  if (celsius === null || !Number.isFinite(celsius)) return EM_DASH;
  const value = unit === 'F' ? (celsius * 9) / 5 + 32 : celsius;
  return `${round(value)} °${unit}`;
}

export function fmtRpm(rpm: number | null): string {
  if (rpm === null || !Number.isFinite(rpm)) return EM_DASH;
  return `${round(rpm).toLocaleString('en-US')} RPM`;
}

export function fmtPct(pct: number | null): string {
  if (pct === null || !Number.isFinite(pct)) return EM_DASH;
  return `${round(pct)} %`;
}

export function fmtWatts(watts: number | null): string {
  if (watts === null || !Number.isFinite(watts)) return EM_DASH;
  return `${round(watts).toLocaleString('en-US')} W`;
}

/**
 * One human label per rule the backend emits (see global-constraints,
 * "Rules"). An unknown rule falls back to its raw name rather than hiding it.
 */
export const RULE_LABELS: Record<string, string> = {
  fan_dead: 'Fan dead',
  fan_stuck: 'Fan stuck',
  fan_low_vs_normal: 'Fan low vs usual',
  fan_high_vs_normal: 'Fan high vs usual',
  gpu_hot_vs_normal: 'GPU hot vs usual',
  memjct_hot_vs_normal: 'Memory hot vs usual',
  gpu_abs_warn: 'GPU warm',
  gpu_abs_hot: 'GPU hot',
  memjct_abs_warn: 'Memory warm',
  memjct_abs_hot: 'Memory hot',
  host_stale: 'Host stale',
  gpu_unreachable: 'GPU unreachable',
};

export function ruleLabel(rule: string): string {
  return RULE_LABELS[rule] ?? rule;
}

/** `DIMMA1_Temp` -> `DIMMA1`; compact chips still need the sensor's identity. */
export function shortBoardLabel(label: string): string {
  return label
    .replace(/\s*_?\s*Temperatures?$/i, '')
    .replace(/\s*_?\s*Temps?$/i, '')
    .trim();
}

/**
 * 19800 -> "5h 30m". Times are integer seconds; sub-minute values stay in
 * seconds because poll ages are often just a few seconds.
 */
export function fmtDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds)) return EM_DASH;
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total}s`;

  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m`;

  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const restMinutes = minutes % 60;
    return restMinutes > 0 ? `${hours}h ${restMinutes}m` : `${hours}h`;
  }

  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours > 0 ? `${days}d ${restHours}h` : `${days}d`;
}

/** Display label for a host id: `gpu-01` -> `GPU 01`. */
export function hostLabel(name: string): string {
  return name.replace(/[-_]+/g, ' ').toUpperCase();
}
