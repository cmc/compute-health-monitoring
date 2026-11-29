import { useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import type {
  GpuInfo,
  Sensor,
  SensorKind,
  SummarySensor,
  UnreachableGpu,
  Unit,
} from '../types';
import { fmtTemp } from '../format';
import { workloadLabel } from '../zones';
import {
  gpuColumnWidths,
  resetGpuColumnWidths,
  resizeColumnWidths,
  setGpuColumnWidths,
  useGpuColumnWidths,
} from '../columnWidths';
import { tempTextColor, ColorBand } from './ColorBand';

export interface GpuTableProps {
  host: string;
  /** Every sensor for this host (not only GPU sensors). */
  sensors: readonly Sensor[];
  gpus: readonly GpuInfo[];
  unreachable: readonly UnreachableGpu[];
  summary: ReadonlyMap<number, SummarySensor>;
  unit: Unit;
  frozen: boolean;
  selected: ReadonlySet<number>;
  /** Workload label → sensor ids, for a model pill click. */
  groupIds: ReadonlyMap<string, number[]>;
  onToggle: (sensorId: number) => void;
  onGroup: (ids: number[]) => void;
  /** Header for the range strip column, e.g. "72 h". */
  rangeLabel?: string;
}

interface GpuRow {
  index: number;
  sensors: Partial<Record<SensorKind, Sensor>>;
  info: GpuInfo | null;
  gone: UnreachableGpu | null;
}

const COLUMNS = 13;

function clampPercent(value: number, max: number): number {
  if (!(max > 0) || !Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, (value / max) * 100));
}

function round(value: number | null | undefined): number | null {
  return value === null || value === undefined || !Number.isFinite(value)
    ? null
    : Math.round(value);
}

function fmtNumber(value: number | null | undefined): string {
  const rounded = round(value);
  return rounded === null ? '—' : rounded.toLocaleString('en-US');
}

function fmtGb(mib: number | null | undefined): string {
  if (mib === null || mib === undefined || !Number.isFinite(mib)) return '—';
  return (mib / 1000).toFixed(1);
}

function displayTemp(celsius: number | null | undefined, unit: Unit): string {
  if (celsius === null || celsius === undefined || !Number.isFinite(celsius)) return '—';
  const value = unit === 'F' ? (celsius * 9) / 5 + 32 : celsius;
  return `${Math.round(value)}°`;
}

/** A temperature difference: °F scales by 9/5 without the 32 offset. */
function displayDelta(celsius: number | null | undefined, unit: Unit): string {
  if (celsius === null || celsius === undefined || !Number.isFinite(celsius)) return '—';
  const value = unit === 'F' ? (celsius * 9) / 5 : celsius;
  return `${Math.round(value)}°`;
}

function clockText(ts: number): string {
  const date = new Date(ts * 1000);
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}

interface BarProps {
  value: number | null | undefined;
  max: number | null | undefined;
  color?: string;
  title?: string;
}

/** A compact 0-based bar. It is decoration; the text beside it carries the value. */
function Bar({ value, max, color = 'var(--sky)', title }: BarProps) {
  const width =
    value === null || value === undefined || max === null || max === undefined
      ? 0
      : clampPercent(value, max);
  return (
    <span className="mini-bar" aria-hidden="true" title={title}>
      <span className="mini-fill" style={{ width: `${width}%`, background: color }} />
    </span>
  );
}

interface GaugeCellProps extends BarProps {
  text: string;
  tone?: string;
}

function GaugeCell({ text, tone, ...bar }: GaugeCellProps) {
  return (
    <span className="gauge-cell">
      <Bar {...bar} />
      <span className="gauge-text mono" style={tone ? { color: tone } : undefined}>
        {text}
      </span>
    </span>
  );
}

function throttleTone(label: string): 'pwr-cap' | 'severe' | 'other' {
  if (/PWR\s*CAP/i.test(label)) return 'pwr-cap';
  if (/THERMAL|SLOWDOWN|BRAKE/i.test(label)) return 'severe';
  return 'other';
}

