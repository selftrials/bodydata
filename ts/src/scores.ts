import { sourceRank, type SourceOrder } from "./shared.js";
import type { Point } from "./shared.js";
import type { MethodCard } from "./shared.js";
import { USUAL, dayIndex, within, type UsualSpec } from "./usual.js";

// selftrials' own scores, version 1: pure functions of a person's days, every constant printed on its method card.
// They sit beside the vendors' scores and never stand in for them. A missing input means no score, never a zero.

/** One night's sleep: minutes asleep, measured from local noon the day before (0–1440), and the night's UTC offset. */
export type SleepNight = { date: string; tz: number; asleep: [number, number][] };
export type Workout = {
  date: string;
  source: string;
  minutes: number;
  attrs: { hr_avg?: number | null; hr_max?: number | null; intensity?: string | null; sport?: string | null };
};
export type ScoreInput = { series: Record<string, Point[]>; nights?: SleepNight[]; workouts?: Workout[]; ageBand?: string | null; order?: SourceOrder };
export type ScoreDay = { value: number; parts: Record<string, number>; estimated?: boolean };

export type Score = {
  kind: "score";
  id: string;
  label: string;
  short: string;
  unit: string;
  better: "higher" | "neutral";
  version: number;
  /** Every type it reads; `core` must be in the record for it to mean anything. */
  inputs: string[];
  core: string[];
  vendors: string[];
  usual: UsualSpec;
  constants: Record<string, number | string>;
  formula: string[];
  /** What a day needs before it has a score, in plain words. */
  needs: string;
  card: MethodCard;
  compute: (input: ScoreInput, date: string) => ScoreDay | null;
};

const mean = (xs: number[]) => xs.reduce((a, b) => a + b, 0) / xs.length;
const sampleSd = (xs: number[], m = mean(xs)) => Math.sqrt(xs.reduce((a, b) => a + (b - m) ** 2, 0) / (xs.length - 1));
const clamp = (x: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, x));
const valueOn = (points: Point[] | undefined, date: string) => points?.find((p) => p.date === date);
/** "30-34" → 32, "80+" → 82: the middle of a five-year band. */
const ageOf = (band: string | null | undefined) => {
  const m = band ? /^(\d+)(?:-(\d+)|\+)$/.exec(band) : null;
  return m ? (m[2] ? (Number(m[1]) + Number(m[2])) / 2 : Number(m[1]) + 2) : null;
};

const REC = { weekNights: 7, weekMin: 5, usualNights: 60, usualMin: 30, sdFloorLnHrv: 0.05, sdFloorRestingHr: 1, centre: 50, pointsPerSd: 20 };

/** This week's mean against the 60 nights before it, in that baseline's SDs, from the device that measured the day. */
function weekAgainstUsual(points: Point[] | undefined, date: string, f: (v: number) => number, floor: number): number | null {
  const today = valueOn(points, date);
  if (!today) return null;
  const mine = points!.filter((p) => p.source === today.source);
  const week = within(mine, date, 0, REC.weekNights).map(f);
  const base = within(mine, date, REC.weekNights, REC.weekNights + REC.usualNights).map(f);
  if (week.length < REC.weekMin || base.length < REC.usualMin) return null;
  return (mean(week) - mean(base)) / Math.max(floor, sampleSd(base));
}

