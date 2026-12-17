import type { Point } from "./shared.js";

// The usual-range maths every metric shares, kept free of server imports so a formula can use it in the browser.

/** How a usual range is drawn: the last `window` days, shown once `min` days have data, provisional until `full`. */
export type UsualSpec = { window: number; min: number; full: number };
export const USUAL: UsualSpec = { window: 60, min: 14, full: 30 };

const DAY_MS = 86_400_000;
export const dayIndex = (iso: string) => Math.round(Date.parse(`${iso}T00:00:00Z`) / DAY_MS);
export const isoOf = (d: number) => new Date(d * DAY_MS).toISOString().slice(0, 10);

/** Values from `from` to `to` days before `end` (`to` excluded). */
export function within(points: Pick<Point, "date" | "value">[], end: string, from: number, to: number): number[] {
  const e = dayIndex(end);
  return points.filter((p) => e - dayIndex(p.date) >= from && e - dayIndex(p.date) < to).map((p) => p.value);
}

export const sorted = (xs: number[]) => [...xs].sort((a, b) => a - b);
export const median = (xs: number[]) => {
  const s = sorted(xs);
  const m = s.length / 2;
  return s.length % 2 ? s[Math.floor(m)] : (s[m - 1] + s[m]) / 2;
};

export type Usual = { median: number; lo: number; hi: number; days: number; provisional: boolean; full: number; values: number[] };

/** The band of already-sorted values: median and 10th–90th percentile, or null below `min`. */
export function band(values: number[], spec: UsualSpec = USUAL): Usual | null {
  if (values.length < spec.min) return null;
  return {
    median: median(values),
    lo: values[Math.floor(0.1 * (values.length - 1))],
    hi: values[Math.ceil(0.9 * (values.length - 1))],
    days: values.length,
    provisional: values.length < spec.full,
    full: spec.full,
    values,
  };
}

/** The usual range: median and 10th–90th percentile of the window, or null until `min` days have data. */
export const usualRange = (points: Point[], end: string, spec: UsualSpec = USUAL): Usual | null => band(sorted(within(points, end, 0, spec.window)), spec);
