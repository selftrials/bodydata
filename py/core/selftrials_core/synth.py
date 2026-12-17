"""Synthetic people and their wearable data. Evening behaviours (alcohol, late caffeine, protocol
adherence) are dated to the morning after, like the daily check-in: a night belongs to the day you wake."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from selftrials_core import schema
from selftrials_core.store import Store

END = date(2026, 11, 12)
SLEEP_SOURCES = ["oura", "whoop", "garmin", "apple"]
LIVE_SOURCES = {"oura": "Oura", "whoop": "Whoop", "withings": "Withings", "dexcom": "Dexcom"}
FILE_SOURCES = {"apple": "Apple Health", "garmin": "Garmin"}
DEVICE_NAMES = {
    "oura": "Oura Ring Gen3", "whoop": "WHOOP 4.0", "apple": "Apple Watch Series 9",
    "garmin": "Garmin Forerunner 265", "withings": "Withings Body+", "dexcom": "Dexcom G7",
}


@dataclass(frozen=True)
class RunSpec:
    protocol: str
    start: date
    outcome: str
    effect: float
    adherence: float = 0.9
    adherence_tag: str = "adherent"
    phase_days: int = 7


@dataclass
class Persona:
    handle: str
    devices: list[str]
    days: int = 365
    end: date = END
    seed: int = 0
    name: str = ""
    bio: str = ""
    city: str = "New York"
    age_band: str = "30-34"
    home_tz_min: int = -300
    chronotype_min: float = 210.0
    sleep_need_min: float = 450.0
    hrv_base: float = 55.0
    rhr_base: float = 56.0
    steps_base: float = 8500.0
    workouts_per_week: float = 3.0
    sport: str = "running"
    drinks_per_week: float = 1.5
    late_caffeine_rate: float = 0.2
    logs_tags: bool = False
    wear_rate: float = 0.93
    public: bool = True
    tracks_cycle: bool = False
    travel_trips: list[tuple[date, int, int]] = field(default_factory=list)
    runs: list[RunSpec] = field(default_factory=list)

    @property
    def age(self) -> int:
        return int(self.age_band.split("-")[0]) + 2


def run_phases(run: RunSpec) -> dict[date, str]:
    """ABAB: control and intervention weeks alternate, starting with control."""
    return {
        run.start + timedelta(days=i): "AB"[(i // run.phase_days) % 2] for i in range(4 * run.phase_days)
    }


def _ar1(rng: np.random.Generator, n: int, rho: float, sigma: float) -> np.ndarray:
    out = np.empty(n)
    shocks = rng.normal(0, sigma * math.sqrt(1 - rho**2), n)
    out[0] = rng.normal(0, sigma)
    for i in range(1, n):
        out[i] = rho * out[i - 1] + shocks[i]
    return out


def _columns(shape: str, cols: dict) -> pa.Table:
    loose = pa.schema([f.with_nullable(True) for f in schema.SHAPES[shape]])
    n = len(next(iter(cols.values())))
    arrays = []
    for f in loose:
        v = cols.get(f.name)
        if v is None:
            arrays.append(pa.nulls(n, f.type))
        elif isinstance(v, str):
            arrays.append(pa.array([v] * n, f.type))
        else:
            arrays.append(pa.array(v, f.type))
    return pa.Table.from_arrays(arrays, schema=loose)


def _utc(days: np.ndarray, local_minutes: np.ndarray, tz: np.ndarray) -> np.ndarray:
    local = days.astype("datetime64[m]") + local_minutes.round().astype("timedelta64[m]")
    return (local - tz.astype("timedelta64[m]")).astype("datetime64[us]")


class _Day:
    """Per-day latent state for one persona, as numpy arrays over wake dates."""

    def __init__(self, p: Persona):
        rng = self.rng = np.random.default_rng(p.seed)
        n = self.n = p.days
        start = p.end - timedelta(days=n - 1)
        self.dates = [start + timedelta(days=i) for i in range(n)]
        self.days64 = np.array(self.dates, dtype="datetime64[D]")
        dow = np.array([d.weekday() for d in self.dates])
        self.weekend = (dow >= 5).astype(float)
        doy = np.array([d.timetuple().tm_yday for d in self.dates])
        self.summer = np.cos((doy - 196) / 365 * 2 * math.pi)

        self.tz = np.full(n, p.home_tz_min, dtype=np.int64)
        self.jetlag = np.zeros(n)
        for trip_start, length, tz in p.travel_trips:
            for i, d in enumerate(self.dates):
                k = (d - trip_start).days
                if 0 <= k < length:
                    self.tz[i] = tz
                if 0 <= k < 3 or 0 <= k - length < 2:
                    self.jetlag[i] = 1.0

        self.ill = np.zeros(n)
        for _ in range(rng.poisson(n / 160)):
            s, length = rng.integers(0, n), rng.integers(3, 7)
            self.ill[s : s + length] = 1.0

        p_weekend = min(0.85, p.drinks_per_week * 0.35)
        p_weekday = max(0.0, (p.drinks_per_week - 2 * p_weekend) / 5)
        self.alcohol = (rng.random(n) < np.where(self.weekend > 0, p_weekend, p_weekday)).astype(float)
        self.caffeine = (rng.random(n) < p.late_caffeine_rate * (1 - 0.6 * self.weekend)).astype(float)
        self.late_meal = (rng.random(n) < 0.15).astype(float)

        self.worn = rng.random(n) < p.wear_rate
        if p.wear_rate < 0.9 and n > 60:
            gap = rng.integers(0, n - 15)
            self.worn[gap : gap + rng.integers(5, 15)] = False

        self.effects: dict[str, np.ndarray] = {}
        self.adherence: list[tuple[date, str, str]] = []
        index = {d: i for i, d in enumerate(self.dates)}
        for run in p.runs:
            effect = self.effects.setdefault(run.outcome, np.zeros(n))
            for d, arm in run_phases(run).items():
                if d not in index:
                    continue
                applied = arm == "B" and rng.random() < run.adherence
                effect[index[d]] += run.effect if applied else 0.0
                self.adherence.append((d, run.adherence_tag, "yes" if applied else "no"))

    def effect(self, outcome: str) -> np.ndarray:
        return self.effects.get(outcome, np.zeros(self.n))


def _sleep(p: Persona, s: _Day) -> dict[str, np.ndarray]:
    rng, n = s.rng, s.n
    total = (
        p.sleep_need_min + 25 * s.weekend - 20 * s.alcohol + 35 * s.ill - 30 * s.jetlag
        - 8 * s.summer + _ar1(rng, n, 0.4, 25)
    )
    total = np.clip(total + s.effect("sleep.duration"), 200, 640)
    latency = np.clip(rng.lognormal(math.log(11), 0.45, n) + 8 * s.caffeine + 5 * s.jetlag, 1, 90)
    latency = np.clip(latency + s.effect("sleep.latency"), 1, 90)
    awake = np.clip(20 + 15 * s.alcohol + 6 * s.late_meal + _ar1(rng, n, 0.3, 7), 5, 120)
    deep_frac = 0.20 - 0.0016 * (p.age - 30) - 0.025 * s.alcohol + _ar1(rng, n, 0.3, 0.02)
    rem_frac = 0.22 - 0.04 * s.alcohol + _ar1(rng, n, 0.3, 0.02)
    total = np.round(total)
    deep = np.round(np.clip(total * deep_frac + s.effect("sleep.stage.deep.duration"), 15, 200))
    rem = np.round(np.clip(total * rem_frac + s.effect("sleep.stage.rem.duration"), 20, 200))
    light = total - deep - rem
    efficiency = np.clip(total / (total + awake + latency) * 100 + s.effect("sleep.efficiency"), 50, 99)
    trip_shift = (s.tz - p.home_tz_min) * 0.5 * s.jetlag
    midpoint = p.chronotype_min + 50 * s.weekend - trip_shift + _ar1(rng, n, 0.5, 18)
    hrv = (
        p.hrv_base * np.exp(_ar1(rng, n, 0.5, 0.12)) * (1 - 0.16 * s.alcohol) * (1 - 0.25 * s.ill)
        * (1 - 0.1 * s.jetlag)
    )
    hrv = np.clip(hrv + s.effect("hrv.rmssd.nightly"), 8, 200)
    rhr = np.clip(p.rhr_base + _ar1(rng, n, 0.6, 1.5) + 3 * s.alcohol + 6 * s.ill + 1.5 * s.jetlag
                  + s.effect("hr.resting"), 38, 95)
    cycle = np.sin(np.arange(n) / 28 * 2 * math.pi) if p.tracks_cycle else np.zeros(n)
    return {
        "sleep.duration": total, "sleep.stage.deep.duration": deep, "sleep.stage.rem.duration": rem,
        "sleep.stage.light.duration": light, "sleep.latency": np.round(latency, 1),
        "sleep.efficiency": np.round(efficiency, 1), "sleep.midpoint": np.round(midpoint),
        "hrv.rmssd.nightly": np.round(hrv, 1), "hr.resting": np.round(rhr, 1),
        "resp_rate.nightly": np.round(14.5 + _ar1(rng, n, 0.5, 0.4) + 1.5 * s.ill, 1),
        "skin_temp.deviation": np.round(_ar1(rng, n, 0.5, 0.12) + 0.6 * s.ill + 0.15 * cycle, 2),
        "_awake": awake, "_latency": latency,
    }


def _activity(p: Persona, s: _Day) -> dict[str, np.ndarray]:
    rng, n = s.rng, s.n
    workout = (rng.random(n) < p.workouts_per_week / 7) & (s.ill == 0)
    minutes = np.where(workout, rng.uniform(30, 90, n), 0.0)
    steps = p.steps_base * np.exp(_ar1(rng, n, 0.3, 0.28)) * (1 + 0.12 * s.summer) * (1 - 0.5 * s.ill)
    if p.sport == "running":
        steps = steps + minutes * 160
    kcal = minutes * rng.uniform(7, 11, n)
    return {
        "steps.total": np.round(steps), "active_energy.total": np.round(steps * 0.045 + kcal),
        "_workout_min": minutes, "_workout_kcal": kcal,
    }


def _scores(source: str, sl: dict, act: dict, p: Persona, s: _Day) -> dict[str, np.ndarray]:
    rng, n = s.rng, s.n
    z_hrv = (sl["hrv.rmssd.nightly"] - p.hrv_base) / (0.15 * p.hrv_base)
    z_rhr = (sl["hr.resting"] - p.rhr_base) / 2.0
    noise = rng.normal(0, 3, n)
    if source == "oura":
        return {
            "readiness.oura": np.clip(76 + 7 * z_hrv - 5 * z_rhr + 0.06 * (sl["sleep.duration"] - p.sleep_need_min)
                                      - 12 * s.ill + noise, 30, 100).round(),
            "sleep_score.oura": np.clip(72 + 0.12 * (sl["sleep.duration"] - 420)
                                        + 0.4 * (sl["sleep.efficiency"] - 86) + noise, 30, 100).round(),
            "activity_score.oura": np.clip(55 + 30 * np.log(act["steps.total"] / 6000 + 0.1) + noise, 20, 100).round(),
        }
    if source == "whoop":
        return {
            "recovery.whoop": np.clip(62 + 18 * z_hrv - 8 * z_rhr - 15 * s.ill + 2 * noise, 1, 99).round(),
            "strain.whoop": np.clip(5 + 5 * np.log1p(act["steps.total"] / 6000) + act["_workout_min"] / 12
                                    + noise / 3, 0, 21).round(1),
            "sleep_performance.whoop": np.clip(sl["sleep.duration"] / p.sleep_need_min * 100 + noise, 20, 100).round(),
        }
    if source == "garmin":
        return {"body_battery.garmin": np.clip(60 + 12 * z_hrv - 6 * z_rhr - 20 * s.ill + 3 * noise, 5, 100).round()}
    return {}


def _daily_table(source: str, s: _Day, values: dict[str, np.ndarray], mask: np.ndarray) -> pa.Table:
    reg = schema.registry().types
    dates, types, vals, units = [], [], [], []
    idx = np.flatnonzero(mask)
    for type_, arr in values.items():
        if type_.startswith("_"):
            continue
        dates.append(s.days64[idx])
        types.extend([type_] * len(idx))
        vals.append(arr[idx].astype(float))
        units.extend([reg[type_].unit] * len(idx))
    if not types:
        return schema.empty("daily")
    return _columns("daily", {
        "date": np.concatenate(dates), "type": types, "value": np.concatenate(vals), "unit": units, "source": source,
    })


def _hypnogram(deep: float, rem: float, light: float, awake: float, latency: float) -> list[tuple[str, float]]:
    """~90-minute cycles: deep sleep front-loaded, REM back-loaded, brief awakenings between cycles."""
    k = max(2, round((deep + rem + light) / 90))
    w_deep = np.array([k - i for i in range(k)], float) ** 1.5
    w_rem = np.array([i + 1 for i in range(k)], float)
    segments = [("awake", latency)]
    for i in range(k):
        segments += [
            ("light", light / k / 2), ("deep", deep * w_deep[i] / w_deep.sum()),
            ("light", light / k / 2), ("rem", rem * w_rem[i] / w_rem.sum()),
        ]
        if i < k - 1:
            segments.append(("awake", awake / (k - 1)))
    return segments


def _sleep_intervals(source: str, p: Persona, s: _Day, sl: dict, mask: np.ndarray) -> pa.Table:
    starts, ends, tzs, types, vals = [], [], [], [], []
    for i in np.flatnonzero(mask):
        segs = _hypnogram(sl["sleep.stage.deep.duration"][i], sl["sleep.stage.rem.duration"][i],
                          sl["sleep.stage.light.duration"][i], sl["_awake"][i], sl["_latency"][i])
        in_bed = sum(m for _, m in segs)
        bed = datetime.combine(s.dates[i], datetime.min.time()) + timedelta(minutes=float(sl["sleep.midpoint"][i]) - in_bed / 2)
        bed_utc = (bed - timedelta(minutes=int(s.tz[i]))).replace(tzinfo=timezone.utc)
        bounds = np.round(np.concatenate([[0], np.cumsum([m for _, m in segs])]) * 60)
        wake_utc = bed_utc + timedelta(seconds=float(bounds[-1]))
        starts.append(bed_utc), ends.append(wake_utc), tzs.append(s.tz[i]), types.append("sleep.session")
        vals.append(float(sl["sleep.duration"][i] * 60))
        for (stage, _), a, b in zip(segs, bounds[:-1], bounds[1:]):
            if b > a:
                starts.append(bed_utc + timedelta(seconds=float(a)))
                ends.append(bed_utc + timedelta(seconds=float(b)))
                tzs.append(s.tz[i]), types.append(f"sleep.stage.{stage}"), vals.append(float(b - a))
    return _columns("interval", {
        "start": starts, "end": ends, "tz_offset_min": tzs, "type": types, "value": vals,
        "unit": "s", "source": source, "device": DEVICE_NAMES[source],
    })


def _workouts(source: str, p: Persona, s: _Day, act: dict, mask: np.ndarray) -> pa.Table:
    idx = np.flatnonzero(mask & (act["_workout_min"] > 0))
    local_start = np.where(s.rng.random(len(idx)) < 0.5, 7 * 60, 18 * 60) + s.rng.uniform(0, 60, len(idx))
    start = _utc(s.days64[idx], local_start, s.tz[idx])
    minutes = act["_workout_min"][idx]
    end = start + (minutes * 60).round().astype("timedelta64[s]")
    pace = {"running": 6.0, "cycling": 2.4}.get(p.sport)
    attrs = [
        json.dumps({"sport": p.sport, "kcal": round(float(k)),
                    **({"distance_m": round(float(m) * 60 / pace / 60 * 1000)} if pace else {})})
        for m, k in zip(minutes, act["_workout_kcal"][idx])
    ]
    return _columns("interval", {
        "start": start, "end": end, "tz_offset_min": s.tz[idx], "type": ["workout"] * len(idx),
        "value": (minutes * 60).round(), "unit": "s", "source": source, "device": DEVICE_NAMES[source],
        "attrs": attrs,
    })


def _heart_rate(source: str, p: Persona, s: _Day, sl: dict, act: dict, mask: np.ndarray) -> pa.Table:
    idx = np.flatnonzero(mask)
    minutes = np.arange(0, 1440, 5, dtype=float)
    mid = sl["sleep.midpoint"][idx, None]
    half = (sl["sleep.duration"][idx, None] + sl["_awake"][idx, None]) / 2
    asleep = (minutes < mid + half) | (minutes > mid - half + 1440)
    circadian = 6 * np.sin((minutes - 600) / 1440 * 2 * math.pi)
    rhr = sl["hr.resting"][idx, None]
    hr = np.where(asleep, rhr + 2, rhr + 18 + circadian) + s.rng.normal(0, 4, (len(idx), len(minutes)))
    in_workout = (act["_workout_min"][idx, None] > 0) & (minutes >= 18 * 60) & (minutes < 18 * 60 + act["_workout_min"][idx, None])
    hr = np.clip(np.where(in_workout, hr + 65, hr), 35, 200).round()
    # Rings and watches come off: charging, showers, a loose fit. Real days are never a full 288 readings.
    off_start = s.rng.integers(0, len(minutes), (len(idx), 1))
    off_len = s.rng.integers(0, 36, (len(idx), 1))
    slot = np.arange(len(minutes))
    worn = ~((slot >= off_start) & (slot < off_start + off_len)) & (s.rng.random(hr.shape) > s.rng.uniform(0, 0.08, (len(idx), 1)))
    t = _utc(np.repeat(s.days64[idx], len(minutes)), np.tile(minutes, len(idx)), np.repeat(s.tz[idx], len(minutes)))
    keep = worn.ravel()
    return _columns("sample", {
        "t": t[keep], "tz_offset_min": np.repeat(s.tz[idx], len(minutes))[keep], "type": ["hr"] * int(keep.sum()),
        "value": hr.ravel()[keep], "unit": "bpm", "source": source, "device": DEVICE_NAMES[source],
    })


def _point_samples(source: str, s: _Day, type_: str, idx: np.ndarray, values: np.ndarray, at_min: float) -> pa.Table:
    unit = schema.registry().types[type_].unit
    return _columns("sample", {
        "t": _utc(s.days64[idx], np.full(len(idx), at_min), s.tz[idx]), "tz_offset_min": s.tz[idx],
        "type": [type_] * len(idx), "value": values, "unit": unit, "source": source, "device": DEVICE_NAMES[source],
    })


def _glucose(s: _Day) -> pa.Table:
    windows = [0] + [w for w in range(60, s.n, 60)]
    days = [d for w in windows for d in range(w, min(w + 14, s.n))]
    idx = np.array(days)
    minutes = np.arange(0, 1440, 5, dtype=float)
    meals = sum(40 * np.exp(-(((minutes - m) / 45) ** 2)) for m in (8 * 60, 13 * 60, 19.5 * 60))
    g = 92 + meals + s.rng.normal(0, 6, (len(idx), len(minutes)))
    t = _utc(np.repeat(s.days64[idx], len(minutes)), np.tile(minutes, len(idx)), np.repeat(s.tz[idx], len(minutes)))
    return _columns("sample", {
        "t": t, "tz_offset_min": np.repeat(s.tz[idx], len(minutes)), "type": ["glucose"] * t.size,
        "value": g.ravel().round(), "unit": "mg_dL", "source": "dexcom", "device": DEVICE_NAMES["dexcom"],
    })


def _concat(shape: str, tables: list[pa.Table]) -> pa.Table:
    tables = [t for t in tables if t.num_rows]
    loose = pa.schema([f.with_nullable(True) for f in schema.SHAPES[shape]])
    return pa.concat_tables([t.cast(loose) for t in tables]) if tables else schema.empty(shape).cast(loose)


def generate(p: Persona) -> dict[str, dict[str, pa.Table]]:
    """All of one persona's data: source -> shape -> table, every table schema-valid."""
    s = _Day(p)
    sl, act = _sleep(p, s), _activity(p, s)
    out: dict[str, dict[str, list[pa.Table]]] = {}

    def add(source: str, shape: str, t: pa.Table) -> None:
        out.setdefault(source, {}).setdefault(shape, []).append(t)

    sleep_source = next((d for d in SLEEP_SOURCES if d in p.devices), None)
    for source in p.devices:
        if source in ("withings", "dexcom"):
            continue
        mask = s.worn
        values: dict[str, np.ndarray] = {}
        overlap = source == "apple" and sleep_source != "apple" and p.seed % 3 == 0
        if source == sleep_source or overlap:
            nightly = {k: v for k, v in sl.items() if not k.startswith("_")}
            if overlap:
                nightly = {k: nightly[k] for k in ("sleep.duration", "hr.resting")}
                nightly["sleep.duration"] = np.round(nightly["sleep.duration"] + 12, 1)
            if source == "apple" and "hrv.rmssd.nightly" in nightly:
                # Apple Watch measures HRV as SDNN spot readings and reports no efficiency or latency.
                rmssd = nightly.pop("hrv.rmssd.nightly")
                nightly.pop("sleep.efficiency", None), nightly.pop("sleep.latency", None)
                for at in (60, 180, 300):
                    idx = np.flatnonzero(mask)
                    sdnn = (rmssd[idx] * 1.1 + s.rng.normal(0, 4, len(idx))).clip(15, 110).round(1)
                    add(source, "sample", _point_samples(source, s, "hrv.sdnn", idx, sdnn, at))
            values.update(nightly)
        if source != "whoop":
            bias = 0.92 if source == "oura" else 1.0
            values["steps.total"] = np.round(act["steps.total"] * bias)
        if source in ("apple", "garmin"):
            values["active_energy.total"] = act["active_energy.total"]
        values.update(_scores(source, sl, act, p, s))
        add(source, "daily", _daily_table(source, s, values, mask))
        if source == sleep_source:
            add(source, "interval", _sleep_intervals(source, p, s, sl, mask))
            add(source, "sample", _heart_rate(source, p, s, sl, act, mask))
        if source in ("apple", "garmin", "whoop"):
            add(source, "interval", _workouts(source, p, s, act, mask))
        if source in ("apple", "garmin"):
            idx = np.flatnonzero(mask)[::30]
            add(source, "sample", _point_samples(source, s, "vo2max", idx, 46 - 0.25 * (p.age - 30)
                                                 + s.rng.normal(0, 0.8, len(idx)).round(1), 12 * 60))

    if "withings" in p.devices:
        idx = np.flatnonzero(s.rng.random(s.n) < 0.6)
        trend = 72 + np.cumsum(s.rng.normal(0, 0.08, s.n))
        add("withings", "sample", _point_samples("withings", s, "weight", idx, trend[idx].round(1), 7 * 60 + 15))
        add("withings", "sample", _point_samples("withings", s, "body_fat", idx,
                                                 (22 + s.rng.normal(0, 0.5, len(idx))).round(1), 7 * 60 + 15))
    if "dexcom" in p.devices:
        add("dexcom", "sample", _glucose(s))

    rows = list(s.adherence)
    if p.logs_tags:
        logged = s.rng.random(s.n) < 0.85
        for tag, arr in (("alcohol", s.alcohol), ("caffeine_after_2pm", s.caffeine), ("late_meal", s.late_meal),
                         ("sick", s.ill), ("travel", (s.tz != p.home_tz_min).astype(float))):
            rows += [(s.dates[i], tag, "yes") for i in np.flatnonzero((arr > 0) & logged)]
    if rows:
        rows.sort()
        add("manual", "annotation", _columns("annotation", {
            "date": [r[0] for r in rows], "tag": [r[1] for r in rows], "value": [r[2] for r in rows],
            "source": "manual",
        }))
    if p.tracks_cycle:
        day_in_cycle = np.arange(s.n) % 28
        flow = np.select([day_in_cycle < 2, day_in_cycle < 5], [3.0, 1.0], 0.0)
        add("manual", "daily", _daily_table("manual", s, {"menstrual.flow": flow}, day_in_cycle < 5))

    return {src: {shape: _concat(shape, ts) for shape, ts in shapes.items()} for src, shapes in out.items()}