const recovery: Score = {
  kind: "score",
  id: "recovery.selftrials",
  label: "selftrials recovery",
  short: "Recovery",
  unit: "score",
  better: "higher",
  version: 1,
  inputs: ["hrv.rmssd.nightly", "hr.resting"],
  core: ["hrv.rmssd.nightly", "hr.resting"],
  vendors: ["readiness.oura", "recovery.whoop", "body_battery.garmin"],
  usual: USUAL,
  constants: REC,
  needs: "It needs 5 of the last 7 nights, last night among them, and 30 nights before those, from the same device.",
  formula: [
    "This week: the average of your last 7 nights’ HRV, on a log scale (5 nights needed, last night among them).",
    "Your usual: the average and spread (standard deviation) of the 60 nights before those, from the same device (30 needed).",
    "HRV distance: how many spreads this week sits above or below your usual.",
    "Resting heart rate distance: the same, without the log; here lower counts in your favour.",
    "Recovery = 50 + 10 × (HRV distance − resting heart rate distance), held between 0 and 100.",
  ],
  card: {
    id: "recovery",
    name: "selftrials recovery",
    lead: "How your heart did this week against your usual. 50 means right at your usual.",
    body: "Your last 7 nights of HRV and resting heart rate, each set against the 60 nights before them. Higher HRV and a lower resting heart rate push it up; 40 to 60 is around your usual. Breathing and skin temperature are shown beside it, not counted in it.",
    what: "The mean of the natural log of nightly HRV (RMSSD) over the last 7 nights, against the mean and sample standard deviation of the 60 nights before them (floored at 0.05), and the same for resting heart rate (floored at 1 bpm) with the direction reversed. The two z-scores are averaged, 20 points per standard deviation around 50, and held between 0 and 100.",
    assumes: "Both count equally, and 10 points either side of 50 counts as around your usual: these are conventions, not findings. Your usual is per device and starts again with a new one. Your HRV is measured overnight, while the studies used a morning reading. No recovery score, ours included, has been tested against a health outcome, and training guided by HRV has shown small, mostly uncertain gains. Not a medical measure.",
    sources: [
      { title: "Plews and others: weekly HRV averages tracked fitness where single days did not", year: 2013, url: "https://pubmed.ncbi.nlm.nih.gov/23479420/" },
      { title: "Grosicki and others: 5 of 7 nights make a reliable week", year: 2026, url: "https://pubmed.ncbi.nlm.nih.gov/41309064/" },
      { title: "Buchheit: no evidence for any particular band width", year: 2014, url: "https://pubmed.ncbi.nlm.nih.gov/24578692/" },
      { title: "Doherty and others: no vendor publishes or validates its recovery formula", year: 2025, url: "https://doi.org/10.1515/teb-2025-0001" },
      { title: "Manresa-Rocamora and others: HRV-guided training trials", year: 2021, url: "https://pubmed.ncbi.nlm.nih.gov/34639599/" },
    ],
    code: ["web/lib/metrics/scores.ts"],
  },
  compute({ series }, date) {
    const hrv = weekAgainstUsual(series["hrv.rmssd.nightly"], date, Math.log, REC.sdFloorLnHrv);
    const rhr = weekAgainstUsual(series["hr.resting"], date, (v) => v, REC.sdFloorRestingHr);
    if (hrv === null || rhr === null) return null;
    return { value: clamp(REC.centre + (REC.pointsPerSd * (hrv - rhr)) / 2, 0, 100), parts: { hrv, restingHr: rhr } };
  },
};

const SLEEP = {
  lengthPoints: 50, regularityPoints: 30, efficiencyPoints: 20, zeroBelowMin: 240, fullFromMin: 420, fullToMin: 540, fullToMinFrom65: 480,
  halfAtMin: 660, dayPairs: 7, dayPairsNeeded: 5, efficiencyZero: 65, efficiencyFull: 85,
};

function lengthPoints(d: number, ageBand?: string | null) {
  const top = (ageOf(ageBand) ?? 0) >= 65 ? SLEEP.fullToMinFrom65 : SLEEP.fullToMin;
  if (d < SLEEP.zeroBelowMin) return 0;
  if (d < SLEEP.fullFromMin) return (SLEEP.lengthPoints * (d - SLEEP.zeroBelowMin)) / (SLEEP.fullFromMin - SLEEP.zeroBelowMin);
  if (d <= top) return SLEEP.lengthPoints;
  if (d < SLEEP.halfAtMin) return SLEEP.lengthPoints - (SLEEP.lengthPoints / 2) * ((d - top) / (SLEEP.halfAtMin - top));
  return SLEEP.lengthPoints / 2;
}

