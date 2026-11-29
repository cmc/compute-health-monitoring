import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
} from 'react';
import type { ThermalEvent } from '../types';
import { fmtDuration, ruleLabel } from '../format';
import {
  capToastItems,
  nextLastSeen,
  pickToastEvents,
  readLastSeen,
  writeLastSeen,
} from '../notifications';

const AUTO_FADE_MS = 20_000;
const FADE_TICK_MS = 1_000;
const MAX_VISIBLE = 5;

const EDGE_GAP_PX = 6;
/** Below this much room inside the visible chart, the stack becomes a pill. */
const MIN_STACK_ROOM_PX = 90;

export type ToastPlacement =
  | { mode: 'default' }
  | { mode: 'stack'; style: CSSProperties }
  | { mode: 'compact'; style: CSSProperties };

interface Box {
  top: number;
  right: number;
  bottom: number;
  height: number;
}

/**
 * Where the stack goes, from the detail chart's layout. Normally it is fixed
 * just above the chart legend (or the viewport bottom when the legend is
 * scrolled out of view), growing upward, capped at 45 % of the viewport or
 * the visible chart height, so it never covers a server panel. When less than
 * MIN_STACK_ROOM_PX of the chart is visible, it collapses to a pill placed in
 * document coordinates at the chart's top-right corner, which scrolls with
 * the chart and also stays clear of the panels.
 */
export function computeToastPlacement(
  panel: Box,
  legendTop: number | null,
  chartBox: Box | null,
  viewport: { width: number; height: number; scrollX: number; scrollY: number },
): ToastPlacement {
  const anchor = Math.min(legendTop ?? panel.bottom, viewport.height);
  const room = anchor - EDGE_GAP_PX - Math.max(panel.top, 0) - EDGE_GAP_PX;
  if (room >= MIN_STACK_ROOM_PX) {
    return {
      mode: 'stack',
      style: {
        bottom: Math.round(viewport.height - anchor + EDGE_GAP_PX),
        maxHeight: Math.round(Math.min(viewport.height * 0.45, room)),
      },
    };
  }
  const corner = chartBox ?? panel;
  return {
    mode: 'compact',
    style: {
      position: 'absolute',
      top: Math.round(corner.top + viewport.scrollY + EDGE_GAP_PX),
      right: Math.round(viewport.width - corner.right - viewport.scrollX + EDGE_GAP_PX),
      bottom: 'auto',
      maxHeight: Math.round(viewport.height * 0.45),
    },
  };
}

function useToastPlacement(active: boolean): ToastPlacement {
  const [placement, setPlacement] = useState<ToastPlacement>({ mode: 'default' });

  useLayoutEffect(() => {
    if (!active) return;
    const measure = () => {
      const panel = document.getElementById('detail-panel');
      const panelBox = panel?.getBoundingClientRect();
      let next: ToastPlacement = { mode: 'default' };
      if (panel && panelBox && panelBox.height > 0 && !panel.classList.contains('maxed')) {
        const legend = panel.querySelector('.chart-legend')?.getBoundingClientRect() ?? null;
        const chart = panel.querySelector('.chart-box')?.getBoundingClientRect() ?? null;
        next = computeToastPlacement(
          panelBox,
          legend && legend.height > 0 ? legend.top : null,
          chart && chart.height > 0 ? chart : null,
          {
            width: document.documentElement.clientWidth || window.innerWidth,
            height: window.innerHeight,
            scrollX: window.scrollX,
            scrollY: window.scrollY,
          },
        );
      }
      setPlacement((previous) =>
        JSON.stringify(previous) === JSON.stringify(next) ? previous : next,
      );
    };
    measure();
    const panel = document.getElementById('detail-panel');
    const observer =
      typeof ResizeObserver !== 'undefined' && panel ? new ResizeObserver(measure) : null;
    if (observer && panel) observer.observe(panel);
    if (observer) observer.observe(document.body);
    window.addEventListener('resize', measure);
    window.addEventListener('scroll', measure, { passive: true });
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure);
    };
  }, [active]);

  return placement;
}

const SEVERITY_ORDER: ThermalEvent['severity'][] = ['critical', 'warning', 'info'];

function worstSeverity(toasts: readonly ThermalEvent[]): ThermalEvent['severity'] {
  return SEVERITY_ORDER.find((level) => toasts.some((toast) => toast.severity === level)) ?? 'info';
}

interface ToastItem extends ThermalEvent {
  /** Epoch milliseconds when this toast was added; warning/info deadlines. */
  addedAt: number;
}

export interface ToastsProps {
  /** Open events from the 15 s poll. Toasts are picked by event id. */
  events: ThermalEvent[];
  now: number;
  onShow: (event: ThermalEvent) => void;
}

