import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  GpuInfo,
  Host,
  RangeKey,
  Sensor,
  SeriesResponse,
  SummarySensor,
  ThermalEvent,
  UnreachableGpu,
  Unit,
  View,
  WorkloadInterval,
} from './types';
import { DEFAULT_RANGE } from './types';
import {
  ackEvent,
  fetchGpus,
  getEvents,
  getHosts,
  getOpenEvents,
  getSensors,
  getSeries,
  getSummary,
  getUnreachable,
  getWorkloads,
  isMockMode,
  rangeWindow,
} from './api';
import { buildZones } from './zones';
import {
  applyZoneSelection,
  buildUrlSearch,
  defaultSelectionIds,
  eventWindow,
  parseUrlState,
  rangeForWindow,
  selectionForEvent,
  toggleSensor as toggleSensorId,
  type UrlPatch,
  type Window,
} from './selection';
import { DetailChart } from './components/DetailChart';
import { Header } from './components/Header';
import { NotificationPanel } from './components/NotificationPanel';
import { ServerPanel } from './components/ServerPanel';
import { Toasts } from './components/Toasts';

const FAST_POLL_MS = 15_000;

/** "72h" -> "72 h", for table column headers. */
function rangeLabel(range: RangeKey): string {
  return `${range.slice(0, -1)} ${range.slice(-1)}`;
}
const SLOW_POLL_MS = 60_000;
const EVENT_LOOKBACK_S = 7 * 24 * 3600;

function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

const INITIAL_URL =
  typeof window !== 'undefined'
    ? parseUrlState(window.location.search)
    : { view: 'both' as View, range: DEFAULT_RANGE, unit: 'C' as Unit, event: null };