const minutes = (n: SleepNight) => {
  const m = new Uint8Array(1440);
  for (const [a, b] of n.asleep) m.fill(1, Math.max(0, Math.round(a)), Math.min(1440, Math.round(b)));
  return m;
};

/** The Sleep Regularity Index over the last 7 day-pairs: −100 + 200 × the share of minutes in the same state a day apart. */
export function regularity(nights: SleepNight[], date: string): { sri: number; pairs: number } {
  const byDay = new Map(nights.map((n) => [dayIndex(n.date), n]));
  let same = 0;
  let pairs = 0;
  for (let k = 0; k < SLEEP.dayPairs; k++) {
    const [a, b] = [byDay.get(dayIndex(date) - k - 1), byDay.get(dayIndex(date) - k)];
    if (!a || !b || a.tz !== b.tz) continue;
    const [ma, mb] = [minutes(a), minutes(b)];
    for (let i = 0; i < 1440; i++) same += ma[i] === mb[i] ? 1 : 0;
    pairs++;
  }
  return { sri: pairs ? -100 + (200 * same) / (1440 * pairs) : 0, pairs };
}

const sleepScore: Score = {
  kind: "score",
  id: "sleep_score.selftrials",
  label: "selftrials sleep score",
  short: "Sleep score",
  unit: "score",
  better: "higher",
  version: 1,
  inputs: ["sleep.duration", "sleep.efficiency", "sleep.session", "sleep.stage.awake"],
  core: ["sleep.duration", "sleep.efficiency", "sleep.session"],
  vendors: ["sleep_score.oura", "sleep_performance.whoop", "sleep_score.garmin"],
  usual: USUAL,
  constants: SLEEP,
  needs: "It needs the night’s sleep and efficiency, and 5 of the last 7 nights to judge regularity.",
  formula: [
    "Length: 0 below 4 hours, rising to 50 at 7 hours, 50 up to 9 hours (8 from age 65), then falling to 25 at 11 hours and after.",
    "Regularity index: for each minute from noon to noon, whether you were asleep or awake, compared with the same minute a day earlier, over the last 7 pairs of days (5 needed); −100 to 100, where 100 is the same times every day.",
    "Regularity: 30 × the regularity index ÷ 100, never below 0.",
    "Efficiency: the share of your time in bed spent asleep; 0 points at 65% or less, rising to 20 at 85% or more.",
    "Sleep score = length + regularity + efficiency.",
  ],
  card: {
    id: "sleep-score",
    name: "selftrials sleep score",
    lead: "Last night out of 100: long enough, at your usual times, unbroken.",
    body: "Up to 50 points for length (full marks from 7 to 9 hours), 30 for regularity (asleep and awake at the same clock times as the day before, over the last week) and 20 for efficiency (full marks at 85% of your time in bed asleep). Deep and REM sleep sit beside it, not inside it.",
    what: "Length points from minutes asleep, regularity points from the Sleep Regularity Index of the last 7 day-pairs (each minute from noon to noon compared with the same minute a day earlier, skipping pairs across a time-zone change), and efficiency points from the share of time in bed asleep. The regularity index is Phillips’ Sleep Regularity Index. It needs 5 of the 7 day-pairs.",
    assumes: "A convention: no composite sleep score from wearables has been validated against a health outcome. The 50/30/20 split follows Apple’s, the only vendor split in print. Regular sleepers lived longer in a large UK study, which is a link, not proof. Missing nights make regularity less exact. Experts don’t agree that deep and REM sleep measure quality, so they are left out. Not a medical measure.",
    sources: [
      { title: "Hirshkowitz and others: 7 to 9 hours for adults, 7 to 8 from 65", year: 2015, url: "https://pubmed.ncbi.nlm.nih.gov/29073412/" },
      { title: "Ohayon and others: 85% efficiency marks good sleep; no consensus on stages", year: 2017, url: "https://pubmed.ncbi.nlm.nih.gov/28346153/" },
      { title: "Phillips and others: the Sleep Regularity Index", year: 2017, url: "https://pubmed.ncbi.nlm.nih.gov/28607474/" },
      { title: "Windred and others: regularity and mortality in 60,977 UK adults", year: 2024, url: "https://pubmed.ncbi.nlm.nih.gov/37738616/" },
      { title: "Fischer and others: missing nights bias the index", year: 2021, url: "https://pubmed.ncbi.nlm.nih.gov/33864369/" },
      { title: "Apple: how the Apple Watch sleep score splits its points", year: 2025, url: "https://support.apple.com/guide/watch/apded441a669/watchos" },
    ],
    code: ["web/lib/metrics/scores.ts", "web/lib/metrics/store.ts"],
  },
  compute({ series, nights = [], ageBand }, date) {
    const d = valueOn(series["sleep.duration"], date)?.value;
    const eff = valueOn(series["sleep.efficiency"], date)?.value;
    const { sri, pairs } = regularity(nights, date);
    if (d === undefined || eff === undefined || pairs < SLEEP.dayPairsNeeded) return null;
    const parts = {
      length: lengthPoints(d, ageBand),
      regularity: (SLEEP.regularityPoints * Math.max(0, sri)) / 100,
      efficiency: SLEEP.efficiencyPoints * clamp((eff - SLEEP.efficiencyZero) / (SLEEP.efficiencyFull - SLEEP.efficiencyZero), 0, 1),
    };
    return { value: parts.length + parts.regularity + parts.efficiency, parts };
  },
};