function sensorMap(sensors: readonly Sensor[]): Map<number, Partial<Record<SensorKind, Sensor>>> {
  const map = new Map<number, Partial<Record<SensorKind, Sensor>>>();
  for (const sensor of sensors) {
    if (sensor.gpu_index === null || !sensor.kind.startsWith('gpu_')) continue;
    const entry = map.get(sensor.gpu_index) ?? {};
    entry[sensor.kind] = sensor;
    map.set(sensor.gpu_index, entry);
  }
  return map;
}

function buildRows(
  host: string,
  sensors: readonly Sensor[],
  gpus: readonly GpuInfo[],
  unreachable: readonly UnreachableGpu[],
): GpuRow[] {
  const live = sensorMap(sensors.filter((sensor) => sensor.host === host));
  const info = new Map(
    gpus.filter((gpu) => gpu.host === host).map((gpu) => [gpu.gpu_index, gpu]),
  );
  const gone = new Map(
    unreachable
      .filter((gpu) => gpu.host === host)
      .map((gpu) => [gpu.gpu_index, gpu]),
  );

  const indexes = new Set<number>([...live.keys(), ...info.keys(), ...gone.keys()]);
  return [...indexes]
    .sort((a, b) => a - b)
    .map((index) => ({
      index,
      sensors: live.get(index) ?? {},
      info: gone.has(index) ? null : (info.get(index) ?? null),
      gone: gone.get(index) ?? null,
    }));
}

function eventClass(sensor: Sensor | undefined): string {
  if (sensor?.open_event?.severity === 'critical') return 'ev-critical';
  if (sensor?.open_event?.severity === 'warning') return 'ev-warning';
  return '';
}

/** The core value's colour: an open event outranks the absolute threshold. */
function coreColor(sensor: Sensor): string {
  if (sensor.open_event?.severity === 'critical') return 'var(--bad)';
  if (sensor.open_event?.severity === 'warning') return 'var(--warn)';
  return tempTextColor(sensor.value);
}

/**
 * The per-server nvidia-smi table: one 26 px row per card, 13 columns in the
 * approved order. Live values come from /api/sensors; model, cap, pstate,
 * link width and the throttle mask come from /api/gpus and join by GPU index.
 */
