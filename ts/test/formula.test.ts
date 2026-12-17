import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import type { Point } from "../src/shared.js";
import { FORMULA_LIMITS, evaluateFormula, parseFormula, plainNumber, type Formula } from "../src/formula.js";

const KNOWN = ["sleep.duration", "hrv.rmssd.nightly", "hr.resting", "steps.total", "readiness.oura", "sleep_score.oura"];
const DAY = 86_400_000;
const day = (i: number) => new Date(Date.parse("2026-01-01T00:00:00Z") + i * DAY).toISOString().slice(0, 10);
const pts = (values: (number | null)[], start = 0): Point[] =>
  values.flatMap((value, i) => (value === null ? [] : [{ date: day(start + i), value, source: "oura" }]));

function ok(text: string): Formula {
  const r = parseFormula(text, KNOWN);
  if (!r.ok) throw new Error(`${r.error.message} at ${r.error.at}`);
  return r.formula;
}
const err = (text: string) => {
  const r = parseFormula(text, KNOWN);
  if (r.ok) throw new Error(`expected an error for ${text}`);
  return r.error;
};
/** The formula's value on each of days 0..n-1, null where it has none. */
function run(text: string, series: Record<string, Point[]>, n: number, from = 0) {
  const out = new Map(evaluateFormula(ok(text), series, day(from), day(n - 1)).map((p) => [p.date, p.value]));
  return Array.from({ length: n - from }, (_, i) => out.get(day(from + i)) ?? null);
}

describe("parsing", () => {
  it("follows arithmetic precedence and reads left to right", () => {
    const at = (t: string) => run(t, {}, 1)[0];
    expect(at("1 + 2 * 3")).toBe(7);
    expect(at("(1 + 2) * 3")).toBe(9);
    expect(at("10 - 4 - 3")).toBe(3);
    expect(at("8 / 4 / 2")).toBe(1);
    expect(at("-2 * 3")).toBe(-6);
    expect(at("2 * -(1 + 1)")).toBe(-4);
    expect(at(".5 + 1.25")).toBe(1.75);
    expect(at("max(1, 4, 2) - min(3, 2)")).toBe(2);
  });

  it("lists the daily types a formula reads, once each", () => {
    expect(ok("hr.resting - lag(hr.resting, 7) + steps.total / 1000").inputs).toEqual(["hr.resting", "steps.total"]);
    expect(ok("avg(sleep_score.oura, 7)").inputs).toEqual(["sleep_score.oura"]);
  });

  it("knows how far back it has to look", () => {
    expect(ok("sleep.duration").lookback).toBe(0);
    expect(ok("avg(sleep.duration, 7)").lookback).toBe(6);
    expect(ok("lag(avg(sleep.duration, 7), 7)").lookback).toBe(13);
    expect(ok("z(hr.resting)").lookback).toBe(59);
  });
});

