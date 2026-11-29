import { useEffect, useRef } from 'react';

type Stop = readonly [value: number, color: string];

const TEMP_STOPS: readonly Stop[] = [
  [32, '#1e40af'],
  [45, '#38bdf8'],
  [55, '#2dd4bf'],
  [63, '#a3e635'],
  [71, '#facc15'],
  [78, '#fb923c'],
  [84, '#f87171'],
  [90, '#ef4444'],
  [102, '#b91c1c'],
];

const RPM_STOPS: readonly Stop[] = [
  [600, '#172554'],
  [950, '#2563eb'],
  [1400, '#38bdf8'],
  [1900, '#2dd4bf'],
  [2500, '#a7f3d0'],
];

const PCT_STOPS: readonly Stop[] = [
  [0, '#172554'],
  [30, '#2563eb'],
  [55, '#38bdf8'],
  [75, '#facc15'],
  [90, '#fb923c'],
  [100, '#f87171'],
];

const DIM = '#16233a';

function rgb(hex: string): [number, number, number] {
  return [
    parseInt(hex.slice(1, 3), 16),
    parseInt(hex.slice(3, 5), 16),
    parseInt(hex.slice(5, 7), 16),
  ];
}

function mix(a: string, b: string, u: number): string {
  const [r1, g1, b1] = rgb(a);
  const [r2, g2, b2] = rgb(b);
  const at = (x: number, y: number) => Math.round(x + (y - x) * u);
  return `rgb(${at(r1, r2)},${at(g1, g2)},${at(b1, b2)})`;
}

function ramp(stops: readonly Stop[], value: number): string {
  if (!Number.isFinite(value)) return DIM;
  if (value <= stops[0][0]) return stops[0][1];
  for (let i = 1; i < stops.length; i += 1) {
    const [top, color] = stops[i];
    if (value <= top) {
      const [bottom, below] = stops[i - 1];
      return mix(below, color, (value - bottom) / Math.max(1e-9, top - bottom));
    }
  }
  return stops[stops.length - 1][1];
}

export type BandKind = 'temp' | 'rpm' | 'pct';

export function bandColor(kind: BandKind, value: number): string {
  if (kind === 'temp') return ramp(TEMP_STOPS, value);
  if (kind === 'rpm') return ramp(RPM_STOPS, value);
  return ramp(PCT_STOPS, value);
}

/** Text colours for a large tile value, mirroring the mock's thresholds. */
export function tempTextColor(value: number | null): string {
  if (value === null) return 'var(--tx3)';
  if (value >= 83) return 'var(--hot)';
  if (value >= 75) return 'var(--warn)';
  return 'var(--tx)';
}

export interface ColorBandProps {
  band?: readonly (number | null)[] | null;
  kind: BandKind;
  title?: string;
}

/**
 * One thin strip per tile: the colour of each summary bin over the selected
 * range (temperature ramp, fan-RPM ramp or blower-% ramp). Drawn on a canvas
 * because a 300-bin CSS gradient per tile is needlessly large.
 */
export function ColorBand({ band, kind, title }: ColorBandProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const draw = () => {
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (width <= 0 || height <= 0) return;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
        canvas.width = Math.round(width * dpr);
        canvas.height = Math.round(height * dpr);
      }
      const context = canvas.getContext('2d');
      if (!context) return;
      context.setTransform(dpr, 0, 0, dpr, 0, 0);
      context.clearRect(0, 0, width, height);

      const values = band ?? [];
      if (values.length === 0) {
        context.fillStyle = DIM;
        context.fillRect(0, 0, width, height);
        return;
      }
      const columnWidth = width / values.length;
      values.forEach((value, index) => {
        context.fillStyle = value === null ? DIM : bandColor(kind, value);
        context.fillRect(index * columnWidth, 0, columnWidth + 0.6, height);
      });
    };

    draw();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [band, kind]);

  return (
    <span className="t-strip" title={title}>
      <canvas ref={canvasRef} />
    </span>
  );
}