export function GpuTable({
  host,
  sensors,
  gpus,
  unreachable,
  summary,
  unit,
  frozen,
  selected,
  groupIds,
  onToggle,
  onGroup,
  rangeLabel = '72 h',
}: GpuTableProps) {
  const rows = buildRows(host, sensors, gpus, unreachable);

  const widths = useGpuColumnWidths();
  const tableRef = useRef<HTMLTableElement>(null);
  const [dragging, setDragging] = useState<number | null>(null);

  /**
   * Drag a column edge. The move is measured in pixels against the table's
   * current width, so the stored fraction holds when the window is resized.
   */
  const beginResize = (index: number) => (event: ReactPointerEvent<HTMLSpanElement>) => {
    if (event.button !== 0) return;
    const table = tableRef.current;
    if (!table) return;
    const tableWidth = table.getBoundingClientRect().width;
    if (!(tableWidth > 0)) return;
    event.preventDefault();
    event.stopPropagation();

    const startX = event.clientX;
    const startWidths = gpuColumnWidths();
    setDragging(index);
    document.body.classList.add('col-resizing');

    const move = (moveEvent: PointerEvent) => {
      setGpuColumnWidths(
        resizeColumnWidths(startWidths, index, (moveEvent.clientX - startX) / tableWidth),
      );
    };
    const finish = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      document.body.classList.remove('col-resizing');
      setDragging(null);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', finish);
  };

  const nudge = (index: number, direction: number) =>
    setGpuColumnWidths(resizeColumnWidths(gpuColumnWidths(), index, direction * 0.015));

  const headers = [
    'GPU',
    'Model',
    'Core °C',
    'To slowdown',
    'Blower',
    'Power / cap',
    'GPU · mem load',
    'VRAM',
    'SM clock',
    'Held back by',
    'PCIe',
    'P',
    rangeLabel,
  ];

  return (
    <table className="gpu-table" ref={tableRef}>
      <colgroup>
        {widths.map((width, index) => (
          <col key={index} style={{ width: `${width * 100}%` }} />
        ))}
      </colgroup>
      <thead>
        <tr>
          {headers.map((label, index) => (
            <th key={label} className={dragging === index ? 'resizing' : undefined}>
              {label}
              <span
                className="col-resize"
                role="separator"
                aria-orientation="vertical"
                aria-label={`Resize the ${label} column`}
                title="Drag to resize · double-click to reset all columns"
                tabIndex={0}
                onPointerDown={beginResize(index)}
                onDoubleClick={(event) => {
                  event.preventDefault();
                  event.stopPropagation();
                  resetGpuColumnWidths();
                }}
                onKeyDown={(event) => {
                  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                  event.preventDefault();
                  nudge(index, event.key === 'ArrowLeft' ? -1 : 1);
                }}
              />
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.length === 0 ? (
          <tr>
            <td className="gpu-empty" colSpan={COLUMNS}>
              no GPU sensors
            </td>
          </tr>
        ) : null}
        {rows.map((row) => {
          if (row.gone) {
            const gone = row.gone;
            return (
              <tr
                key={row.index}
                className={`gpu-row unreachable${frozen ? ' frozen' : ''}`}
                data-gpu={row.index}
                title={`GPU${gone.gpu_index} ${gone.bus_id} — unreachable for ${clockText(
                  gone.since_ts,
                )}`}
              >
                <td colSpan={COLUMNS}>
                  GPU{gone.gpu_index} · unreachable since {clockText(gone.since_ts)} · bus{' '}
                  {gone.bus_id}
                </td>
              </tr>
            );
          }

          const core = row.sensors.gpu_core;
          const tlimit = row.sensors.gpu_tlimit;
          const blower = row.sensors.gpu_fan_pct;
          const power = row.sensors.gpu_power;
          const util = row.sensors.gpu_util;
          const memUtil = row.sensors.gpu_mem_util;
          const vram = row.sensors.gpu_vram;
          const smClock = row.sensors.gpu_sm_clock;
          const info = row.info;

          const label = workloadLabel(core?.workload);

          const cap = info?.power_limit_w ?? null;
          const vramTotal = info?.vram_total_mib ?? null;
          const clockMax = info?.sm_clock_max_mhz ?? null;
          const throttle = info?.throttle ?? null;
          const pstate = info?.pstate ?? null;
          const pcie =
            info?.pcie_gen !== null &&
            info?.pcie_gen !== undefined &&
            info?.pcie_width !== null &&
            info?.pcie_width !== undefined
              ? `${info.pcie_gen}×${info.pcie_width}`
              : '—';
          const pcieAmber =
            info?.pcie_width !== null &&
            info?.pcie_width !== undefined &&
            info.pcie_width < 16 &&
            (pstate === 'P0' || pstate === 'P1');

          const selectedRow = core ? selected.has(core.id) : false;
          const classes = ['gpu-row'];
          if (selectedRow) classes.push('sel');
          if (frozen) classes.push('frozen');
          const event = eventClass(core);
          if (event) classes.push(event);

          return (
            <tr
              key={row.index}
              className={classes.join(' ')}
              data-gpu={row.index}
              aria-pressed={core ? selectedRow : undefined}
              tabIndex={core ? 0 : undefined}
              onClick={() => {
                if (core) onToggle(core.id);
              }}
              onKeyDown={(event) => {
                if (!core) return;
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
                  onToggle(core.id);
                }
              }}
            >
              <td className="gpu-id">
                <span className="mono">GPU{row.index}</span>
              </td>
              <td className="gpu-model">
                <button
                  type="button"
                  className="model-pill"
                  title={`${label} — click to plot these GPUs plus this host's present fans`}
                  onClick={(event) => {
                    event.stopPropagation();
                    onGroup(groupIds.get(label) ?? []);
                  }}
                >
                  {label}
                </button>
              </td>
              <td className="gpu-core">
                <span className="core-wrap">
                  <span
                    className="core-value mono"
                    style={{ color: core ? coreColor(core) : 'var(--tx3)' }}
                    title={`usual at this load: ${fmtTemp(core?.baseline?.p50 ?? null, unit)}`}
                  >
                    {displayTemp(core?.value, unit)}
                  </span>
                  {core?.learning ? (
                    <span className="learn-tag" title="learning this load (needs 6 h of samples)">
                      LEARN
                    </span>
                  ) : null}
                </span>
              </td>
              <td>
                <GaugeCell
                  value={tlimit?.value}
                  max={30}
                  color={
                    tlimit?.value !== null && tlimit?.value !== undefined && tlimit.value < 10
                      ? 'var(--bad)'
                      : tlimit?.value !== null && tlimit?.value !== undefined && tlimit.value < 20
                        ? 'var(--warn)'
                        : 'var(--sky)'
                  }
                  text={displayDelta(tlimit?.value, unit)}
                  tone={
                    tlimit?.value !== null && tlimit?.value !== undefined && tlimit.value < 10
                      ? 'var(--bad)'
                      : tlimit?.value !== null && tlimit?.value !== undefined && tlimit.value < 20
                        ? 'var(--warn)'
                        : undefined
                  }
                  title="margin to the slowdown temperature"
                />
              </td>
              <td>
                <GaugeCell
                  value={blower?.value}
                  max={100}
                  text={
                    blower?.value === null || blower?.value === undefined
                      ? '—'
                      : `${round(blower.value)}%`
                  }
                  title="blower speed"
                />
              </td>
              <td>
                <GaugeCell
                  value={power?.value}
                  max={cap}
                  text={`${fmtNumber(power?.value)} / ${fmtNumber(cap)} W`}
                  title="power draw and the card's power limit"
                />
              </td>
              <td>
                <GaugeCell
                  value={util?.value}
                  max={100}
                  text={`${round(util?.value) ?? '—'}% · ${round(memUtil?.value) ?? '—'}%`}
                  title="GPU utilisation · memory-controller utilisation"
                />
              </td>
              <td>
                <GaugeCell
                  value={vram?.value}
                  max={vramTotal}
                  color="var(--violet, #a78bfa)"
                  text={`${fmtGb(vram?.value)} / ${fmtGb(vramTotal)} GB`}
                  title="VRAM used and total (MiB / 1000)"
                />
              </td>
              <td>
                <GaugeCell
                  value={smClock?.value}
                  max={clockMax}
                  color="var(--ok)"
                  text={`${fmtNumber(smClock?.value)} / ${fmtNumber(clockMax)}`}
                  title="SM clock and the card's maximum (MHz)"
                />
              </td>
              <td className="gpu-throttle">
                {throttle === null ? (
                  <span className="thr-unknown" title="no nvidia-smi detail for this card">
                    —
                  </span>
                ) : throttle.length === 0 ? (
                  <span className="thr none">none</span>
                ) : (
                  throttle.map((entry) => (
                    <span key={entry} className={`thr ${throttleTone(entry)}`}>
                      {entry}
                    </span>
                  ))
                )}
              </td>
              <td className={`pcie${pcieAmber ? ' amber' : ''}`} title="PCIe link generation × width">
                {pcie}
              </td>
              <td className="pstate" title="nvidia-smi performance state">
                {pstate ?? '—'}
              </td>
              <td className="band-cell">
                <ColorBand
                  band={core ? summary.get(core.id)?.band : null}
                  kind="temp"
                  title={`core temperature over ${rangeLabel}`}
                />
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