_FIRST = [
    "Maya", "Dan", "Priya", "Theo", "Lena", "Kofi", "Ines", "Sam", "Yuki", "Omar", "Ava", "Jonah", "Rosa", "Ethan",
    "Mei", "Luca", "Zara", "Felix", "Nia", "Arjun", "Clara", "Diego", "Hana", "Isaac", "June", "Kai", "Leila",
    "Marco", "Noor", "Oscar", "Pia", "Quinn", "Ravi", "Sofia", "Tomas", "Uma", "Vera", "Wes", "Xin", "Yara",
    "Zeke", "Bea", "Cyrus", "Dina", "Emil", "Freya", "Gus", "Hugo", "Iris", "Jade",
]
_SUFFIX = ["", ".runs", "_sleeps", ".hrv", "lifts", ".zone2", "_qs", ".data", "cycles", ".n1",
           "k", "_m", "2", "_wakes", "rides", ".rem", "_lab", "_t", ".io", "88", "sleeps", "_b"]
_CITIES = [
    ("New York", -300), ("San Francisco", -480), ("London", 0), ("Berlin", 60), ("Austin", -360),
    ("Toronto", -300), ("Sydney", 660), ("Bangalore", 330), ("Tokyo", 540), ("Mexico City", -360),
]
_COMBOS = [
    ["oura"], ["whoop"], ["apple"], ["garmin"], ["oura", "apple"], ["whoop", "apple"], ["garmin", "withings"],
    ["oura", "withings"], ["apple", "dexcom"], ["whoop", "withings"], ["oura", "apple", "withings"],
]
# slug -> (outcome, mean effect, between-person sd, adherence tag); signs follow "better" for each outcome.
PROTOCOL_EFFECTS = {
    "caffeine-cutoff": ("sleep.stage.deep.duration", 9.0, 7.0, "caffeine_cutoff_2pm"),
    "magnesium-glycinate": ("sleep.latency", -2.5, 3.5, "magnesium_glycinate"),
    "mouth-taping": ("sleep.efficiency", 0.8, 1.5, "mouth_tape"),
    "morning-light": ("sleep.latency", -4.5, 3.5, "morning_light"),
    "alcohol-free-weeks": ("hrv.rmssd.nightly", 5.5, 4.0, "alcohol_free"),
    "sauna": ("sleep.stage.deep.duration", 5.0, 6.0, "sauna_session"),
    "zone2-cardio": ("hr.resting", -1.4, 1.0, "zone2_cardio"),
    "no-screens-before-bed": ("sleep.latency", -3.5, 4.0, "screens_off_before_bed"),
    "fixed-wake-time": ("sleep.efficiency", 1.4, 1.5, "fixed_wake_time"),
    "early-last-meal": ("hr.resting", -0.9, 1.2, "early_last_meal"),
}
_BIOS = {
    "scale": ["Weigh-ins most mornings, nothing else.", "Tracking a slow cut, one weigh-in at a time."],
    "cgm": ["Trying to read my own glucose.", "Wearing a CGM to see what lunch actually does.",
            "Prediabetic and paying attention."],
    "new": ["New to tracking.", "Two weeks in. Already obsessed.", "Just got a ring. Be gentle."],
    "running": ["Chasing a sub-3 marathon.", "Zone 2 everything.", "Base miles, mostly.",
                "Ultra in the spring, sleep in the meantime."],
    "cycling": ["Cyclist. Watching HRV before hard days.", "Commuter miles and weekend climbs."],
    "strength": ["Lifting, mostly.", "Powerlifter learning to care about sleep."],
    "alcohol": ["Learning what alcohol actually does to me.", "Dry January turned into a dataset.",
                "Two glasses of wine, measured."],
    "short_sleep": ["Fixing my sleep after a newborn.", "Shift work survivor.", "Night owl in a 9-to-5."],
    "experimenter": ["n=1 experiments on caffeine.", "Running my own sleep experiments.", "Biohacking on a budget.",
                     "Every habit is a hypothesis."],
    "general": ["Post-COVID recovery log.", "Data person, curious about my own.", "Just here to compare nights.",
                "Teacher. Sleep is my whole personality now.", "Watching my resting heart rate like a stock.",
                "Desk job, trying to move more.", "Recovering from burnout, slowly.", "Parent of two, tracking everything.",
                "Back from injury, rebuilding.", "Sleep nerd.", "Mostly here for the HRV.",
                "Nurse on rotating shifts.", "Grad student, sleeping like one.", "Trying to stop doomscrolling at 1am.",
                "Retired and finally sleeping in.", "Climber. Rest days are data too.", "Remote worker, no commute, no steps.",
                "Training for my first half.", "Swimmer. Early mornings.", "Cutting back on caffeine, slowly.",
                "Software engineer, recovering night owl.", "Two dogs, many walks.", "Chronic insomnia, cautiously optimistic.",
                "Yoga in the morning, data at night.", "Just curious what the ring knows.", "Long-COVID, pacing carefully.",
                "Coach. I ask my athletes to share, so I do too.", "Moved time zones twice this year.",
                "Perimenopause and paying attention.", "Bad sleeper, good spreadsheets.", "Weekend warrior."],
}


