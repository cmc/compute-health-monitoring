import type {
  GpuInfo,
  Host,
  Sensor,
  Severity,
  SummarySensor,
  ThermalEvent,
  Unit,
} from '../types';
import { fmtDuration, hostLabel, ruleLabel, shortBoardLabel } from '../format';
import { zoneSelectionIds, type HostZones } from '../zones';
import { FanTable } from './FanTable';
import { GpuTable } from './GpuTable';

export interface ServerPanelProps {
  /** One host's workload zones in buildZones() order. */
  host: HostZones;
  hostInfo: Host;
  sensors: Sensor[];
  gpus: GpuInfo[];
  summary: ReadonlyMap<number, SummarySensor>;
  openEvents: readonly ThermalEvent[];
  unit: Unit;
  now: number;
  /** The API is unreachable: dim the cells like a stale host. */
  apiError: boolean;
  selected: ReadonlySet<number>;
  onToggle: (sensorId: number) => void;
  /** Clicking a model pill plots that run's cores plus the host's present fans. */
  onGroup: (ids: number[]) => void;
  /** The selected range as shown in column headers, e.g. "72 h". */
  rangeLabel?: string;
}

type HostSeverity = 'ok' | 'warm' | 'hot' | 'off';

const SEVERITY_RANK: Record<Severity, number> = { info: 0, warning: 1, critical: 2 };

function hostSeverity(
  hostInfo: Host,
  cores: Sensor[],
  cpuTemps: Sensor[],
  worst: ThermalEvent | null,
): HostSeverity {
  if (hostInfo.state === 'stale') return 'off';
  if (worst?.severity === 'critical') return 'hot';
  if (worst?.severity === 'warning') return 'warm';
  const maxCore = Math.max(...cores.map((sensor) => sensor.value ?? -Infinity), -Infinity);
  const maxCpu = Math.max(...cpuTemps.map((sensor) => sensor.value ?? -Infinity), -Infinity);
  if (maxCore >= 83 || maxCpu >= 85) return 'hot';
  if (maxCore >= 75 || maxCpu >= 78) return 'warm';
  return 'ok';
}

function pillText(hostInfo: Host, severity: HostSeverity): string {
  if (hostInfo.state === 'stale') return 'STALE';
  if (hostInfo.state === 'bmc') return 'BMC';
  if (severity === 'hot') return 'HOT';
  if (severity === 'warm') return 'WARM';
  return 'OK';
}

function pollText(hostInfo: Host, now: number, apiError: boolean): string {
  const age = hostInfo.last_poll_ts === null ? null : Math.max(0, now - hostInfo.last_poll_ts);
  if (hostInfo.state === 'stale') {
    return age === null
      ? 'stale — no successful poll yet'
      : `stale — no successful poll for ${fmtDuration(age)}`;
  }
  const path = hostInfo.last_path === 'ssh' ? 'SSH' : hostInfo.last_path === 'bmc' ? 'BMC' : 'no path';
  const via = hostInfo.state === 'bmc' ? `${path} (SSH down)` : path;
  if (apiError) {
    return `API unreachable · last poll ${age === null ? '—' : `${fmtDuration(age)} ago`} via ${via}`;
  }
  return `polled ${age === null ? '—' : `${fmtDuration(age)} ago`} via ${via}`;
}

function displayTemp(celsius: number | null | undefined, unit: Unit): string {
  if (celsius === null || celsius === undefined || !Number.isFinite(celsius)) return '—';
  const value = unit === 'F' ? (celsius * 9) / 5 + 32 : celsius;
  return `${Math.round(value)}°`;
}

/**
 * gpu_info rows from the host's last successful SSH poll. They carry that
 * poll's ts, so after a live SSH poll only rows stamped with last_poll_ts are
 * current; on BMC or a failed poll, the newest batch is the best known.
 */