export default function App() {
  const [hosts, setHosts] = useState<Host[]>([]);
  const [sensors, setSensors] = useState<Sensor[]>([]);
  const [gpus, setGpus] = useState<GpuInfo[]>([]);
  const [unreachable, setUnreachable] = useState<UnreachableGpu[]>([]);
  const [openEvents, setOpenEvents] = useState<ThermalEvent[]>([]);
  const [rangeEvents, setRangeEvents] = useState<ThermalEvent[]>([]);
  const [workloads, setWorkloads] = useState<WorkloadInterval[]>([]);
  const [summary, setSummary] = useState<SummarySensor[]>([]);
  const [series, setSeries] = useState<SeriesResponse | null>(null);
  /** null means "the default set for this host view"; [] is an explicit empty chart. */
  const [selection, setSelection] = useState<number[] | null>(null);
  const [view, setView] = useState<View>(INITIAL_URL.view);
  const [range, setRange] = useState<RangeKey>(INITIAL_URL.range);
  const [unit, setUnit] = useState<Unit>(INITIAL_URL.unit);
  const [focusEventId, setFocusEventId] = useState<number | null>(INITIAL_URL.event);
  const [focusEvent, setFocusEvent] = useState<ThermalEvent | null>(null);
  const [focus, setFocus] = useState<Window | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const [now, setNow] = useState(nowSeconds);
  const [error, setError] = useState<string | null>(null);
  const [ackError, setAckError] = useState<string | null>(null);
  const ackErrorTimer = useRef<number | null>(null);

  const sample = isMockMode();
  const chartWindow = useMemo(() => rangeWindow(range), [range]);

  const patchUrl = useCallback((patch: UrlPatch) => {
    if (typeof window === 'undefined') return;
    const search = buildUrlSearch(window.location.search, patch);
    window.history.replaceState(
      null,
      '',
      `${window.location.pathname}${search}${window.location.hash}`,
    );
  }, []);

  // /api/hosts, /api/sensors, /api/unreachable and open events: every 15 s.
  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      try {
        const [nextHosts, nextSensors, nextGpus, nextUnreachable, nextEvents] =
          await Promise.all([
            getHosts(),
            getSensors(),
            fetchGpus().catch(() => null),
            getUnreachable(),
            getOpenEvents(),
          ]);
        if (cancelled) return;
        setHosts(nextHosts);
        setSensors(nextSensors);
        if (nextGpus !== null) setGpus(nextGpus);
        setUnreachable(nextUnreachable);
        setOpenEvents(nextEvents);
        setUpdatedAt(nowSeconds());
        setError(null);
      } catch (cause) {
        if (cancelled) return;
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    };

    void load();
    const timer = window.setInterval(() => void load(), FAST_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  // /api/summary: on range change and every 60 s (bands for the tiles).
  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      const { from, to } = rangeWindow(range);
      try {
        const response = await getSummary(from, to, 300);
        if (!cancelled) setSummary(response.sensors);
      } catch {
        // The fast poll owns the visible error state; summary retries in 60 s.
      }
    };

    void load();
    const timer = window.setInterval(() => void load(), SLOW_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [range]);

  // Event feed for the chart bands and notification panel, plus workload
  // lanes: on range change and every 60 s. Open events come from the fast poll.
  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      const { from, to } = rangeWindow(range);
      try {
        const [events, nextWorkloads] = await Promise.all([
          getEvents({ from, to }),
          getWorkloads(from, to),
        ]);
        if (cancelled) return;
        setRangeEvents(events);
        setWorkloads(nextWorkloads);
      } catch {
        // Keep the previous feed; the next tick retries.
      }
    };

    void load();
    const timer = window.setInterval(() => void load(), SLOW_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [range]);

  const defaultIds = useMemo(
    () => defaultSelectionIds(sensors, view, unreachable),
    [sensors, view, unreachable],
  );
  // The 15 s sensor poll produces a fresh id array; keep the previous one when
  // its contents are unchanged so the chart does not rebuild its option.
  const defaultKey = defaultIds.join(',');
  const stableDefaultIds = useMemo(
    () => defaultIds,
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [defaultKey],
  );
  const selectedKey = (selection ?? stableDefaultIds).join(',');
  const selectedIds = useMemo(
    () => selection ?? stableDefaultIds,
    // The joined key is the content identity of either source.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [selectedKey],
  );
  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);

  // /api/series: on selection/range change and every 60 s.
  useEffect(() => {
    if (selectedKey === '') {
      setSeries(null);
      return;
    }
    let cancelled = false;

    const load = async () => {
      const { from, to } = rangeWindow(range);
      try {
        const response = await getSeries(selectedIds, from, to, 2000);
        if (!cancelled) setSeries(response);
      } catch {
        // Retry on the next 60 s tick.
      }
    };

    void load();
    const timer = window.setInterval(() => void load(), SLOW_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
    // selectedIds follows selectedKey; the key keeps the effect stable across
    // the 15 s sensor snapshot refresh when the selection did not change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [range, selectedKey]);

  // Keep poll ages and event durations live without refetching.
  useEffect(() => {
    const timer = window.setInterval(() => setNow(nowSeconds()), 1_000);
    return () => window.clearInterval(timer);
  }, []);

  // The acknowledge error is transient; clear its header notice on unmount.
  useEffect(
    () => () => {
      if (ackErrorTimer.current !== null) {
        window.clearTimeout(ackErrorTimer.current);
        ackErrorTimer.current = null;
      }
    },
    [],
  );

  // Resolve a deep-linked event id, even when it is older than the range feed.
  const attemptedEvent = useRef<number | null>(null);
  useEffect(() => {
    if (focusEventId === null) return;
    if (focusEvent && focusEvent.id === focusEventId) return;
    const known =
      rangeEvents.find((event) => event.id === focusEventId) ??
      openEvents.find((event) => event.id === focusEventId);
    if (known) {
      setFocusEvent(known);
      return;
    }
    if (attemptedEvent.current === focusEventId) return;
    attemptedEvent.current = focusEventId;
    let cancelled = false;
    const to = nowSeconds();
    getEvents({ from: to - EVENT_LOOKBACK_S, to })
      .then((events) => {
        if (cancelled) return;
        const found = events.find((event) => event.id === focusEventId);
        if (found) setFocusEvent(found);
      })
      .catch(() => {
        // The range feed may still contain it on a later poll.
      });
    return () => {
      cancelled = true;
    };
  }, [focusEventId, focusEvent, rangeEvents, openEvents]);

  // Apply ?event= once the event and the sensor snapshot are both available.
  const appliedEvent = useRef<number | null>(null);
  useEffect(() => {
    if (!focusEvent || focusEvent.id !== focusEventId) return;
    if (appliedEvent.current === focusEvent.id) return;
    if (sensors.length === 0) return;
    appliedEvent.current = focusEvent.id;
    const ids = selectionForEvent(focusEvent, sensors);
    if (ids.length > 0) setSelection(ids);
    const at = nowSeconds();
    setFocus(eventWindow(focusEvent, at));
    const current = rangeWindow(range, at);
    if (focusEvent.start_ts < current.from) {
      const next = rangeForWindow(focusEvent.start_ts, focusEvent.end_ts ?? at, at);
      setRange(next);
      patchUrl({ range: next });
    }
  }, [focusEvent, focusEventId, sensors, range, patchUrl]);

  const summaryById = useMemo(
    () => new Map(summary.map((entry) => [entry.id, entry])),
    [summary],
  );
  const hostZones = useMemo(() => buildZones(sensors, unreachable), [sensors, unreachable]);

  const visibleHosts = useMemo(
    () => hosts.filter((host) => view === 'both' || host.name.toLowerCase() === view),
    [hosts, view],
  );

  const panelEvents = useMemo(() => {
    const merged = new Map<number, ThermalEvent>();
    for (const event of rangeEvents) merged.set(event.id, event);
    for (const event of openEvents) merged.set(event.id, event);
    return [...merged.values()];
  }, [rangeEvents, openEvents]);

  const toggleSensor = useCallback(
    (sensorId: number) => {
      setSelection((previous) => toggleSensorId(previous ?? stableDefaultIds, sensorId));
    },
    [stableDefaultIds],
  );

  const selectGroup = useCallback(
    (ids: number[]) => {
      // An unavailable group has no plottable series; clicking it must not
      // wipe the current chart selection.
      if (ids.length === 0) return;
      setSelection((previous) => applyZoneSelection(previous ?? stableDefaultIds, ids));
    },
    [stableDefaultIds],
  );

  const clearSelection = useCallback(() => setSelection([]), []);

  const changeView = useCallback(
    (next: View) => {
      setView(next);
      setSelection(null);
      patchUrl({ view: next });
    },
    [patchUrl],
  );

  const changeRange = useCallback(
    (next: RangeKey) => {
      setRange(next);
      setFocus(null);
      setFocusEventId(null);
      setSeries(null);
      patchUrl({ range: next, event: null });
    },
    [patchUrl],
  );

  const changeUnit = useCallback(
    (next: Unit) => {
      setUnit(next);
      patchUrl({ unit: next });
    },
    [patchUrl],
  );

  const clearFocus = useCallback(() => {
    setFocus(null);
    setFocusEventId(null);
    patchUrl({ event: null });
  }, [patchUrl]);

  const showEvent = useCallback(
    (event: ThermalEvent) => {
      const ids = selectionForEvent(event, sensors);
      if (ids.length > 0) setSelection(ids);
      setFocusEvent(event);
      setFocusEventId(event.id);
      const at = nowSeconds();
      setFocus(eventWindow(event, at));
      const current = rangeWindow(range, at);
      if (event.start_ts < current.from) {
        const next = rangeForWindow(event.start_ts, event.end_ts ?? at, at);
        setRange(next);
        patchUrl({ range: next, event: event.id });
      } else {
        patchUrl({ event: event.id });
      }
    },
    [sensors, range, patchUrl],
  );

  const acknowledge = useCallback((id: number) => {
    setAckError(null);
    if (ackErrorTimer.current !== null) {
      window.clearTimeout(ackErrorTimer.current);
      ackErrorTimer.current = null;
    }

    const stamp = nowSeconds();
    const mark = (events: ThermalEvent[]) =>
      events.map((event) => (event.id === id ? { ...event, acked_at: stamp } : event));
    setOpenEvents(mark);
    setRangeEvents(mark);
    setFocusEvent((previous) =>
      previous && previous.id === id ? { ...previous, acked_at: stamp } : previous,
    );

    void ackEvent(id).catch(() => {
      // The request failed: undo the optimistic ACK everywhere it was applied.
      const rollback = (events: ThermalEvent[]) =>
        events.map((event) => (event.id === id ? { ...event, acked_at: null } : event));
      setOpenEvents(rollback);
      setRangeEvents(rollback);
      setFocusEvent((previous) =>
        previous && previous.id === id ? { ...previous, acked_at: null } : previous,
      );
      setAckError(`Acknowledge failed for event ${id} — still unacknowledged`);
      ackErrorTimer.current = window.setTimeout(() => {
        setAckError(null);
        ackErrorTimer.current = null;
      }, 5_000);
    });
  }, []);

  return (
    <div className="app">
      <Header
        hosts={hosts.map((host) => host.name)}
        view={view}
        onView={changeView}
        range={range}
        onRange={changeRange}
        unit={unit}
        onUnit={changeUnit}
        sample={sample}
        updatedAt={updatedAt}
        now={now}
        error={error}
        notice={ackError}
      >
        <NotificationPanel
          events={panelEvents}
          now={now}
          onAck={acknowledge}
          onShow={showEvent}
        />
      </Header>

      {hosts.length === 0 ? (
        <div className="connect-state">
          <div className="connect-title">{error ? 'Cannot reach the API' : 'Connecting…'}</div>
          {error ? (
            <div className="connect-sub mono">
              {error} · retrying every 15 s ·{' '}
              <a href="?mock=1">view sample data</a>
            </div>
          ) : null}
        </div>
      ) : (
        visibleHosts.map((host) => {
          const group = hostZones.find((entry) => entry.host === host.name);
          return (
            <ServerPanel
              key={host.name}
              host={group ?? { host: host.name, zones: [] }}
              hostInfo={host}
              sensors={sensors}
              gpus={gpus}
              summary={summaryById}
              openEvents={panelEvents}
              unit={unit}
              now={now}
              apiError={error !== null}
              selected={selectedSet}
              onToggle={toggleSensor}
              onGroup={selectGroup}
              rangeLabel={rangeLabel(range)}
            />
          );
        })
      )}

      <DetailChart
        series={series}
        sensors={sensors}
        selected={selectedIds}
        events={panelEvents}
        workloads={workloads}
        view={view}
        unit={unit}
        from={series?.from ?? chartWindow.from}
        to={series?.to ?? chartWindow.to}
        focus={focus}
        onToggleSensor={toggleSensor}
        onClearSelection={clearSelection}
        onClearFocus={clearFocus}
      />

      <Toasts events={openEvents} now={now} onShow={showEvent} />
    </div>
  );
}