const LOAD = {
  zones: "50, 60, 70, 80, 90% of max heart rate", ageMaxA: 208, ageMaxB: 0.7, readingCeiling: 220, maxLookbackDays: 365, estimatedWeight: 3,
  freeSteps: 5000, stepsPerPoint: 100, recentDays: 7, recentNeeded: 5, usualDays: 42, usualNeeded: 28,
};
const ZONES = [0.5, 0.6, 0.7, 0.8, 0.9];
const OURA_WEIGHT: Record<string, number> = { easy: 2, low: 2, moderate: 3, medium: 3, hard: 4, high: 4 };

/** The larger of 208 − 0.7 × age and the highest believable workout reading in the year to `date`. */
export function hrMax(workouts: Workout[], date: string, ageBand: string | null | undefined): number | null {
  const age = ageOf(ageBand);
  const seen = workouts
    .filter((w) => dayIndex(date) - dayIndex(w.date) >= 0 && dayIndex(date) - dayIndex(w.date) < LOAD.maxLookbackDays)
    .map((w) => w.attrs.hr_max ?? 0)
    .filter((h) => h > 0 && h <= LOAD.readingCeiling);
  const all = [...seen, ...(age === null ? [] : [LOAD.ageMaxA - LOAD.ageMaxB * age])];
  return all.length ? Math.max(...all) : null;
}

