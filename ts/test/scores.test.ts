import { describe, expect, it } from "vitest";
import type { Point } from "../src/shared.js";
import { SCORES, besideVendors, hrMax, loadAverages, type SleepNight, type Workout } from "../src/scores.js";

// Hand-computed fixtures for each open score, version 1. D is the day being scored.
const D = "2026-03-31";
const DAY = 86_400_000;
const ago = (n: number) => new Date(Date.parse(`${D}T00:00:00Z`) - n * DAY).toISOString().slice(0, 10);
const at = (n: number, value: number, source = "oura"): Point => ({ date: ago(n), value, source });
const scoreOf = (id: string) => SCORES.find((s) => s.id === id)!;

const recovery = scoreOf("recovery.selftrials");
const sleep = scoreOf("sleep_score.selftrials");
const load = scoreOf("load.selftrials");

describe("recovery: last 7 nights of HRV and resting heart rate against the 60 days before", () => {
  // 31 nights from D−37 to D−7: ln HRV has mean 4.0 and SD exactly 0.1, resting HR mean 56 and SD exactly 1.
  const base = (source = "oura", nights = 31) => ({
    hrv: Array.from({ length: nights }, (_, i) => at(37 - i, Math.exp(i < 15 ? 4.1 : i < 30 ? 3.9 : 4.0), source)),
    rhr: Array.from({ length: nights }, (_, i) => at(37 - i, i < 15 ? 57 : i < 30 ? 55 : 56, source)),
  });
  const week = (hrv: number, rhr: number, skip: number[] = []) => {
    const days = [6, 5, 4, 3, 2, 1, 0].filter((n) => !skip.includes(n));
    return { hrv: days.map((n) => at(n, Math.exp(hrv))), rhr: days.map((n) => at(n, rhr)) };
  };
  const score = (b: ReturnType<typeof base>, w: ReturnType<typeof week>) =>
    recovery.compute({ series: { "hrv.rmssd.nightly": [...b.hrv, ...w.hrv], "hr.resting": [...b.rhr, ...w.rhr] } }, D);

  it("is 50 at your usual and moves 10 points for each half-SD", () => {
    expect(score(base(), week(4.1, 55))?.value).toBeCloseTo(70, 9);
    expect(score(base(), week(4.05, 56))?.value).toBeCloseTo(55, 9);
    expect(score(base(), week(3.8, 58, [5, 3]))?.value).toBeCloseTo(10, 9);
    expect(score(base(), week(4.1, 55))?.parts).toMatchObject({ hrv: expect.closeTo(1, 9), restingHr: expect.closeTo(-1, 9) });
  });

  it("has no value when an input or its baseline is missing", () => {
    const w = week(4.1, 55);
    expect(score(base(), { ...w, rhr: w.rhr.filter((p) => p.date !== D) })).toBeNull();
    expect(score(base("oura", 29), w)).toBeNull();
    expect(score(base("whoop"), w)).toBeNull();
    expect(score(base(), week(4.1, 55, [6, 5, 4]))).toBeNull();
  });

  it("holds between 0 and 100", () => {
    expect(score(base(), week(5, 40))?.value).toBe(100);
    expect(score(base(), week(3, 80))?.value).toBe(0);
  });
});

describe("sleep score: length 50, regularity 30, efficiency 20", () => {
  const night = (n: number, spans: [number, number][], tz = 0): SleepNight => ({ date: ago(n), tz, asleep: spans });
  // Minutes from noon the day before: 23:00 is 660, 07:00 is 1140.
  const regular = (skip: number[] = [], tzFrom = 99) =>
    [7, 6, 5, 4, 3, 2, 1, 0].filter((n) => !skip.includes(n)).map((n) => night(n, [[660, 1140]], n <= tzFrom ? 60 : 0));
  const day = (duration: number, efficiency: number | null) => ({
    "sleep.duration": [at(0, duration)],
    "sleep.efficiency": efficiency === null ? [] : [at(0, efficiency)],
  });

  it("scores the worked examples", () => {
    expect(sleep.compute({ series: day(390, 80), nights: regular() }, D)?.value).toBeCloseTo(41.6667 + 30 + 15, 3);
    const broken = regular().map((n) => (n.date === D ? { ...n, asleep: [[660, 900], [930, 1140]] as [number, number][] } : n));
    expect(sleep.compute({ series: day(390, 80), nights: broken }, D)?.value).toBeCloseTo(86.488, 2);
    const alternating = [7, 6, 5, 4, 3, 2, 1, 0].map((n) => night(n, [n % 2 ? [660, 1140] : [720, 1200]]));
    expect(sleep.compute({ series: day(600, 90), nights: alternating }, D)).toMatchObject({
      value: expect.closeTo(82.5, 6),
      parts: { length: expect.closeTo(37.5, 6), regularity: expect.closeTo(25, 6), efficiency: 20 },
    });
  });

  it("skips a pair across a time-zone change", () => {
    expect(sleep.compute({ series: day(390, 80), nights: regular([], 1) }, D)?.value).toBeCloseTo(86.6667, 3);
  });

  it("needs five of the last seven day-pairs and both of the night's numbers", () => {
    expect(sleep.compute({ series: day(390, 80), nights: regular([5, 3]) }, D)).toBeNull();
    expect(sleep.compute({ series: day(390, null), nights: regular() }, D)).toBeNull();
    expect(sleep.compute({ series: { "sleep.efficiency": [at(0, 80)] }, nights: regular() }, D)).toBeNull();
  });

  it("gives full marks for length from 7 to 9 hours, 7 to 8 from age 65", () => {
    const len = (d: number, ageBand?: string) => sleep.compute({ series: day(d, 85), nights: regular(), ageBand }, D)?.parts?.length;
    expect([200, 240, 330, 420, 540, 600, 660, 720].map((d) => len(d))).toEqual([0, 0, 25, 50, 50, 37.5, 25, 25]);
    expect(len(540, "65-69")).toBeCloseTo(50 - (25 * 60) / 180, 9);
  });
});