def _bio(p: Persona, used: set[str]) -> str:
    """A bio that agrees with the data: a glucose bio means a CGM, a marathoner trains, and so on."""
    if p.devices == ["withings"]:
        kind = "scale"
    elif "dexcom" in p.devices:
        kind = "cgm"
    elif p.days < 60:
        kind = "new"
    elif p.workouts_per_week >= 4:
        kind = p.sport
    elif p.drinks_per_week > 3.5:
        kind = "alcohol"
    elif p.sleep_need_min < 435:
        kind = "short_sleep"
    elif p.runs:
        kind = "experimenter"
    else:
        kind = "general"
    pool = _BIOS[kind] + _BIOS["general"]
    bio = next((b for b in pool if b not in used), f"{pool[len(used) % len(pool)][:-1]}, again.")
    used.add(bio)
    return bio
_ARCHETYPES = [
    dict(devices=["oura", "apple"], days=730, logs_tags=True, travel=2, runs=2, workouts_per_week=4),
    dict(devices=["whoop"], days=540, logs_tags=True, drinks_per_week=4.0, runs=1),
    dict(devices=["apple", "dexcom"], days=200, logs_tags=True, runs=1),
    dict(devices=["garmin", "withings"], days=690, workouts_per_week=6, sport="running"),
    dict(devices=["withings"], days=400, public=True),
    dict(devices=["oura"], days=21, logs_tags=False, wear_rate=0.8),
    dict(devices=["oura"], days=380, public=False, tracks_cycle=True, logs_tags=True),
    dict(devices=["whoop", "apple"], days=450, logs_tags=True, runs=1, seed_mod3=True),
    dict(devices=["apple"], days=300, logs_tags=True, travel=2),
    dict(devices=["oura", "withings"], days=365, logs_tags=True, runs=1, ongoing=True),
]


