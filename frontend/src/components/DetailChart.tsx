import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import * as echarts from 'echarts/core';
import { LineChart } from 'echarts/charts';
import {
  AxisPointerComponent,
  DataZoomComponent,
  GridComponent,
  MarkAreaComponent,
  TooltipComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { EChartsOption } from 'echarts';
import type {
  Sensor,
  SeriesResponse,
  ThermalEvent,
  Unit,
  View,
  WorkloadInterval,
} from '../types';
import { fmtPct, fmtRpm, fmtTemp, fmtWatts, ruleLabel } from '../format';
import {
  axisForSensor,
  axisPointerTimeLabel,
  buildLanes,
  chartLabel,
  displayValue,
  formatAxisTime,
  seriesColor,
  zoomPercents,
} from '../chart';
import type { Window } from '../selection';

echarts.use([
  LineChart,
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  MarkAreaComponent,
  AxisPointerComponent,
  CanvasRenderer,
]);

const AXIS_TEXT = '#7d8fa8';
const AXIS_LINE = '#1c2a40';
const GRID_LINE = 'rgba(148,163,184,0.09)';
const PLOT_BG = 'rgba(8,14,23,0.6)';
const LANE_HEIGHT = 11;
const LANE_GAP = 2;
const LANE_TOP = 4;

export interface DetailChartProps {
  series: SeriesResponse | null;
  sensors: Sensor[];
  selected: readonly number[];
  events: readonly ThermalEvent[];
  workloads: readonly WorkloadInterval[];
  view: View;
  unit: Unit;
  /** Requested range in unix seconds (the same window /api/series was asked for). */
  from: number;
  to: number;
  focus: Window | null;
  onToggleSensor: (sensorId: number) => void;
  onClearSelection: () => void;
  onClearFocus: () => void;
}

interface TooltipParam {
  seriesName?: string;
  axisValue?: number;
  value?: unknown;
  color?: string;
}

function formatPointValue(sensor: Sensor, value: number, unit: Unit): string {
  if (sensor.kind === 'fan_rpm') return fmtRpm(value);
  if (sensor.kind === 'gpu_power') return fmtWatts(value);
  if (sensor.kind === 'gpu_util' || sensor.kind === 'gpu_fan_pct' || sensor.kind === 'gpu_mem_util') {
    return fmtPct(value);
  }
  if (sensor.kind === 'gpu_vram') return `${(value / 1000).toFixed(1)} GB`;
  if (sensor.kind === 'gpu_sm_clock') return `${Math.round(value).toLocaleString('en-US')} MHz`;
  return fmtTemp(value, unit);
}

function markAreas(
  spans: Array<{ from: number; to: number | null }>,
  baseFrom: number,
  baseTo: number,
  color: string,
  border: string,
): unknown[] {
  return spans.flatMap((span) => {
    const from = Math.max(baseFrom, span.from);
    const to = Math.min(baseTo, span.to ?? baseTo);
    if (!(to > from)) return [];
    return [
      [
        { xAxis: from * 1_000, itemStyle: { color, borderColor: border, borderWidth: 1 } },
        { xAxis: to * 1_000 },
      ],
    ];
  });
}

export function DetailChart({
  series,
  sensors,
  selected,
  events,
  workloads,
  view,
  unit,
  from,
  to,
  focus,
  onToggleSensor,
  onClearSelection,
  onClearFocus,
}: DetailChartProps) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<ReturnType<typeof echarts.init> | null>(null);
  const zoomRef = useRef<{ start: number; end: number }>({ start: 0, end: 100 });
  const optionRef = useRef<EChartsOption>({});
  const clearFocusRef = useRef(onClearFocus);
  clearFocusRef.current = onClearFocus;
  const [maxed, setMaxed] = useState(false);
  const legendRef = useRef<HTMLDivElement | null>(null);
  const [hiddenChips, setHiddenChips] = useState(0);

  const sensorsById = useMemo(
    () => new Map(sensors.map((sensor) => [sensor.id, sensor])),
    [sensors],
  );
  // The 15 s sensor poll replaces every sensor object; the chart only depends
  // on these identity fields, so keep the picked array when they did not move.
  const pickedKey = useMemo(
    () =>
      selected
        .map((id) => {
          const sensor = sensorsById.get(id);
          return sensor
            ? `${sensor.id}:${sensor.host}:${sensor.kind}:${sensor.gpu_index ?? 'x'}:${
                sensor.label
              }:${sensor.learning ? 1 : 0}`
            : `?${id}`;
        })
        .join('|'),
    [selected, sensorsById],
  );
  const picked = useMemo(
    () =>
      selected
        .map((id) => sensorsById.get(id))
        .filter((sensor): sensor is Sensor => sensor !== undefined),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [pickedKey],
  );
  const lanes = useMemo(() => buildLanes(workloads, view), [workloads, view]);

  // Event bands follow the host view, like the workload lanes above them.
  const relevantEvents = events.filter(
    (event) =>
      (view === 'both' || event.host === view) &&
      event.start_ts < to &&
      (event.end_ts ?? to) > from,
  );
  const visibleEventsKey = relevantEvents
    .map((event) => `${event.id}:${event.start_ts}:${event.end_ts ?? 'open'}:${event.rule}:${event.severity}`)
    .join('|');
  const visibleEvents = useMemo(
    () => relevantEvents.slice().sort((a, b) => a.start_ts - b.start_ts),
    // Band geometry is fully described by the key; values/messages may churn.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [visibleEventsKey],
  );

  // The legend is one non-wrapping row; count the chips scrolled out of view so
  // the right edge can say "+N hidden" instead of wrapping to a second row.
  useEffect(() => {
    const node = legendRef.current;
    if (!node) return;
    const measure = () => {
      const chips = [...node.querySelectorAll<HTMLElement>('[data-legend-chip]')];
      const bounds = node.getBoundingClientRect();
      // The sticky "+N hidden" tag sits above the chips it reports; measure
      // against its left edge so the count matches what is actually covered.
      const more = node.querySelector<HTMLElement>('.chip-more');
      const limit = more ? more.getBoundingClientRect().left - 4 : bounds.right + 1;
      let hidden = 0;
      for (const chip of chips) {
        const rect = chip.getBoundingClientRect();
        if (rect.width > 0 && (rect.left < bounds.left - 1 || rect.right > limit)) {
          hidden += 1;
        }
      }
      setHiddenChips(hidden);
    };
    measure();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null;
    observer?.observe(node);
    window.addEventListener('resize', measure);
    node.addEventListener('scroll', measure, { passive: true });
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
      node.removeEventListener('scroll', measure);
    };
  }, [pickedKey, visibleEvents.length, hiddenChips]);

  const axisIndex = useMemo(() => {
    const hasRpm = picked.some((sensor) => axisForSensor(sensor) === 'rpm');
    const hasOther = picked.some((sensor) => axisForSensor(sensor) === 'other');
    return { hasRpm, hasOther };
  }, [picked]);

  const option = useMemo<EChartsOption>(() => {
    const laneCount = lanes.length;
    const mainXAxis = laneCount;
    const tempAxis = laneCount;
    const rpmAxis = laneCount + 1;
    const otherAxis = laneCount + 2;
    const laneArea = laneCount > 0 ? LANE_TOP + laneCount * (LANE_HEIGHT + LANE_GAP) + 4 : 0;
    const mainTop = laneArea + 16;
    const right = axisIndex.hasOther ? 102 : 58;
    const fromMs = from * 1_000;
    const toMs = to * 1_000;
    const axisIndexes = Array.from({ length: laneCount + 1 }, (_, index) => index);

    const zoom = zoomRef.current;
    const grids: Array<{
      left: number;
      right: number;
      top: number;
      height?: number;
      bottom?: number;
      containLabel: boolean;
      show?: boolean;
    }> = [];
    for (let lane = 0; lane < laneCount; lane += 1) {
      grids.push({
        left: 52,
        right,
        top: LANE_TOP + lane * (LANE_HEIGHT + LANE_GAP),
        height: LANE_HEIGHT,
        containLabel: false,
      });
    }
    grids.push({ left: 48, right, top: mainTop, bottom: 54, containLabel: false, show: true });

    const xAxes: Array<Record<string, unknown>> = Array.from({ length: laneCount }, (_, index) => ({
      type: 'time' as const,
      gridIndex: index,
      min: fromMs,
      max: toMs,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { show: false },
      splitLine: { show: false },
      axisPointer: { show: false },
    }));
    xAxes.push({
      type: 'time' as const,
      gridIndex: mainXAxis,
      min: fromMs,
      max: toMs,
      axisLine: { lineStyle: { color: AXIS_LINE } },
      axisTick: { show: false },
      splitLine: { show: false },
      axisLabel: {
        color: AXIS_TEXT,
        fontFamily: 'ui-monospace, Menlo, monospace',
        fontSize: 9.5,
        hideOverlap: true,
        formatter: (value: number) => formatAxisTime(value),
      },
      axisPointer: { show: true, label: { formatter: axisPointerTimeLabel } },
    });

    const yAxes: Array<Record<string, unknown>> = lanes.map((lane, index) => ({
      type: 'category' as const,
      gridIndex: index,
      data: [lane.caption],
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { show: false },
      axisLabel: {
        color: lane.color,
        fontFamily: 'ui-monospace, Menlo, monospace',
        fontSize: 8,
        fontWeight: 700,
        margin: 6,
      },
    }));
    yAxes.push({
      type: 'value' as const,
      gridIndex: mainXAxis,
      name: unit === 'F' ? '°F' : '°C',
      nameTextStyle: { color: AXIS_TEXT, fontSize: 9, align: 'left' },
      scale: true,
      splitNumber: 5,
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: GRID_LINE } },
      axisLabel: {
        color: AXIS_TEXT,
        fontFamily: 'ui-monospace, Menlo, monospace',
        fontSize: 9.5,
        formatter: (value: number) => `${Math.round(value)}°`,
      },
    });
    yAxes.push({
      type: 'value' as const,
      gridIndex: mainXAxis,
      name: 'RPM',
      nameTextStyle: { color: AXIS_TEXT, fontSize: 9, align: 'right' },
      position: 'right',
      min: 0,
      scale: true,
      splitNumber: 5,
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { show: false },
      axisLabel: {
        color: AXIS_TEXT,
        fontFamily: 'ui-monospace, Menlo, monospace',
        fontSize: 9.5,
        formatter: (value: number) => Math.round(value).toLocaleString('en-US'),
      },
    });
    if (axisIndex.hasOther) {
      yAxes.push({
        type: 'value' as const,
        gridIndex: mainXAxis,
        name: '% / W',
        nameTextStyle: { color: AXIS_TEXT, fontSize: 9, align: 'right' },
        position: 'right',
        offset: 48,
        scale: true,
        splitNumber: 4,
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisLabel: {
          color: AXIS_TEXT,
          fontFamily: 'ui-monospace, Menlo, monospace',
          fontSize: 9,
        },
      });
    }

    const laneSeries = lanes.map((lane, index) => ({
      type: 'line' as const,
      name: `lane:${lane.key}`,
      xAxisIndex: index,
      yAxisIndex: index,
      data: [],
      silent: true,
      animation: false,
      tooltip: { show: false },
      markArea: {
        silent: true,
        itemStyle: { color: lane.color, opacity: 0.2, borderWidth: 0 },
        data: markAreas(
          lane.intervals,
          from,
          to,
          `${lane.color}66`,
          `${lane.color}00`,
        ),
      },
    }));

    const byId = new Map((series?.series ?? []).map((entry) => [entry.id, entry]));
    const lineSeries = picked.map((sensor) => {
      const axis = axisForSensor(sensor);
      const points = (byId.get(sensor.id)?.points ?? [])
        .map((point) => {
          const [ts, , , avg] = point;
          return [ts * 1_000, displayValue(avg, unit, sensor)] as [number, number];
        })
        .filter((point) => Number.isFinite(point[1]));
      return {
        type: 'line' as const,
        name: chartLabel(sensor),
        xAxisIndex: mainXAxis,
        yAxisIndex: axis === 'rpm' ? rpmAxis : axis === 'other' ? otherAxis : tempAxis,
        data: points,
        showSymbol: false,
        symbol: 'none',
        smooth: false,
        connectNulls: false,
        animation: false,
        lineStyle: { width: 1.7, color: seriesColor(sensor), cap: 'round' as const },
        itemStyle: { color: seriesColor(sensor) },
        emphasis: { focus: 'series' as const, lineStyle: { width: 2.6 } },
      };
    });

    const eventSeries = {
      type: 'line' as const,
      name: 'event windows',
      xAxisIndex: mainXAxis,
      yAxisIndex: tempAxis,
      data: [],
      silent: true,
      animation: false,
      tooltip: { show: false },
      markArea: {
        silent: true,
        itemStyle: { opacity: 1 },
        data: markAreas(
          visibleEvents.map((event) => ({ from: event.start_ts, to: event.end_ts })),
          from,
          to,
          'rgba(239,68,68,0.10)',
          'rgba(248,113,113,0.45)',
        ),
      },
    };

    const allSeries = [...laneSeries, ...lineSeries, eventSeries];
    const sensorByName = new Map(picked.map((sensor) => [chartLabel(sensor), sensor]));

    return {
      backgroundColor: 'transparent',
      animation: false,
      grid: grids,
      xAxis: xAxes,
      yAxis: yAxes,
      series: allSeries,
      dataZoom: [
        {
          type: 'inside',
          xAxisIndex: axisIndexes,
          start: zoom.start,
          end: zoom.end,
          filterMode: 'none',
          zoomOnMouseWheel: true,
          moveOnMouseMove: true,
        },
        {
          type: 'slider',
          xAxisIndex: axisIndexes,
          start: zoom.start,
          end: zoom.end,
          filterMode: 'none',
          bottom: 4,
          height: 16,
          borderColor: AXIS_LINE,
          backgroundColor: PLOT_BG,
          fillerColor: 'rgba(56,189,248,0.12)',
          handleStyle: { color: '#38bdf8', borderColor: '#38bdf8' },
          moveHandleStyle: { color: '#38bdf8' },
          dataBackground: {
            lineStyle: { color: '#2c3d5e' },
            areaStyle: { color: 'rgba(56,189,248,0.08)' },
          },
          selectedDataBackground: {
            lineStyle: { color: '#38bdf8' },
            areaStyle: { color: 'rgba(56,189,248,0.14)' },
          },
          textStyle: { color: AXIS_TEXT, fontSize: 9 },
          labelFormatter: (value: number) => formatAxisTime(value),
        },
      ],
      tooltip: {
        trigger: 'axis',
        axisPointer: {
          type: 'cross',
          lineStyle: { color: 'rgba(226,240,255,0.5)', type: 'dashed' },
          crossStyle: { color: 'rgba(226,240,255,0.35)', type: 'dashed' },
          label: {
            backgroundColor: '#182640',
            borderColor: '#2c3d5e',
            color: '#eef2f9',
            fontFamily: 'ui-monospace, Menlo, monospace',
            fontSize: 9,
          },
        },
        backgroundColor: 'rgba(8,14,24,0.97)',
        borderColor: '#33486a',
        textStyle: { color: '#eef2f9', fontSize: 10 },
        formatter: (raw: unknown) => {
          const params = (Array.isArray(raw) ? raw : [raw]) as TooltipParam[];
          const first = params.find((param) => param.axisValue !== undefined);
          const when = typeof first?.axisValue === 'number' ? formatAxisTime(first.axisValue) : '';
          const rows = params
            .filter((param) => param.seriesName && sensorByName.has(param.seriesName))
            .map((param) => {
              const sensor = sensorByName.get(param.seriesName as string)!;
              const point = Array.isArray(param.value) ? param.value : [];
              const value = typeof point[1] === 'number' ? point[1] : Number.NaN;
              return `<div class="tt-row"><span class="tt-sw" style="background:${seriesColor(
                sensor,
              )}"></span><span class="tt-lab">${chartLabel(sensor)}</span><span class="tt-val">${formatPointValue(
                sensor,
                value,
                unit,
              )}</span></div>`;
            });
          if (rows.length === 0) return `<div class="tt-time">${when}</div>`;
          return `<div class="tt-time">${when}</div>${rows.join('')}`;
        },
      },
    } as unknown as EChartsOption;
  }, [axisIndex, from, lanes, picked, series, to, unit, visibleEvents]);

  optionRef.current = option;

  // Create the ECharts instance once; jsdom has no measurable size, so wait for
  // the first real layout (ResizeObserver/window resize) before initialising.
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    let disposed = false;

    const readZoom = () => {
      const chart = chartRef.current;
      if (!chart) return;
      const option = chart.getOption() as { dataZoom?: Array<{ start?: number; end?: number }> };
      const zoom = option.dataZoom?.[0];
      if (zoom) {
        zoomRef.current = { start: zoom.start ?? 0, end: zoom.end ?? 100 };
      }
    };

    const ensure = () => {
      if (disposed) return;
      if (host.clientWidth < 2 || host.clientHeight < 2) return;
      if (!chartRef.current) {
        const chart = echarts.init(host, undefined, { renderer: 'canvas' });
        chartRef.current = chart;
        chart.setOption(optionRef.current);
        chart.on('dataZoom', readZoom);
        chart.on('dblclick', () => {
          zoomRef.current = { start: 0, end: 100 };
          chart.dispatchAction({ type: 'dataZoom', start: 0, end: 100 });
          clearFocusRef.current();
        });
      } else {
        chartRef.current.resize();
      }
    };

    ensure();
    const observer =
      typeof ResizeObserver !== 'undefined' ? new ResizeObserver(ensure) : null;
    observer?.observe(host);
    window.addEventListener('resize', ensure);
    return () => {
      disposed = true;
      observer?.disconnect();
      window.removeEventListener('resize', ensure);
      chartRef.current?.dispose();
      chartRef.current = null;
    };
  }, []);

  // Re-apply options on data changes. notMerge keeps removed series from
  // lingering; the dataZoom start/end is explicit so the zoom survives.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setOption(option, { notMerge: true, lazyUpdate: true });
  }, [option]);

  // A new requested window (range button, server rounding, event widening)
  // starts unzoomed; an active event focus below re-applies its own window.
  const previousWindow = useRef({ from, to });
  useEffect(() => {
    if (previousWindow.current.from !== from || previousWindow.current.to !== to) {
      previousWindow.current = { from, to };
      zoomRef.current = { start: 0, end: 100 };
      chartRef.current?.dispatchAction({ type: 'dataZoom', start: 0, end: 100 });
    }
  }, [from, to]);

  // ?event=... / "show in chart": zoom to the event window. Clearing focus
  // (dbl-click, reset button, range change) restores the whole range.
  const previousFocus = useRef<Window | null>(null);
  useEffect(() => {
    const chart = chartRef.current;
    if (focus) {
      const zoom = zoomPercents(focus.from, focus.to, from, to);
      zoomRef.current = zoom;
      chart?.dispatchAction({ type: 'dataZoom', start: zoom.start, end: zoom.end });
    } else if (previousFocus.current) {
      zoomRef.current = { start: 0, end: 100 };
      chart?.dispatchAction({ type: 'dataZoom', start: 0, end: 100 });
    }
    previousFocus.current = focus;
  }, [focus, from, to]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const id = window.requestAnimationFrame(() => chart.resize());
    return () => window.cancelAnimationFrame(id);
  }, [maxed]);

  const toggleMax = useCallback(() => setMaxed((value) => !value), []);

  return (
    <section className={`panel${maxed ? ' maxed' : ''}`} id="detail-panel">
      <div className="ph">
        <span className="ph-t">
          Detail
          <em> · {picked.length} series</em>
        </span>
        <span className="ph-hint">
          dual axis °C / RPM · workload lanes · shaded red = event window · drag the slider ·
          double-click resets
        </span>
        {focus ? <span className="zoomtag">zoomed to event · dbl-click reset</span> : null}
        <span className="ph-acts">
          {focus ? (
            <button type="button" className="abtn" onClick={onClearFocus}>
              Reset zoom
            </button>
          ) : null}
          {picked.length > 0 ? (
            <button type="button" className="abtn" onClick={onClearSelection}>
              Clear selection
            </button>
          ) : null}
          <button
            type="button"
            className="abtn"
            onClick={toggleMax}
            aria-pressed={maxed}
            title={maxed ? 'Restore the dashboard layout' : 'Maximize the chart'}
          >
            {maxed ? '⛶ Restore' : '⛶ Maximize'}
          </button>
        </span>
      </div>

      <div className="chart-box">
        <div ref={hostRef} className="echart" data-testid="detail-echart" />
        {picked.length === 0 ? (
          <div className="chart-empty">
            No series selected — pick a tile or a zone header above.
          </div>
        ) : null}
      </div>

      <div className="chart-legend" role="group" aria-label="Chart series" ref={legendRef}>
        {picked.map((sensor) => (
          <button
            key={sensor.id}
            type="button"
            className="chip"
            data-legend-chip
            aria-pressed
            title={`${chartLabel(sensor)} — click to hide`}
            onClick={() => onToggleSensor(sensor.id)}
          >
            <span className="chip-sw" style={{ background: seriesColor(sensor) }} />
            {chartLabel(sensor)}
            {sensor.learning ? <span className="chip-learn">learning</span> : null}
          </button>
        ))}
        {visibleEvents.length > 0 ? (
          <span className="chip chip-event" data-legend-chip title={`${visibleEvents.length} event window${visibleEvents.length === 1 ? '' : 's'} in this range`}>
            <span className="chip-sw chip-sw-event" />
            {visibleEvents.length} event window{visibleEvents.length === 1 ? '' : 's'}
            {visibleEvents.length === 1 ? ` · ${ruleLabel(visibleEvents[0].rule)}` : ''}
          </span>
        ) : null}
        {series === null && picked.length > 0 ? (
          <span className="chip-muted">loading series…</span>
        ) : null}
        {hiddenChips > 0 ? (
          <span className="chip chip-more" title={`${hiddenChips} more series scrolled out of view`}>
            +{hiddenChips} hidden
          </span>
        ) : null}
      </div>
    </section>
  );
}