/**
 * In-page pop-ups. On load every open, unacknowledged event newer than
 * `localStorage.lastSeenEventId` appears once; warning and info fade 20 s after
 * they were added, critical stays until dismissed; at most five stack by
 * default, with a cap of 20 stored so a long shift cannot grow without bound.
 */
export function Toasts({ events, now, onShow }: ToastsProps) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [expanded, setExpanded] = useState(false);
  /** In compact mode, whether the pill has been opened into the full stack. */
  const [pillOpen, setPillOpen] = useState(false);
  const lastSeenRef = useRef<number | null>(null);

  useEffect(() => {
    if (events.length === 0) return;
    const lastSeen = lastSeenRef.current ?? readLastSeen();
    const fresh = pickToastEvents(events, lastSeen);
    const next = nextLastSeen(events, lastSeen);
    if (next > lastSeen) {
      lastSeenRef.current = next;
      writeLastSeen(next);
    }
    if (fresh.length > 0) {
      setToasts((previous) => {
        const ids = new Set(previous.map((toast) => toast.id));
        const addedAt = Date.now();
        const additions = fresh
          .filter((toast) => !ids.has(toast.id))
          .map((toast) => ({ ...toast, addedAt }));
        if (additions.length === 0) return previous;
        return capToastItems([...previous, ...additions]);
      });
    }
  }, [events]);

  // One tick for the whole stack: adding a toast does not restart anyone's
  // clock, so a warning added at t=15 s still disappears at t=35 s.
  const hasFading = toasts.some((toast) => toast.severity !== 'critical');
  useEffect(() => {
    if (!hasFading) return;
    const timer = window.setInterval(() => {
      const deadline = Date.now() - AUTO_FADE_MS;
      setToasts((previous) => {
        const next = previous.filter(
          (toast) => toast.severity === 'critical' || toast.addedAt > deadline,
        );
        return next.length === previous.length ? previous : next;
      });
    }, FADE_TICK_MS);
    return () => window.clearInterval(timer);
  }, [hasFading]);

  const dismiss = useCallback((id: number) => {
    setToasts((previous) => previous.filter((toast) => toast.id !== id));
  }, []);

  const dismissAll = useCallback(() => {
    setToasts([]);
    setExpanded(false);
  }, []);

  const placement = useToastPlacement(toasts.length > 0);

  if (toasts.length === 0) return null;

  const visible = expanded ? toasts : toasts.slice(0, MAX_VISIBLE);
  const style = placement.mode === 'default' ? undefined : placement.style;

  if (placement.mode === 'compact' && !pillOpen) {
    return (
      <div className="toasts compact" style={style} aria-live="polite" aria-label="Notifications">
        <button
          type="button"
          className={`toast-pill sev-${worstSeverity(toasts)}`}
          aria-expanded={false}
          onClick={() => setPillOpen(true)}
        >
          {toasts.length} alert{toasts.length === 1 ? '' : 's'}
        </button>
      </div>
    );
  }

  return (
    <div className="toasts" style={style} aria-live="polite" aria-label="Notifications">
      <div className="toast-tools">
        {placement.mode === 'compact' ? (
          <button type="button" className="toast-more" onClick={() => setPillOpen(false)}>
            Hide
          </button>
        ) : null}
        {toasts.length > MAX_VISIBLE ? (
          <button
            type="button"
            className="toast-more"
            aria-expanded={expanded}
            onClick={() => setExpanded((value) => !value)}
          >
            {expanded ? 'Collapse' : `+${toasts.length - MAX_VISIBLE} more`}
          </button>
        ) : null}
        <button type="button" className="toast-clear" onClick={dismissAll}>
          Dismiss all
        </button>
      </div>
      {visible.map((toast) => (
        <div key={toast.id} className={`toast sev-${toast.severity}`} role="status">
          <div className="toast-head">
            <span className={`toast-dot sev-${toast.severity}`} />
            <span className="toast-title">{ruleLabel(toast.rule)}</span>
            <span className="toast-host">{toast.host}</span>
            <span className="toast-age mono">
              {toast.end_ts === null
                ? fmtDuration(Math.max(0, now - toast.start_ts))
                : fmtDuration(toast.end_ts - toast.start_ts)}
            </span>
            <button
              type="button"
              className="toast-x"
              aria-label={`Dismiss ${ruleLabel(toast.rule)} on ${toast.host}`}
              onClick={() => dismiss(toast.id)}
            >
              ×
            </button>
          </div>
          <div className="toast-msg">{toast.message}</div>
          <div className="toast-acts">
            <button
              type="button"
              className="abtn"
              onClick={() => {
                onShow(toast);
                dismiss(toast.id);
              }}
            >
              Show in chart
            </button>
            {toast.severity === 'critical' ? (
              <span className="toast-note">stays until dismissed</span>
            ) : (
              <span className="toast-note">fades 20 s after arrival</span>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