describe("load: minutes weighted by heart rate, plus steps beyond 5,000", () => {
  const w = (n: number, minutes: number, attrs: Workout["attrs"], source = "apple"): Workout => ({ date: ago(n), source, minutes, attrs });
  const history = [w(100, 30, { hr_max: 178 }), w(50, 30, { hr_max: 192 }), w(20, 30, { hr_max: 231 })];
  const day = (workouts: Workout[], steps: number | null, rhr: number | null = 52, ageBand = "30-34") =>
    load.compute(
      { series: { "steps.total": steps === null ? [] : [at(0, steps)], "hr.resting": rhr === null ? [] : [at(0, rhr)] }, workouts: [...history, ...workouts], ageBand },
      D,
    );

  it("scores the worked examples", () => {
    expect(day([w(0, 40, { hr_avg: 154 })], 9000)).toMatchObject({ value: 200, estimated: false });
    expect(day([w(0, 50, { sport: "running" })], 12500)).toMatchObject({ value: 225, estimated: true });
    expect(day([w(0, 30, { intensity: "hard" }, "oura"), w(0, 30, { hr_avg: 150 }, "apple")], 4200)?.value).toBe(90);
    expect(day([w(0, 60, { hr_avg: 88 })], 6000)?.value).toBe(10);
  });

  it("is zero on a worn rest day and missing when nothing was worn", () => {
    expect(day([], null)?.value).toBe(0);
    expect(day([], null, null)).toBeNull();
  });

  it("takes the larger of the age estimate and the highest reading seen, ignoring impossible ones", () => {
    expect(hrMax(history, D, "30-34")).toBe(192);
    expect(hrMax([], D, "50-54")).toBeCloseTo(171.6, 9);
    expect(hrMax([], D, "80+")).toBeCloseTo(208 - 0.7 * 82, 9);
    expect(hrMax([], D, null)).toBeNull();
    expect(load.compute({ series: { "hr.resting": [at(0, 50)] }, workouts: [w(0, 10, { hr_avg: 140 })], ageBand: "50-54" }, D)?.value).toBe(40);
  });

  it("averages the last week and the last six weeks, each with most days present", () => {
    const vals = [100, 0, 200, null, 50, 150, 100];
    const loads = vals.flatMap((v, i) => (v === null ? [] : [{ date: ago(6 - i), value: v }]));
    expect(loadAverages(loads, D)).toEqual({ recent: 100, usual: null });
    const six = Array.from({ length: 42 }, (_, i) => ({ date: ago(i), value: i < 14 ? 20 : 10 }));
    expect(loadAverages(six, D)).toEqual({ recent: 20, usual: (14 * 20 + 28 * 10) / 42 });
  });
});

describe("the scores in the registry", () => {
  it("are selftrials' own, versioned, and sit beside the vendors' scores", () => {
    expect(SCORES.map((s) => [s.id, s.version])).toEqual([
      ["sleep_score.selftrials", 1],
      ["recovery.selftrials", 1],
      ["load.selftrials", 1],
    ]);
    expect(sleep.vendors).toEqual(["sleep_score.oura", "sleep_performance.whoop", "sleep_score.garmin"]);
    expect(recovery.vendors).toEqual(["readiness.oura", "recovery.whoop", "body_battery.garmin"]);
    expect(load.vendors).toEqual(["strain.whoop", "activity_score.oura"]);
    expect(SCORES.map((s) => s.label)).toEqual(["selftrials sleep score", "selftrials recovery", "selftrials load"]);
  });

  it("give every score a method card with sources, honesty lines and a code link", () => {
    for (const s of SCORES) {
      expect(s.card.what.length, s.id).toBeGreaterThan(40);
      expect(s.card.assumes.length, s.id).toBeGreaterThan(40);
      expect(s.card.code.length, s.id).toBeGreaterThan(0);
      expect(s.card.sources.length, s.id).toBeGreaterThanOrEqual(3);
      expect(s.card.assumes, s.id).toMatch(/not a medical measure/i);
      expect(Object.keys(s.constants).length, s.id).toBeGreaterThan(3);
    }
  });
});

describe("the Score section's order", () => {
  it("puts each open score right after the vendor scores it sits beside, and the rest at the end", () => {
    const vendors = ["activity_score.oura", "readiness.oura", "sleep_score.oura"];
    expect(besideVendors(vendors, ["sleep_score.selftrials", "recovery.selftrials", "load.selftrials"])).toEqual([
      "activity_score.oura", "load.selftrials", "readiness.oura", "recovery.selftrials", "sleep_score.oura", "sleep_score.selftrials",
    ]);
    expect(besideVendors(["recovery.whoop", "sleep_performance.whoop", "strain.whoop"], ["recovery.selftrials", "load.selftrials"])).toEqual([
      "recovery.whoop", "recovery.selftrials", "sleep_performance.whoop", "strain.whoop", "load.selftrials",
    ]);
    expect(besideVendors([], ["load.selftrials"])).toEqual(["load.selftrials"]);
    expect(besideVendors(["body_battery.garmin", "sleep_score.garmin"], ["recovery.selftrials", "load.selftrials"])).toEqual([
      "body_battery.garmin", "recovery.selftrials", "sleep_score.garmin", "load.selftrials",
    ]);
    expect(besideVendors(["body_battery.garmin"], [])).toEqual(["body_battery.garmin"]);
  });
});
