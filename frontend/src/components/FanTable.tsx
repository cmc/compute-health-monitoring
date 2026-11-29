import type { Sensor, SummarySensor } from '../types';
import { fmtRpm } from '../format';
import { isFanFault } from '../zones';

const MAX_RPM = 5000;

export interface FanTableProps {
  /** Present chassis fans only, in display order. */
  fans: readonly Sensor[];
  summary: ReadonlyMap<number, SummarySensor>;
  frozen: boolean;
  selected: ReadonlySet<number>;
  onToggle: (sensorId: number) => void;
  /** Header for the min–max column's range, e.g. "72 h". */
  rangeLabel?: string;
}

function faultBadge(sensor: Sensor): string | null {
  if (sensor.open_event?.rule === 'fan_dead') return 'DEAD';
  if (sensor.open_event?.rule === 'fan_stuck') return 'STUCK';
  if (isFanFault(sensor)) return 'DEAD';
  return null;
}

/** RPM without the unit; the column headers carry it. */
function bareRpm(rpm: number | null): string {
  return fmtRpm(rpm).replace(' RPM', '');
}

function rangeText(summary: SummarySensor | null): string {
  if (!summary) return '—';
  // Compact enough for the 340 px cooling column: "1,850–2,400".
  return `${bareRpm(summary.min)}–${bareRpm(summary.max)}`;
}

/**
 * The chassis fan table on the right of the GPU table. Only fans the BMC
 * reports as present appear. A faulted fan turns red with its STUCK/DEAD
 * badge; the last column is its min–max over the selected range.
 */
export function FanTable({
  fans,
  summary,
  frozen,
  selected,
  onToggle,
  rangeLabel = '72 h',
}: FanTableProps) {
  return (
    <table className="fan-table">
      <colgroup>
        <col style={{ width: '27%' }} />
        <col style={{ width: '40%' }} />
        <col style={{ width: '33%' }} />
      </colgroup>
      <thead>
        <tr>
          <th>Fan</th>
          <th>RPM</th>
          <th>{rangeLabel} min–max</th>
        </tr>
      </thead>
      <tbody>
        {fans.length === 0 ? (
          <tr>
            <td className="fan-empty" colSpan={3}>
              fans unavailable
            </td>
          </tr>
        ) : null}
        {fans.map((fan) => {
          const fault = isFanFault(fan);
          const badge = fault ? faultBadge(fan) : null;
          const entry = summary.get(fan.id) ?? null;
          const value = fan.value;
          const percent =
            value === null || !Number.isFinite(value)
              ? 0
              : Math.max(0, Math.min(100, (value / MAX_RPM) * 100));
          const classes = ['fan-row'];
          if (fault) classes.push('fault');
          if (selected.has(fan.id)) classes.push('sel');
          if (frozen && !fault) classes.push('frozen');

          return (
            <tr
              key={fan.id}
              className={classes.join(' ')}
              aria-pressed={selected.has(fan.id)}
              tabIndex={0}
              onClick={() => onToggle(fan.id)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
                  onToggle(fan.id);
                }
              }}
              title={`usual at this load: ${fan.learning ? 'learning' : fmtRpm(fan.baseline?.p50 ?? null)}${
                entry
                  ? ` · range min ${fmtRpm(entry.min)} · avg ${fmtRpm(entry.avg)} · max ${fmtRpm(entry.max)}`
                  : ' · no samples over this range yet'
              }`}
            >
              <td className="fan-name">{fan.label}</td>
              <td>
                <span className="fan-gauge-cell">
                  <span className="mini-bar" aria-hidden="true">
                    <span
                      className="mini-fill"
                      style={{
                        width: `${percent}%`,
                        background: fault ? 'var(--bad)' : 'var(--sky)',
                      }}
                    />
                  </span>
                  <span className="fan-rpm mono">{bareRpm(value)}</span>
                  {badge ? <span className="fan-badge">{badge}</span> : null}
                </span>
              </td>
              <td className="fan-range mono">{rangeText(entry)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
