import { readFileSync } from "node:fs";
import path from "node:path";
import { parse } from "yaml";
import { describe, expect, it } from "vitest";
import { SOURCE_PRIORITY, sourceRank, vendorOf, type SourceOrder } from "../src/shared.js";

const root = path.resolve(__dirname, "../..");
const read = (p: string) => readFileSync(path.join(root, p), "utf8");

describe("the default order of sources", () => {
  it("is the order schema/types.yaml names, which the Python analysis reads too", () => {
    expect(SOURCE_PRIORITY).toEqual(parse(read("schema/types.yaml")).sources);
  });

  it("puts a person's own vendors for a type first, then the default order, an unknown vendor last", () => {
    const order: SourceOrder = { "hr.resting": ["whoop", "apple"] };
    expect(["whoop", "apple.watch", "oura", "garmin", "polar", "coros"].map((s) => sourceRank(s, "hr.resting", order))).toEqual([0, 1, 2, 4, 5, 2 + SOURCE_PRIORITY.length]);
    expect(sourceRank("apple.watch", "sleep.duration", order)).toBe(SOURCE_PRIORITY.indexOf("apple"));
    expect(sourceRank("coros")).toBe(SOURCE_PRIORITY.length);
    expect(vendorOf("apple.watch")).toBe("apple");
  });
});

type Golden = {
  order: SourceOrder;
  rows: { date: string; type: string; value: number; source: string }[];
  page: Record<string, { date: string; value: number }[]>;
};

describe("one person's record read under their order", () => {
  it("picks, for each day, the value selftrials' pages show and py/client picks", () => {
    const g: Golden = JSON.parse(read("py/client/tests/golden_sources.json"));
    for (const [type, page] of Object.entries(g.page)) {
      const byDay = new Map<string, Golden["rows"]>();
      for (const r of g.rows.filter((r) => r.type === type)) byDay.set(r.date, [...(byDay.get(r.date) ?? []), r]);
      const picked = [...byDay.entries()]
        .sort(([a], [b]) => (a < b ? -1 : 1))
        .map(([date, rows]) => {
          const first = [...rows].sort((a, b) => sourceRank(a.source, type, g.order) - sourceRank(b.source, type, g.order) || (a.source < b.source ? -1 : 1))[0];
          return { date, value: first.value };
        });
      expect(picked, type).toEqual(page);
    }
  });
});
