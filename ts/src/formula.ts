import type { Point } from "./shared.js";
import { USUAL, band, dayIndex, isoOf, median, sorted } from "./usual.js";

// The custom-metric language: numbers, daily type names, + − × ÷, brackets and six functions over a person's own days.
// It is parsed into a tree and walked; nothing in a formula is ever run as code. Safe to load in the browser.

export const FORMULA_LIMITS = { length: 300, depth: 12, window: 90, lookback: 365 };
export const FUNCTIONS = ["avg", "median", "z", "lag", "min", "max"] as const;
type Fn = (typeof FUNCTIONS)[number];

/** The language in plain words, for the editor and every formula's page. */
export const FORMULA_HELP: [string, string][] = [
  ["sleep.duration", "the name of some of your data: that day’s value, as on your Data page"],
  ["+ - * / ( )", "add, subtract, multiply and divide, multiplying and dividing first; × and ÷ work too"],
  ["avg(x, 7)", "the mean of x over the last 7 days, once half of them have a value"],
  ["median(x, 7)", "the middle value of x over the last 7 days, the same way"],
  ["lag(x, 7)", "x as it was 7 days earlier"],
  ["z(x)", "how unusual x is for you, in standard deviations (SD): 0 is your median, and your usual range runs from about −1.3 to +1.3"],
  ["min(a, b), max(a, b)", "the smaller or larger of two or more values"],
];

/** A formula's value as people read it: whole from 100, one decimal from 10, else two. */
export const plainNumber = (v: number) =>
  v.toLocaleString("en-US", { maximumFractionDigits: Math.abs(v) >= 100 ? 0 : Math.abs(v) >= 10 ? 1 : 2 }).replace(/^-/, "−");

/** A robust standard deviation from the usual range: the 10th–90th percentile of a normal spans 2.5631 of them. */
export const Z_SPREAD = 2.5631;

type Span = { at: number; end: number };
export type FormulaError = { message: string } & Span;
type Shape =
  | { k: "num"; v: number }
  | { k: "type"; name: string }
  | { k: "neg"; e: Node }
  | { k: "bin"; op: "+" | "-" | "*" | "/"; l: Node; r: Node }
  | { k: "call"; fn: Fn; args: Node[]; days: number };
/** `back`: how many days before a day the node reads. */
type Node = Span & Shape & { back: number };
export type Formula = { text: string; tree: Node; inputs: string[]; lookback: number };

type Tok = Span & ({ t: "num"; v: number; s: string } | { t: "name"; s: string } | { t: "op"; s: "+" | "-" | "*" | "/" } | { t: "(" | ")" | "," | "end"; s: string });

class Fail extends Error {
  constructor(public e: FormulaError) {
    super(e.message);
  }
}
const fail = (message: string, at: number, end = at): never => {
  throw new Fail({ message, at, end });
};

const OPS: Record<string, "+" | "-" | "*" | "/"> = { "+": "+", "-": "-", "−": "-", "*": "*", "×": "*", "/": "/", "÷": "/" };

function tokenize(text: string): Tok[] {
  const out: Tok[] = [];
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (/\s/.test(c)) {
      i++;
      continue;
    }
    const num = /^(\d+(\.\d+)?|\.\d+)/.exec(text.slice(i));
    const name = /^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*/.exec(text.slice(i));
    if (num) out.push({ t: "num", v: Number(num[0]), s: num[0], at: i, end: (i += num[0].length) });
    else if (name) out.push({ t: "name", s: name[0], at: i, end: (i += name[0].length) });
    else if (OPS[c]) out.push({ t: "op", s: OPS[c], at: i, end: ++i });
    else if (c === "(" || c === ")" || c === ",") out.push({ t: c, s: c, at: i, end: ++i });
    else fail(`“${c}” can’t be used in a formula.`, i, i + 1);
  }
  out.push({ t: "end", s: "", at: text.length, end: text.length });
  return out;
}