def personas(n: int = 50, seed: int = 7, end: date = END) -> list[Persona]:
    """A deliberately uneven cohort: archetypes that cover the edge cases, then random people."""
    rng = np.random.default_rng(seed)
    out, used_bios = [], set()
    for i in range(n):
        spec = dict(_ARCHETYPES[i]) if i < len(_ARCHETYPES) else {}
        first = _FIRST[i % len(_FIRST)]
        city, tz = _CITIES[int(rng.integers(len(_CITIES)))]
        p_seed = int(rng.integers(1, 1_000_000))
        if spec.pop("seed_mod3", False):
            p_seed -= p_seed % 3
        devices = spec.pop("devices", None) or list(_COMBOS[int(rng.integers(len(_COMBOS)))])
        days = spec.pop("days", None) or int(rng.choice([45, 90, 180, 270, 365, 400, 450, 540, 600, 730],
                                                         p=[.05, .07, .1, .1, .2, .14, .1, .1, .07, .07]))
        n_trips, n_runs = spec.pop("travel", int(rng.random() < 0.3)), spec.pop("runs", None)
        ongoing = spec.pop("ongoing", False)
        logs = spec.pop("logs_tags", bool(rng.random() < 0.55))
        age = int(rng.choice([20, 25, 30, 35, 40, 45, 50, 55]))
        p = Persona(
            handle=first.lower() + _SUFFIX[i % len(_SUFFIX)] + (str(i // len(_FIRST)) if i >= len(_FIRST) else ""),
            devices=devices, days=days, end=end, seed=p_seed, name=f"{first} {chr(65 + int(rng.integers(26)))}.",
            city=city, home_tz_min=tz, age_band=f"{age}-{age + 4}",
            chronotype_min=float(rng.normal(215, 40)), sleep_need_min=float(rng.normal(450, 25)),
            hrv_base=float(np.clip(rng.lognormal(math.log(70 - 0.7 * age), 0.25), 18, 140)),
            rhr_base=float(rng.normal(58, 6)), steps_base=float(rng.lognormal(math.log(8000), 0.3)),
            workouts_per_week=float(rng.uniform(0.5, 5)), sport=str(rng.choice(["running", "cycling", "strength"])),
            drinks_per_week=float(rng.uniform(0, 5)), late_caffeine_rate=float(rng.uniform(0, 0.5)),
            logs_tags=logs, wear_rate=float(rng.uniform(0.75, 0.99)), public=bool(rng.random() > 0.08),
            tracks_cycle=bool(rng.random() < 0.15),
        )
        for k, v in spec.items():
            setattr(p, k, v)
        if i >= len(_ARCHETYPES) and rng.random() < 0.25:
            p.end = end - timedelta(days=int(rng.integers(6, 90)))
        start = p.end - timedelta(days=p.days - 1)
        for _ in range(n_trips if p.days > 40 else 0):
            trip = start + timedelta(days=int(rng.integers(5, p.days - 15)))
            p.travel_trips.append((trip, int(rng.integers(4, 11)), int(rng.choice([c[1] for c in _CITIES]))))
        if n_runs is None:
            n_runs = int(rng.choice([0, 1, 2], p=[0.5, 0.35, 0.15])) if logs and p.days >= 60 else 0
        for r in range(n_runs):
            slug = str(rng.choice(list(PROTOCOL_EFFECTS)))
            outcome, mean, sd, tag = PROTOCOL_EFFECTS[slug]
            latest = p.days - (10 if ongoing and r == n_runs - 1 else 29)
            offset = int(rng.integers(14, max(15, latest)))
            p.runs.append(RunSpec(protocol=slug, start=start + timedelta(days=offset), outcome=outcome,
                                  effect=float(rng.normal(mean, sd)), adherence=float(rng.uniform(0.55, 0.98)),
                                  adherence_tag=tag))
        if p.workouts_per_week >= 4:
            p.rhr_base, p.hrv_base = p.rhr_base - 6, p.hrv_base * 1.2
        p.bio = _bio(p, used_bios)
        out.append(p)
    return out


_SLUGS = {"oura": "oura-ring", "whoop": "whoop", "apple": "apple-health", "garmin": "garmin",
          "withings": "withings-scale", "dexcom": "cgm"}
_TITLES = {"oura": "Oura Ring", "whoop": "WHOOP", "apple": "Apple Health", "garmin": "Garmin",
           "withings": "Withings scale", "dexcom": "Dexcom CGM"}


def _windows(n: int) -> list[tuple[int, int]]:
    if n <= 30:
        return [(0, n // 2), (n // 2, n)]
    first = n - 90 if n > 120 else n // 2
    cuts = [0, first]
    while cuts[-1] + 30 <= n - 28:
        cuts.append(cuts[-1] + 30)
    while cuts[-1] + 7 < n:
        cuts.append(cuts[-1] + 7)
    return list(zip(cuts, cuts[1:] + [n]))


def _slice(shape: str, t: pa.Table, lo: date, hi: date) -> pa.Table:
    col = t[{"sample": "t", "interval": "start"}.get(shape, "date")]
    day = pc.cast(col, pa.date32()) if shape in ("sample", "interval") else col
    return t.filter(pc.and_(pc.greater_equal(day, pa.scalar(lo)), pc.less(day, pa.scalar(hi))))


def _monthly(n: int, first: int) -> list[tuple[int, int]]:
    cuts = list(range(first, n, 30)) + [n]
    return list(zip(cuts, cuts[1:]))


def _message(sources: list[str], first: bool) -> str:
    live = [LIVE_SOURCES[s] for s in sources if s in LIVE_SOURCES]
    files = [FILE_SOURCES[s] for s in sources if s in FILE_SOURCES]
    if first:
        return "Import " + ", ".join(live + files + (["check-ins"] if "manual" in sources else [])) + " history"
    parts = (["Sync " + ", ".join(live)] if live else []) + (["Import " + ", ".join(files) + " export"] if files else [])
    return "; ".join(parts) or "Daily check-ins"


def seed(root: Path | str, n: int = 50, seed: int = 7, end: date = END, max_days: int | None = None) -> dict:
    """Write a cohort's repos, commit history and social graph under `root` (store/ + seed.json)."""
    root = Path(root)
    store = Store(root / "store")
    rng = np.random.default_rng(seed + 1)
    users, repos, commits, runs, total_rows = [], [], [], [], 0
    cohort = personas(n, seed, end)
    for p in cohort:
        if max_days:
            p.days = min(p.days, max_days)
            p.runs = [r for r in p.runs if r.start >= p.end - timedelta(days=p.days - 1)]
        tables = generate(p)
        start = p.end - timedelta(days=p.days - 1)
        primary = p.devices[0]
        years = f"{start.year}" if start.year == p.end.year else f"{start.year}-{p.end.year}"
        repo_id = f"{p.handle}/{_SLUGS[primary]}-{years}"
        reg = schema.registry().types
        present = {ty for shapes in tables.values() for sh, t in shapes.items() if sh != "annotation"
                   for ty in pc.unique(t["type"]).to_pylist()}
        parent = None
        windows = _windows(p.days)
        live = [s for s in tables if s not in FILE_SOURCES]
        files = [s for s in tables if s in FILE_SOURCES]
        events = [(windows[0][1], 0, list(tables), 0, windows[0][1])]
        events += [(hi, 0, live, lo, hi) for lo, hi in windows[1:]]
        events += [(hi, 1, files, lo, hi) for lo, hi in _monthly(p.days, windows[0][1])]
        for k, (_, _, sources, lo, hi) in enumerate(sorted(events)):
            d_lo, d_hi = start + timedelta(days=lo), start + timedelta(days=hi)
            window: dict[str, list[pa.Table]] = {}
            touched = []
            for source in sources:
                for shape, t in tables[source].items():
                    part = _slice(shape, t, d_lo, d_hi)
                    if part.num_rows:
                        window.setdefault(shape, []).append(part)
                        touched.append(source)
            if not window:
                continue
            batch = {shape: _concat(shape, ts) for shape, ts in window.items()}
            at = datetime.combine(d_hi, datetime.min.time(), timezone.utc) + timedelta(hours=7, minutes=k % 50)
            message = _message(sorted(set(touched)), parent is None)
            cid = store.commit(repo_id, batch, message, at=at)
            commits.append({"id": cid, "repo": repo_id, "parent": parent, "message": message,
                            "created_at": at.isoformat(), "added": store.manifest(cid)["added"]})
            parent = cid
        total_rows += sum(t.num_rows for shapes in tables.values() for t in shapes.values())
        extra_private = ["weight"] if p.seed % 5 == 0 and "weight" in present else []
        users.append({
            "handle": p.handle, "name": p.name, "bio": p.bio, "city": p.city, "tz_offset_min": p.home_tz_min,
            "devices": p.devices, "age_band": p.age_band, "joined": start.isoformat(), "hue": p.seed % 360,
        })
        repos.append({
            "id": repo_id, "owner": p.handle, "slug": repo_id.split("/")[1],
            "title": " + ".join(_TITLES[d] for d in p.devices) + f" · {years.replace('-', '–')}",
            "description": f"{p.days} days of {', '.join(_TITLES[d] for d in p.devices)} data.",
            "visibility": "public" if p.public else "private", "sources": sorted(tables),
            "private_types": sorted({t for t in present if reg[t].sensitive} | set(extra_private)),
            "types": sorted(present), "start": start.isoformat(), "end": p.end.isoformat(), "head": parent,
        })
        for r in p.runs:
            r_end = r.start + timedelta(days=4 * r.phase_days - 1)
            runs.append({
                "protocol": r.protocol, "user": p.handle, "repo": repo_id, "start": r.start.isoformat(),
                "end": r_end.isoformat(), "design": "ABAB", "phase_days": r.phase_days,
                "adherence_tag": r.adherence_tag, "status": "completed" if r_end <= p.end else "active",
                "_truth": {"outcome": r.outcome, "effect": round(r.effect, 2), "adherence": round(r.adherence, 2)},
            })
    handles = [u["handle"] for u in users]
    pull = np.array([5.0 if i in (0, 1, 3, 7) else 1.0 for i in range(len(handles))])
    stars, follows = set(), set()
    for i, h in enumerate(handles):
        w = pull.copy()
        w[i] = 0
        w = w / w.sum()
        for j in rng.choice(len(handles), size=min(len(handles) - 1, int(rng.poisson(3))), replace=False, p=w):
            if repos[j]["visibility"] == "public":
                stars.add((h, repos[j]["id"]))
        for j in rng.choice(len(handles), size=min(len(handles) - 1, int(rng.poisson(4))), replace=False, p=w):
            follows.add((h, handles[j]))
    meta = {
        "generated_for": end.isoformat(), "users": users, "repos": repos, "commits": commits, "runs": runs,
        "stars": [{"user": u, "repo": r} for u, r in sorted(stars)],
        "follows": [{"follower": a, "followee": b} for a, b in sorted(follows)],
    }
    (root / "seed.json").write_text(json.dumps(meta, indent=1))
    return {"users": len(users), "repos": len(repos), "commits": len(commits), "rows": total_rows}


if __name__ == "__main__":
    import argparse
    import time

    ap = argparse.ArgumentParser(description="Write the synthetic cohort: store/ chunks plus seed.json")
    ap.add_argument("--out", default="data", type=Path)
    ap.add_argument("-n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    began = time.perf_counter()
    print(json.dumps({**seed(args.out, args.n, args.seed), "seconds": round(time.perf_counter() - began, 1)}))
