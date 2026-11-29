import type { ReactNode } from 'react';
import type { RangeKey, Unit, View } from '../types';
import { RANGE_KEYS, RANGE_HOURS } from '../types';
import { fmtDuration, hostLabel } from '../format';

export interface HeaderProps {
  /** Names from `/api/hosts`; the view selector is built from these. */
  hosts: readonly string[];
  view: View;
  onView: (view: View) => void;
  range: RangeKey;
  onRange: (range: RangeKey) => void;
  unit: Unit;
  onUnit: (unit: Unit) => void;
  sample: boolean;
  updatedAt: number | null;
  now: number;
  /** Fast-poll failure. Hosts may still be shown from the last good poll. */
  error: string | null;
  /** Transient action error, e.g. a failed acknowledge. */
  notice?: string | null;
  /** NotificationPanel lives here in Task 9. */
  children?: ReactNode;
}

export function Header({
  hosts,
  view,
  onView,
  range,
  onRange,
  unit,
  onUnit,
  sample,
  updatedAt,
  now,
  error,
  notice,
  children,
}: HeaderProps) {
  const age = updatedAt === null ? null : Math.max(0, now - updatedAt);
  const stale = error !== null;

  const snapshot = sample
    ? 'sample fixture'
    : stale
      ? 'API unreachable · showing last readings'
      : 'live';

  return (
    <header>
      <h1>
        The<span className="title-thermal">rmal</span> One Page to Rule Them All
      </h1>
      <span className={`badge ${sample ? 'badge-sample' : stale ? 'badge-stale' : 'badge-live'}`}>
        {sample ? 'Sample' : stale ? 'STALE' : 'Live'}
      </span>

      <span className="hdr-label">View</span>
      <div className="seg" role="group" aria-label="Host view">
        {['both', ...hosts].map((value) => (
          <button
            key={value}
            type="button"
            className={view === value ? 'on' : undefined}
            aria-pressed={view === value}
            onClick={() => onView(value)}
          >
            {value === 'both' ? 'Both' : hostLabel(value)}
          </button>
        ))}
      </div>

      <span className="hdr-label">Range</span>
      <div className="seg" role="group" aria-label="Chart range">
        {RANGE_KEYS.map((key) => (
          <button
            key={key}
            type="button"
            className={range === key ? 'on' : undefined}
            aria-pressed={range === key}
            onClick={() => onRange(key)}
            title={`Show the last ${RANGE_HOURS[key]} hours`}
          >
            {key}
          </button>
        ))}
      </div>

      <span className="hdr-label">Unit</span>
      <div className="seg" role="group" aria-label="Temperature unit">
        <button type="button" className={unit === 'C' ? 'on' : undefined} aria-pressed={unit === 'C'} onClick={() => onUnit('C')}>
          °C
        </button>
        <button type="button" className={unit === 'F' ? 'on' : undefined} aria-pressed={unit === 'F'} onClick={() => onUnit('F')}>
          °F
        </button>
      </div>

      {children}

      <span className="snap mono">
        {notice ? (
          <span className="snap-error" role="status">
            {notice}
          </span>
        ) : null}
        {snapshot} ·{' '}
        {age === null ? 'waiting for first poll' : `updated ${fmtDuration(age)} ago`}
      </span>
    </header>
  );
}