function distance(a: string, b: string) {
  let row = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const next = [i];
    for (let j = 1; j <= b.length; j++) next[j] = Math.min(row[j] + 1, next[j - 1] + 1, row[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    row = next;
  }
  return row[b.length];
}

const constant = (n: Node): number | null => {
  if (n.k === "num") return n.v;
  if (n.k === "neg") return constant(n.e) === null ? null : -constant(n.e)!;
  if (n.k === "bin") {
    const [l, r] = [constant(n.l), constant(n.r)];
    if (l === null || r === null || (n.op === "/" && r === 0)) return null;
    return n.op === "+" ? l + r : n.op === "-" ? l - r : n.op === "*" ? l * r : l / r;
  }
  if (n.k === "call" && (n.fn === "min" || n.fn === "max")) {
    const xs = n.args.map(constant);
    return xs.some((x) => x === null) ? null : Math[n.fn](...(xs as number[]));
  }
  return null;
};

function parse(text: string, known: Set<string>): Node {
  const toks = tokenize(text);
  let p = 0;
  let depth = 0;
  const peek = () => toks[p];
  const missing = (t: Tok) =>
    t.t === "end" ? fail("Something is missing at the end: a number, a type or a function.", t.at) : fail(`Something is missing before “${t.s}”: a number, a type or a function.`, t.at, t.end);
  const startsValue = (t: Tok) => t.t === "num" || t.t === "name" || t.t === "(";
  const node = (n: Span & Shape & { back?: number }): Node => {
    const back = n.back ?? 0;
    if (back > FORMULA_LIMITS.lookback) fail(`This looks back more than ${FORMULA_LIMITS.lookback} days.`, n.at, n.end);
    return { ...n, back } as Node;
  };
  const open = (t: Tok) => {
    if (++depth > FORMULA_LIMITS.depth) fail(`This is nested too deeply: at most ${FORMULA_LIMITS.depth} levels.`, t.at, t.end);
  };
  const close = (from: Tok) => {
    const t = peek();
    if (t.t === ")") {
      depth--;
      p++;
      return t;
    }
    if (t.t === "end") return fail("A bracket is still open: add “)”.", t.at);
    if (startsValue(t)) return fail(`Expected an operator (+ − × ÷) before “${t.s}”.`, t.at, t.end);
    return fail(`Expected “)” to close the bracket opened here.`, from.at, from.end);
  };

  function expr(): Node {
    let l = term();
    while (peek().t === "op" && (peek().s === "+" || peek().s === "-")) {
      const op = toks[p++].s as "+" | "-";
      const r = term();
      l = node({ k: "bin", op, l, r, at: l.at, end: r.end, back: Math.max(l.back, r.back) });
    }
    return l;
  }
  function term(): Node {
    let l = unary();
    while (peek().t === "op" && (peek().s === "*" || peek().s === "/")) {
      const o = toks[p++];
      const r = unary();
      if (o.s === "/" && constant(r) === 0) fail("Dividing by zero has no answer.", o.at, r.end);
      l = node({ k: "bin", op: o.s as "*" | "/", l, r, at: l.at, end: r.end, back: Math.max(l.back, r.back) });
    }
    return l;
  }
  function unary(): Node {
    const t = peek();
    if (t.t === "op" && t.s === "-") {
      p++;
      const e = unary();
      return node({ k: "neg", e, at: t.at, end: e.end, back: e.back });
    }
    return primary();
  }
  function primary(): Node {
    const t = toks[p++];
    if (t.t === "num") return node({ k: "num", v: t.v, at: t.at, end: t.end });
    if (t.t === "(") {
      open(t);
      const e = expr();
      return { ...e, at: t.at, end: close(t).end };
    }
    if (t.t === "name" && peek().t === "(") return call(t);
    if (t.t === "name") {
      if ((FUNCTIONS as readonly string[]).includes(t.s)) fail(`${t.s} needs brackets, like ${t.s}(sleep.duration, 7).`, t.at, t.end);
      if (!known.has(t.s)) {
        const near = [...known].map((k) => ({ k, d: distance(t.s, k) })).sort((a, b) => a.d - b.d)[0];
        const hint = near && near.d <= Math.max(2, Math.floor(t.s.length / 4)) ? ` Did you mean ${near.k}?` : "";
        fail(`There’s no data called “${t.s}”.${hint}`, t.at, t.end);
      }
      return node({ k: "type", name: t.s, at: t.at, end: t.end });
    }
    p--;
    return missing(t);
  }
  function call(name: Tok & { t: "name" }): Node {
    if (!(FUNCTIONS as readonly string[]).includes(name.s)) fail(`There is no function called “${name.s}”. Try avg, median, z, lag, min or max.`, name.at, name.end);
    const fn = name.s as Fn;
    const paren = toks[p++];
    open(paren);
    const args: Node[] = [expr()];
    while (peek().t === ",") {
      p++;
      args.push(expr());
    }
    const end = close(paren).end;
    const span = { at: name.at, end };
    if (fn === "z") {
      if (args.length !== 1) fail("z takes one value, like z(hr.resting).", span.at, span.end);
      return node({ k: "call", fn, args, days: 0, ...span, back: args[0].back + USUAL.window - 1 });
    }
    if (fn === "min" || fn === "max") {
      if (args.length < 2) fail(`${fn} needs at least two values, like ${fn}(sleep.duration, 480).`, span.at, span.end);
      return node({ k: "call", fn, args, days: 0, ...span, back: Math.max(...args.map((a) => a.back)) });
    }
    if (args.length !== 2) fail(`${fn} needs a type and a number of days, like ${fn}(sleep.duration, 7).`, span.at, span.end);
    const d = args[1];
    if (d.k !== "num" || !Number.isInteger(d.v) || d.v < 1 || d.v > FORMULA_LIMITS.window) {
      fail(`The number of days must be a whole number from 1 to ${FORMULA_LIMITS.window}.`, d.at, d.end);
    }
    const days = (d as { v: number }).v;
    return node({ k: "call", fn, args: [args[0]], days, ...span, back: args[0].back + (fn === "lag" ? days : days - 1) });
  }

  const tree = expr();
  const t = peek();
  if (t.t === ")") fail("This “)” has no “(” to close.", t.at, t.end);
  if (t.t === ",") fail("A comma only goes between a function’s values.", t.at, t.end);
  if (t.t !== "end") fail(`Expected an operator (+ − × ÷) before “${t.s}”.`, t.at, t.end);
  return tree;
}

const inputsOf = (n: Node, out: string[] = []): string[] => {
  if (n.k === "type" && !out.includes(n.name)) out.push(n.name);
  if (n.k === "neg") inputsOf(n.e, out);
  if (n.k === "bin") [n.l, n.r].forEach((c) => inputsOf(c, out));
  if (n.k === "call") n.args.forEach((c) => inputsOf(c, out));
  return out;
};

/** Parses a formula against the daily types it may name; an error says what is wrong and where (character offsets). */
export function parseFormula(text: string, known: Iterable<string>): { ok: true; formula: Formula } | { ok: false; error: FormulaError } {
  try {
    if (text.length > FORMULA_LIMITS.length) fail(`Formulas can be at most ${FORMULA_LIMITS.length} characters.`, FORMULA_LIMITS.length, text.length);
    if (!text.trim()) fail("Write a formula, for example avg(sleep.duration, 7) / 60.", 0);
    const tree = parse(text, new Set(known));
    return { ok: true, formula: { text, tree, inputs: inputsOf(tree), lookback: tree.back } };
  } catch (e) {
    if (e instanceof Fail) return { ok: false, error: e.e };
    throw e;
  }
}

type Col = (number | null)[];

function walk(n: Node, start: number, len: number, data: Map<string, Map<number, number>>): Col {
  const fill = (f: (i: number) => number | null): Col => Array.from({ length: len }, (_, i) => f(i));
  switch (n.k) {
    case "num":
      return fill(() => n.v);
    case "type":
      return fill((i) => data.get(n.name)?.get(start + i) ?? null);
    case "neg": {
      const e = walk(n.e, start, len, data);
      return e.map((v) => (v === null ? null : -v));
    }
    case "bin": {
      const [l, r] = [walk(n.l, start, len, data), walk(n.r, start, len, data)];
      return fill((i) => {
        const [a, b] = [l[i], r[i]];
        if (a === null || b === null || (n.op === "/" && b === 0)) return null;
        return n.op === "+" ? a + b : n.op === "-" ? a - b : n.op === "*" ? a * b : a / b;
      });
    }
    case "call": {
      if (n.fn === "min" || n.fn === "max") {
        const cols = n.args.map((a) => walk(a, start, len, data));
        return fill((i) => (cols.some((c) => c[i] === null) ? null : Math[n.fn as "min" | "max"](...cols.map((c) => c[i] as number))));
      }
      if (n.fn === "lag") return walk(n.args[0], start - n.days, len, data);
      const w = n.fn === "z" ? USUAL.window : n.days;
      const inner = walk(n.args[0], start - (w - 1), len + w - 1, data);
      return fill((i) => {
        const xs = inner.slice(i, i + w).filter((v): v is number => v !== null);
        if (n.fn === "avg") return xs.length >= Math.ceil(w / 2) ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
        if (n.fn === "median") return xs.length >= Math.ceil(w / 2) ? median(xs) : null;
        const today = inner[i + w - 1];
        const u = band(sorted(xs), USUAL);
        const spread = u ? (u.hi - u.lo) / Z_SPREAD : 0;
        return today === null || !u || spread === 0 ? null : (today - u.median) / spread;
      });
    }
  }
}

/** The formula's value on each day from `from` to `to` that has one; a day missing any input has none, never a zero. */
export function evaluateFormula(f: Formula, series: Record<string, Point[]>, from: string, to: string): { date: string; value: number }[] {
  const data = new Map(f.inputs.map((t) => [t, new Map((series[t] ?? []).map((p) => [dayIndex(p.date), p.value]))]));
  const start = dayIndex(from);
  const col = walk(f.tree, start, Math.max(0, dayIndex(to) - start + 1), data);
  return col.flatMap((value, i) => (value !== null && Number.isFinite(value) ? [{ date: isoOf(start + i), value }] : []));
}