describe("errors point at the place", () => {
  it("names an unknown type and suggests the nearest one", () => {
    expect(err("sleep.durration / 60")).toMatchObject({ at: 0, end: 15, message: "There’s no data called “sleep.durration”. Did you mean sleep.duration?" });
    expect(err("1 + glucose.daily")).toMatchObject({ at: 4, end: 17 });
    expect(err("1 + glucose.daily").message).toMatch(/^There’s no data called “glucose.daily”\.$/);
  });

  it("names an unknown function", () => {
    expect(err("mean(sleep.duration, 7)")).toMatchObject({ at: 0, end: 4, message: "There is no function called “mean”. Try avg, median, z, lag, min or max." });
  });

  it("says what is missing and where", () => {
    expect(err("sleep.duration +")).toMatchObject({ at: 16, message: "Something is missing at the end: a number, a type or a function." });
    expect(err("(1 + 2")).toMatchObject({ at: 6, message: "A bracket is still open: add “)”." });
    expect(err("1 + 2)")).toMatchObject({ at: 5, end: 6, message: "This “)” has no “(” to close." });
    expect(err("1 2")).toMatchObject({ at: 2, end: 3, message: "Expected an operator (+ − × ÷) before “2”." });
    expect(err("sleep.duration $ 2")).toMatchObject({ at: 15, end: 16, message: "“$” can’t be used in a formula." });
    expect(err("")).toMatchObject({ at: 0, message: "Write a formula, for example avg(sleep.duration, 7) / 60." });
  });

  it("checks each function's arguments", () => {
    expect(err("avg(sleep.duration)")).toMatchObject({ at: 0, end: 19, message: "avg needs a type and a number of days, like avg(sleep.duration, 7)." });
    expect(err("avg(sleep.duration, 2.5)")).toMatchObject({ at: 20, end: 23, message: "The number of days must be a whole number from 1 to 90." });
    expect(err("lag(sleep.duration, steps.total)")).toMatchObject({ at: 20, end: 31 });
    expect(err("z(sleep.duration, 7)")).toMatchObject({ message: "z takes one value, like z(hr.resting)." });
    expect(err("min(sleep.duration)")).toMatchObject({ message: "min needs at least two values, like min(sleep.duration, 480)." });
  });

  it("refuses a division by zero written into the formula", () => {
    expect(err("sleep.duration / 0")).toMatchObject({ at: 15, end: 18, message: "Dividing by zero has no answer." });
    expect(err("sleep.duration / (1 - 1)")).toMatchObject({ at: 15, end: 24 });
  });

  it("limits length, depth and window", () => {
    expect(FORMULA_LIMITS).toEqual({ length: 300, depth: 12, window: 90, lookback: 365 });
    expect(err(`1${" + 1".repeat(80)}`)).toMatchObject({ at: 300, message: "Formulas can be at most 300 characters." });
    expect(err(`${"(".repeat(13)}1${")".repeat(13)}`)).toMatchObject({ at: 12, message: "This is nested too deeply: at most 12 levels." });
    expect(err("avg(sleep.duration, 91)")).toMatchObject({ at: 20, end: 22, message: "The number of days must be a whole number from 1 to 90." });
    expect(err("lag(lag(lag(lag(lag(sleep.duration, 90), 90), 90), 90), 90)")).toMatchObject({ at: 0, message: "This looks back more than 365 days." });
  });

  it("never runs code: no eval and no Function constructor in the language", () => {
    const src = readFileSync(path.resolve(__dirname, "../src/formula.ts"), "utf8");
    expect(src).not.toMatch(/\beval\s*\(|new Function|Function\s*\(/);
    expect(err("constructor")).toMatchObject({ message: "There’s no data called “constructor”." });
  });

  it("writes negative numbers with a true minus", () => {
    expect([plainNumber(-0.083), plainNumber(-25), plainNumber(1234.5), plainNumber(0.5)]).toEqual(["−0.08", "−25", "1,235", "0.5"]);
    expect(err("__proto__")).toMatchObject({ at: 0 });
  });
});

describe("evaluating on a record", () => {
  const sleep = pts([420, 480, null, 450, 400, 390]);
  const steps = pts([8000, null, 9000, 10000, 7000, 6000]);

  it("gives a value only on days that have every input, never a zero", () => {
    expect(run("sleep.duration / 60", { "sleep.duration": sleep }, 6)).toEqual([7, 8, null, 7.5, 400 / 60, 6.5]);
    expect(run("sleep.duration + steps.total / 1000", { "sleep.duration": sleep, "steps.total": steps }, 6)).toEqual([428, null, null, 460, 407, 396]);
    expect(run("sleep.duration", {}, 3)).toEqual([null, null, null]);
  });

  it("averages and takes medians over a trailing window that needs half its days", () => {
    expect(run("avg(sleep.duration, 3)", { "sleep.duration": sleep }, 6)).toEqual([null, 450, 450, 465, 425, 1240 / 3]);
    expect(run("median(sleep.duration, 4)", { "sleep.duration": sleep }, 6)).toEqual([null, 450, 450, 450, 450, 400]);
  });

  it("lags by whole days", () => {
    expect(run("sleep.duration - lag(sleep.duration, 1)", { "sleep.duration": sleep }, 6)).toEqual([null, 60, null, null, -50, -10]);
  });

  it("measures distance from the person's own usual range", () => {
    const hr = pts(Array.from({ length: 70 }, (_, i) => 50 + (i % 10)));
    const z = run("z(hr.resting)", { "hr.resting": hr }, 70);
    expect(z.slice(0, 13).every((v) => v === null)).toBe(true);
    expect(z[13]).not.toBeNull();
    // Day 69 (59): the last 60 days hold six of each 50..59, so median 54.5, p10 50, p90 59, spread (59 − 50) / 2.5631.
    expect(z[69]).toBeCloseTo((59 - 54.5) / (9 / 2.5631), 6);
    expect(run("z(hr.resting)", { "hr.resting": pts(Array(30).fill(55)) }, 30).every((v) => v === null)).toBe(true);
  });

  it("has no value on a day it would divide by zero", () => {
    expect(run("100 / (sleep.duration - 450)", { "sleep.duration": sleep }, 6)).toEqual([-100 / 30, 100 / 30, null, null, -2, -100 / 60]);
  });

  it("evaluates nested windows on the range asked for, reading further back as needed", () => {
    const long = pts(Array.from({ length: 20 }, (_, i) => i));
    expect(run("lag(avg(sleep.duration, 3), 2)", { "sleep.duration": long }, 20, 18)).toEqual([15, 16]);
  });
});
