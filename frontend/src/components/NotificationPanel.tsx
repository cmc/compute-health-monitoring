import { useEffect, useMemo, useState } from 'react';
import type { ThermalEvent } from '../types';
import { fmtDuration, ruleLabel } from '../format';
import { openEventCount } from '../notifications';

export interface NotificationPanelProps {
  /** Open and recent events over the selected range, plus the open poll. */
  events: ThermalEvent[];
  now: number;
  onAck: (id: number) => void;
  onShow: (event: ThermalEvent) => void;
}

function rank(event: ThermalEvent): number {
  if (event.end_ts === null) return event.acked_at === null ? 0 : 1;
  return 2;
}

/**
 * Header bell with a count of open events, opening a panel of open and recent
 * events. Acknowledging dims an entry without closing it; "show in chart"
 * plots its sensor and zooms to the event window.
 */
export function NotificationPanel({ events, now, onAck, onShow }: NotificationPanelProps) {
  const [open, setOpen] = useState(false);
  const openCount = openEventCount(events);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  const sorted = useMemo(
    () =>
      events
        .slice()
        .sort((a, b) => {
          const byRank = rank(a) - rank(b);
          return byRank !== 0 ? byRank : b.start_ts - a.start_ts;
        })
        .slice(0, 40),
    [events],
  );

  return (
    <div className="notif">
      <button
        type="button"
        className={`bell${openCount > 0 ? ' has' : ''}`}
        aria-label={`Notifications: ${openCount} open`}
        aria-expanded={open}
        title={openCount > 0 ? `${openCount} open event${openCount === 1 ? '' : 's'}` : 'No open events'}
        onClick={() => setOpen((value) => !value)}
      >
        <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
          <path
            d="M8 1.6a3.5 3.5 0 0 1 3.5 3.5v2.1l1.3 2.2H3.2l1.3-2.2V5.1A3.5 3.5 0 0 1 8 1.6z"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.2"
            strokeLinejoin="round"
          />
          <path
            d="M6.4 12.1a1.7 1.7 0 0 0 3.2 0"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.2"
            strokeLinecap="round"
          />
        </svg>
        {openCount > 0 ? <span className="bell-count mono">{openCount > 9 ? '9+' : openCount}</span> : null}
      </button>

      {open ? (
        <>
          <button
            type="button"
            className="notif-backdrop"
            aria-label="Close notifications"
            onClick={() => setOpen(false)}
          />
          <div className="notif-panel" role="dialog" aria-label="Notifications">
            <div className="np-head">
              <span className="np-title">Notifications</span>
              <span className="np-sub mono">
                {openCount} open · {sorted.length} in range
              </span>
              <button type="button" className="abtn" onClick={() => setOpen(false)}>
                Close
              </button>
            </div>
            <div className="np-list">
              {sorted.length === 0 ? (
                <div className="np-empty">No events over this range.</div>
              ) : (
                sorted.map((event) => (
                  <div
                    key={event.id}
                    className={`np-ev sev-${event.severity}${event.end_ts !== null ? ' closed' : ''}${
                      event.acked_at !== null ? ' acked' : ''
                    }`}
                  >
                    <div className="np-row">
                      <span className={`np-dot sev-${event.severity}`} />
                      <span className="np-rule">{ruleLabel(event.rule)}</span>
                      <span className="np-host">{event.host}</span>
                      <span className="np-age mono">
                        {event.end_ts === null
                          ? `open ${fmtDuration(Math.max(0, now - event.start_ts))}`
                          : `for ${fmtDuration(event.end_ts - event.start_ts)}`}
                      </span>
                    </div>
                    <div className="np-msg">{event.message}</div>
                    <div className="np-acts">
                      {event.end_ts === null && event.acked_at === null ? (
                        <button type="button" className="abtn" onClick={() => onAck(event.id)}>
                          Acknowledge
                        </button>
                      ) : null}
                      {event.acked_at !== null ? <span className="np-tag">ACKED</span> : null}
                      {event.end_ts !== null ? <span className="np-tag">CLOSED</span> : null}
                      <button
                        type="button"
                        className="abtn"
                        onClick={() => {
                          onShow(event);
                          setOpen(false);
                        }}
                      >
                        Show in chart
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