function currentGpuInfo(hostInfo: Host, gpus: readonly GpuInfo[]): GpuInfo[] {
  const stamps = gpus
    .map((gpu) => gpu.updated_ts)
    .filter((ts): ts is number => ts !== null);
  if (stamps.length === 0) return [...gpus];
  const reference =
    hostInfo.last_path === 'ssh' && hostInfo.last_poll_ts !== null
      ? hostInfo.last_poll_ts
      : Math.max(...stamps);
  return gpus.filter((gpu) => gpu.updated_ts !== null && gpu.updated_ts >= reference);
}

/** "NVIDIA RTX … Workstation Edition" -> "RTX …". */
function shortModelName(name: string | null | undefined): string | null {
  if (!name) return null;
  const trimmed = name
    .replace(/^NVIDIA\s+/i, '')
    .replace(/\s*Workstation Edition\s*$/i, '')
    .trim();
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * One server: a compact header line (name, state, card model, power budget,
 * throttle summary, worst event, freshness) and a body split into the GPU
 * table and the chassis cooling column. Height follows the content, so a
 * server with more cards grows by exactly one 26 px row per card.
 */
export function ServerPanel({
  host,
  hostInfo,
  sensors,
  gpus,
  summary,
  openEvents,
  unit,
  now,
  apiError,
  selected,
  onToggle,
  onGroup,
  rangeLabel,
}: ServerPanelProps) {
  const hostSensors = sensors.filter((sensor) => sensor.host === hostInfo.name);
  const hostGpus = gpus.filter((gpu) => gpu.host === hostInfo.name);
  const cores = hostSensors.filter((sensor) => sensor.kind === 'gpu_core' && sensor.value !== null);
  const cpuTemps = hostSensors.filter((sensor) => sensor.kind === 'cpu_temp' && sensor.value !== null);

  const open = openEvents.filter(
    (event) => event.host === hostInfo.name && event.end_ts === null,
  );
  const worst =
    open.length === 0
      ? null
      : [...open].sort((a, b) => {
          const rank = SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity];
          return rank !== 0 ? rank : a.start_ts - b.start_ts;
        })[0];

  const severity = hostSeverity(hostInfo, cores, cpuTemps, worst);
  const frozenBase = apiError || hostInfo.state === 'stale';
  const gpuFrozen = frozenBase || hostInfo.state === 'bmc';

  const age = hostInfo.last_poll_ts === null ? null : Math.max(0, now - hostInfo.last_poll_ts);
  const freshTitle = pollText(hostInfo, now, apiError);
  const dotClass =
    apiError || hostInfo.state === 'stale'
      ? 'stale'
      : hostInfo.state === 'bmc'
        ? 'bmc'
        : 'live';

  const fallbackLine =
    hostInfo.state === 'stale'
      ? 'readings frozen'
      : hostInfo.state === 'fans_unavailable'
        ? 'fans unavailable'
        : hostInfo.state === 'bmc'
          ? 'GPU data via BMC'
          : 'no open events';

  const unreachable = host.zones.find((zone) => zone.kind === 'unavailable')?.unreachable ?? [];
  const goneIndexes = new Set(unreachable.map((gpu) => gpu.gpu_index));
  const current = currentGpuInfo(hostInfo, hostGpus).filter(
    (gpu) => !goneIndexes.has(gpu.gpu_index),
  );

  const sensorIndexes = new Set<number>();
  for (const sensor of hostSensors) {
    if (
      sensor.gpu_index !== null &&
      sensor.kind.startsWith('gpu_') &&
      !goneIndexes.has(sensor.gpu_index)
    ) {
      sensorIndexes.add(sensor.gpu_index);
    }
  }
  const gpuCount = current.length > 0 ? current.length : sensorIndexes.size;
  const model = shortModelName(hostGpus.find((gpu) => gpu.name)?.name);
  const modelText = model ? `${gpuCount} × ${model}` : `${gpuCount} × GPU`;

  const caps = current
    .map((gpu) => gpu.power_limit_w)
    .filter((value): value is number => value !== null && Number.isFinite(value));
  const capTotal = caps.reduce((sum, value) => sum + value, 0);
  const capText = caps.length > 0 ? `${Math.round(capTotal).toLocaleString('en-US')} W cap` : '— cap';
  const heldByCap = current.filter((gpu) => gpu.throttle.includes('PWR CAP')).length;

  const chassis = host.zones.find((zone) => zone.kind === 'chassis');
  const fans = (chassis?.sensors ?? []).filter(
    (sensor) => sensor.kind === 'fan_rpm' && sensor.present,
  );
  const cpu = hostSensors.find((sensor) => sensor.kind === 'cpu_temp' && sensor.value !== null) ?? null;
  const boards = hostSensors
    .filter((sensor) => sensor.kind === 'board_temp' && sensor.value !== null)
    .sort((a, b) => (b.value ?? -Infinity) - (a.value ?? -Infinity))
    .slice(0, 3);
  const boardText = boards
    .map((sensor) => `${shortBoardLabel(sensor.label)} ${displayTemp(sensor.value, unit)}`)
    .join(' · ');

  const groupIds = new Map<string, number[]>();
  for (const zone of host.zones) {
    if (zone.kind === 'gpu') groupIds.set(zone.label, zoneSelectionIds(zone, hostSensors));
  }

  return (
    <section
      className={`server-panel s-${severity}${frozenBase ? ' dimmed' : ''}`}
      data-host={host.host}
    >
      <div className="sp-head">
        <span className="sp-name">{hostLabel(hostInfo.name)}</span>
        <span className={`pill p-${severity}`}>{pillText(hostInfo, severity)}</span>
        <span className="sp-model" title={`${gpuCount} cards · ${model ?? 'model unknown'}`}>
          {modelText}
        </span>
        <span className="sp-cap mono" title="sum of every card's power limit">
          {capText}
        </span>
        {heldByCap > 0 ? (
          <span className="sp-held" title={`${heldByCap} GPU${heldByCap === 1 ? '' : 's'} reporting PWR CAP`}>
            {heldByCap} held by power cap
          </span>
        ) : null}
        <span
          className={`sp-event${worst ? ' anom' : ''}`}
          title={
            worst
              ? worst.message
              : hostInfo.state === 'stale'
                ? 'readings frozen — cannot verify'
                : 'the most severe open event on this host'
          }
        >
          {worst
            ? `⚠ ${ruleLabel(worst.rule)} · ${fmtDuration(Math.max(0, now - worst.start_ts))}`
            : fallbackLine}
        </span>
        <span className="sp-fresh" title={freshTitle}>
          <span className={`dot ${dotClass}`} />
          <span className="sp-age mono">
            {age === null ? 'waiting' : `${fmtDuration(age)} ago`}
          </span>
          <span className="sp-path">
            {hostInfo.last_path === 'ssh' ? 'SSH' : hostInfo.last_path === 'bmc' ? 'BMC' : '—'}
          </span>
        </span>
      </div>

      {host.zones.length === 0 ? (
        <div className="sp-empty">
          No sensors yet · {hostInfo.state === 'stale' ? 'waiting for the host' : 'learning'}
        </div>
      ) : (
        <div className="sp-body">
          <div className="sp-gpus">
            <GpuTable
              host={hostInfo.name}
              sensors={hostSensors}
              gpus={hostGpus}
              unreachable={unreachable}
              summary={summary}
              unit={unit}
              frozen={gpuFrozen}
              selected={selected}
              groupIds={groupIds}
              onToggle={onToggle}
              onGroup={onGroup}
              rangeLabel={rangeLabel}
            />
          </div>
          <aside className="sp-side">
            <FanTable
              fans={fans}
              summary={summary}
              frozen={frozenBase}
              selected={selected}
              onToggle={onToggle}
              rangeLabel={rangeLabel}
            />
            <div
              className="sp-note mono"
              title={
                cpu || boards.length > 0
                  ? [cpu?.label, ...boards.map((sensor) => sensor.label)].filter(Boolean).join(' · ')
                  : 'no CPU or board temperature yet'
              }
            >
              CPU {displayTemp(cpu?.value, unit)} · hottest board:{' '}
              {boardText.length > 0 ? boardText : '—'}
            </div>
          </aside>
        </div>
      )}
    </section>
  );
}