const load: Score = {
  kind: "score",
  id: "load.selftrials",
  label: "selftrials load",
  short: "Load",
  unit: "points",
  better: "neutral",
  version: 1,
  inputs: ["workout", "steps.total", "hr.resting"],
  core: ["workout"],
  vendors: ["strain.whoop", "activity_score.oura"],
  usual: USUAL,
  constants: LOAD,
  needs: "It needs a workout, steps or a night’s resting heart rate that day: something you wore.",
  formula: [
    "Weight of a workout: 0 to 5, by its average heart rate as a share of your maximum: 1 from 50%, 2 from 60%, 3 from 70%, 4 from 80%, 5 from 90%.",
    "Your maximum: the higher of your highest workout heart rate this year and 208 − 0.7 × your age.",
    "A workout without heart rate counts at the middle weight, 3 (Oura’s easy, moderate and hard count 2, 3 and 4), and the day says “estimated”.",
    "Load = each workout’s minutes × its weight, added up, plus one point for every 100 steps beyond 5,000.",
    "Beside it: the daily average over the last 7 days (5 needed) and over the last 6 weeks (28 days needed).",
  ],
  card: {
    id: "load",
    name: "selftrials load",
    lead: "How hard you worked today, in points. Not out of 100, and not WHOOP’s strain.",
    body: "Each workout’s minutes times a weight from 1 to 5 for how hard your heart worked, plus a point for every 100 steps beyond 5,000. Your last week’s and last six weeks’ daily averages sit beside it, with no ratio between them.",
    what: "For each workout on the day, minutes times its heart-rate zone weight (Edwards’ five zones of maximum heart rate), from the one device with heart rate, else the first in source order; plus one point per 100 steps beyond 5,000. A day with no workout, no steps and no resting heart rate has no value.",
    assumes: "One average heart rate stands for a whole workout. Workouts without heart rate count at the middle weight and say “estimated”. Heart rate misses strength work, and steps taken during a run count twice. The averages are a relative indicator, not a predictor, and there is no injury-risk ratio because the evidence doesn’t support one. Not a medical measure.",
    sources: [
      { title: "Edwards’ heart-rate zones, as reproduced in Frontiers in Physiology", year: 2020, url: "https://doi.org/10.3389/fphys.2020.00480" },
      { title: "Coggan: 7- and 42-day training load averages", year: 2008, url: "https://www.trainingpeaks.com/learn/articles/the-science-of-the-performance-manager/" },
      { title: "Impellizzeri and others: no evidence for the acute-to-chronic ratio", year: 2020, url: "https://pubmed.ncbi.nlm.nih.gov/32502973/" },
    ],
    code: ["web/lib/metrics/scores.ts", "web/lib/metrics/store.ts"],
  },
  compute({ series, workouts = [], ageBand, order }, date) {
    const today = workouts.filter((w) => w.date === date);
    const steps = valueOn(series["steps.total"], date)?.value;
    const worn = valueOn(series["hr.resting"], date) !== undefined;
    if (!today.length && steps === undefined && !worn) return null;
    const hasHr = (s: string) => today.some((w) => w.source === s && w.attrs.hr_avg);
    const source = [...new Set(today.map((w) => w.source))].sort((a, b) => Number(hasHr(b)) - Number(hasHr(a)) || sourceRank(a, "workout", order) - sourceRank(b, "workout", order))[0];
    const max = hrMax(workouts, date, ageBand);
    let estimated = false;
    let work = 0;
    for (const w of today.filter((w) => w.source === source)) {
      const share = w.attrs.hr_avg && max ? w.attrs.hr_avg / max : null;
      if (share === null) estimated = true;
      const weight = share === null ? (OURA_WEIGHT[String(w.attrs.intensity).toLowerCase()] ?? LOAD.estimatedWeight) : ZONES.filter((z) => share >= z).length;
      work += w.minutes * weight;
    }
    const stepPart = Math.max(0, (steps ?? 0) - LOAD.freeSteps) / LOAD.stepsPerPoint;
    return { value: work + stepPart, parts: { workouts: work, steps: stepPart }, estimated };
  },
};

/** Load's two averages: the last 7 days and the last 42, each only with most of its days present. */
export function loadAverages(loads: { date: string; value: number }[], date: string) {
  const avg = (days: number, need: number) => {
    const xs = within(loads, date, 0, days);
    return xs.length >= need ? mean(xs) : null;
  };
  return { recent: avg(LOAD.recentDays, LOAD.recentNeeded), usual: avg(LOAD.usualDays, LOAD.usualNeeded) };
}

export const SCORES: Score[] = [sleepScore, recovery, load];

/** The Score section's rows: each open score right after the last vendor score it sits beside, the rest at the end. */
export function besideVendors(vendorTypes: string[], openIds: string[]): string[] {
  const out = [...vendorTypes];
  for (const id of openIds) {
    const s = SCORES.find((x) => x.id === id);
    const after = Math.max(...out.map((t, i) => (s?.vendors.includes(t) ? i : -1)));
    out.splice(after < 0 ? out.length : after + 1, 0, id);
  }
  return out;
}
