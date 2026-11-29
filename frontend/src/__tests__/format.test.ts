import { describe, expect, it } from 'vitest';
import {
  fmtDuration,
  fmtPct,
  fmtRpm,
  fmtTemp,
  RULE_LABELS,
  ruleLabel,
  shortBoardLabel,
} from '../format';

describe('fmtTemp', () => {
  it('converts Celsius to Fahrenheit', () => {
    expect(fmtTemp(85, 'F')).toBe('185 °F');
    expect(fmtTemp(0, 'F')).toBe('32 °F');
    expect(fmtTemp(100, 'F')).toBe('212 °F');
  });

  it('formats Celsius without converting', () => {
    expect(fmtTemp(85, 'C')).toBe('85 °C');
    expect(fmtTemp(71.4, 'C')).toBe('71 °C');
    expect(fmtTemp(71.6, 'C')).toBe('72 °C');
  });

  it('shows an em dash for a missing value', () => {
    expect(fmtTemp(null, 'C')).toBe('—');
  });
});

describe('fmtRpm', () => {
  it('adds thousands separators and the unit', () => {
    expect(fmtRpm(2400)).toBe('2,400 RPM');
    expect(fmtRpm(3240)).toBe('3,240 RPM');
    expect(fmtRpm(620)).toBe('620 RPM');
  });

  it('shows an em dash for a missing value', () => {
    expect(fmtRpm(null)).toBe('—');
  });
});

describe('fmtDuration', () => {
  it('formats five and a half hours', () => {
    expect(fmtDuration(19800)).toBe('5h 30m');
  });

  it('formats seconds, minutes and whole hours', () => {
    expect(fmtDuration(9)).toBe('9s');
    expect(fmtDuration(59)).toBe('59s');
    expect(fmtDuration(60)).toBe('1m');
    expect(fmtDuration(90)).toBe('1m');
    expect(fmtDuration(3540)).toBe('59m');
    expect(fmtDuration(3600)).toBe('1h');
    expect(fmtDuration(7200)).toBe('2h');
    expect(fmtDuration(3660)).toBe('1h 1m');
  });

  it('formats days', () => {
    expect(fmtDuration(86400)).toBe('1d');
    expect(fmtDuration(90000)).toBe('1d 1h');
    expect(fmtDuration(198000)).toBe('2d 7h');
  });

  it('shows an em dash for a missing value and never goes negative', () => {
    expect(fmtDuration(null)).toBe('—');
    expect(fmtDuration(-5)).toBe('0s');
  });
});

describe('fmtPct', () => {
  it('formats a percentage', () => {
    expect(fmtPct(45)).toBe('45 %');
    expect(fmtPct(45.6)).toBe('46 %');
    expect(fmtPct(null)).toBe('—');
  });
});

describe('ruleLabel', () => {
  it('has a human label for every rule the backend emits', () => {
    expect(RULE_LABELS).toEqual({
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
    });
  });

  it('falls back to the raw rule for an unknown rule', () => {
    expect(ruleLabel('fan_stuck')).toBe('Fan stuck');
    expect(ruleLabel('brand_new_rule')).toBe('brand_new_rule');
  });
});

describe('shortBoardLabel', () => {
  it('drops the temperature suffixes from the board sensor names', () => {
    expect(shortBoardLabel('DIMMA1_Temp')).toBe('DIMMA1');
    expect(shortBoardLabel('PCIE01 Temp')).toBe('PCIE01');
    expect(shortBoardLabel('TR1 Temperature')).toBe('TR1');
    expect(shortBoardLabel('LAN Temp')).toBe('LAN');
    expect(shortBoardLabel('CPU Package Temp')).toBe('CPU Package');
  });
});
