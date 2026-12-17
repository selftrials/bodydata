"""A realistic synthetic Apple Health export: years of Watch, iPhone and scale data, written type by type the
way iOS writes export.xml. For benchmarks and demos; its output is large and must never be committed.

    uv run python -m selftrials_ingest.synth_apple --out /tmp/export.zip --days 1800   # about 2 GB of XML
"""

from __future__ import annotations

import argparse
import io
import json
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import IO

import numpy as np

DAY = 86_400
HMS = [f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}" for s in range(DAY)]
HK, CAT = "HKQuantityTypeIdentifier", "HKCategoryTypeIdentifier"
STAGE = {"core": "AsleepCore", "deep": "AsleepDeep", "rem": "AsleepREM", "awake": "Awake"}
SPORTS = {"run": "Running", "strength": "TraditionalStrengthTraining", "cycle": "Cycling", "hike": "Hiking"}
HEADER = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE HealthData [
<!-- HealthKit Export Version: 14 -->
<!ELEMENT HealthData (ExportDate,Me,(Record|Correlation|Workout|ActivitySummary|ClinicalRecord|Audiogram|VisionPrescription)*)>
<!ATTLIST HealthData locale CDATA #REQUIRED>
<!ELEMENT ExportDate EMPTY>
<!ATTLIST ExportDate value CDATA #REQUIRED>
<!ELEMENT Me EMPTY>
<!ATTLIST Me HKCharacteristicTypeIdentifierDateOfBirth CDATA #REQUIRED HKCharacteristicTypeIdentifierBiologicalSex CDATA #REQUIRED>
<!ELEMENT Record ((MetadataEntry|HeartRateVariabilityMetadataList)*)>
<!ATTLIST Record type CDATA #REQUIRED unit CDATA #IMPLIED value CDATA #IMPLIED sourceName CDATA #REQUIRED sourceVersion CDATA #IMPLIED device CDATA #IMPLIED creationDate CDATA #IMPLIED startDate CDATA #REQUIRED endDate CDATA #REQUIRED>
<!ELEMENT Workout ((MetadataEntry|WorkoutEvent|WorkoutRoute|WorkoutStatistics)*)>
<!ELEMENT ActivitySummary EMPTY>
<!ELEMENT ClinicalRecord EMPTY>
<!ATTLIST ClinicalRecord type CDATA #REQUIRED identifier CDATA #REQUIRED sourceName CDATA #REQUIRED sourceURL CDATA #REQUIRED fhirVersion CDATA #REQUIRED receivedDate CDATA #REQUIRED resourceFilePath CDATA #REQUIRED>
]>
<HealthData locale="en_US">
 <ExportDate value="{exported}"/>
 <Me HKCharacteristicTypeIdentifierDateOfBirth="1991-04-12" HKCharacteristicTypeIdentifierBiologicalSex="HKBiologicalSexFemale" HKCharacteristicTypeIdentifierBloodType="HKBloodTypeNotSet" HKCharacteristicTypeIdentifierFitzpatrickSkinType="HKFitzpatrickSkinTypeNotSet" HKCharacteristicTypeIdentifierCardioFitnessMedicationsUse="None"/>
"""


def _device(name: str, model: str, hardware: str, software: str, addr: str) -> str:
    return (f"&lt;&lt;HKDevice: 0x{addr}&gt;, name:{name}, manufacturer:Apple Inc., model:{model}, "
            f"hardware:{hardware}, software:{software}&gt;")


WATCH_OLD = ('sourceName="Avery’s Apple Watch" sourceVersion="9.6" device="'
             + _device("Apple Watch", "Watch", "Watch6,2", "9.6", "283e2a580") + '"')
WATCH_NEW = ('sourceName="Avery’s Apple Watch" sourceVersion="10.2" device="'
             + _device("Apple Watch", "Watch", "Watch7,1", "10.2", "2817c4f00") + '"')
PHONE = ('sourceName="Avery’s iPhone" sourceVersion="17.1" device="'
         + _device("iPhone", "iPhone", "iPhone14,2", "17.1", "281b9d0a0") + '"')
SCALE = 'sourceName="Withings" sourceVersion="6080301"'
CLOCK = 'sourceName="Clock" sourceVersion="17.1"'
CALM = 'sourceName="Calm" sourceVersion="6.31"'
FOOD = 'sourceName="MyFitnessPal" sourceVersion="24.1.0"'
HEALTH = 'sourceName="Health" sourceVersion="17.1"'
# (type, unit, mean per meal, spread): what a food-logging app writes to Health for each logged meal.
MEAL = (("DietaryEnergyConsumed", "kcal", 620, 180), ("DietaryProtein", "g", 32, 10), ("DietaryCarbohydrates", "g", 70, 22),
        ("DietaryFatTotal", "g", 24, 8), ("DietaryFiber", "g", 8, 3), ("DietarySugar", "g", 18, 7), ("DietarySodium", "mg", 820, 260))
# (LOINC, name as printed, unit, mean, spread, reference low, reference high) of a routine panel from a lab company.
PANEL = (("2093-3", "Cholesterol, Total", "mg/dL", 188, 18, None, 199), ("2085-9", "HDL Cholesterol", "mg/dL", 58, 6, 39, None),
         ("13457-7", "LDL-Cholesterol", "mg/dL", 108, 15, None, 99), ("2571-8", "Triglycerides", "mg/dL", 96, 25, None, 149),
         ("2345-7", "Glucose", "mg/dL", 91, 6, 65, 99), ("4548-4", "Hemoglobin A1c", "%", 5.3, 0.15, None, 5.6),
         ("30522-7", "HS CRP", "mg/L", 0.9, 0.5, None, 1.0), ("2276-4", "Ferritin", "ng/mL", 62, 18, 16, 154),
         ("62292-8", "Vitamin D, 25-Hydroxy", "ng/mL", 34, 7, 30, 100), ("3016-3", "TSH", "mIU/L", 1.8, 0.5, 0.4, 4.5))
LAB = ("Example Diagnostics", "https://fhir.example-diagnostics.test/r4/", "4.0.1")
CLINIC = ("Lakeside Clinic", "https://portal.lakeside-clinic.test/dstu2/", "1.0.2")
ECG_RATE, ECG_SECONDS = 512, 30


@dataclass
class Plan:
    """Per-day latent state; local seconds count from midnight of day 0 in that day's own offset."""

    start: date
    tz: np.ndarray
    worn: np.ndarray
    phone: np.ndarray
    sick: np.ndarray
    rhr: np.ndarray
    hrv: np.ndarray
    wake: np.ndarray
    bed: np.ndarray
    steps: np.ndarray
    workouts: list[list[tuple[int, int, str]]] = field(default_factory=list)

    @property
    def days(self) -> int:
        return len(self.tz)

    def at(self, d: int, sec: float) -> int:
        """Day d's local wall-clock second as an absolute (UTC) second, so offset changes never reorder time."""
        return d * DAY + int(sec) - int(self.tz[min(max(d, 0), self.days - 1)]) * 60


def _us_dst(d: date) -> bool:
    second_sunday_march = date(d.year, 3, 8) + timedelta(days=(6 - date(d.year, 3, 8).weekday()) % 7)
    first_sunday_nov = date(d.year, 11, 1) + timedelta(days=(6 - date(d.year, 11, 1).weekday()) % 7)
    return second_sunday_march <= d < first_sunday_nov


def _episodes(rng: np.random.Generator, n: int, per_year: float, lo: int, hi: int) -> np.ndarray:
    mask = np.zeros(n, bool)
    for start in rng.choice(n, size=max(1, int(n / 365 * per_year)), replace=False):
        mask[start:start + int(rng.integers(lo, hi + 1))] = True
    return mask


def plan(days: int, end: date = date(2026, 11, 14), seed: int = 7) -> Plan:
    rng = np.random.default_rng(seed)
    start = end - timedelta(days=days - 1)
    dates = [start + timedelta(days=i) for i in range(days)]
    dst = np.array([_us_dst(d) for d in dates])
    travel = _episodes(rng, days, 2, 7, 12)
    tz = np.where(travel, np.where(dst, 120, 60), np.where(dst, -240, -300)).astype(int)
    sick = _episodes(rng, days, 3, 3, 7)
    worn = ~_episodes(rng, days, 5, 1, 4) & (rng.random(days) > 0.03)
    weekend = np.array([d.weekday() >= 5 for d in dates])
    noise = np.zeros(days)
    for i in range(1, days):
        noise[i] = 0.7 * noise[i - 1] + rng.normal(0, 1.2)
    trend = np.linspace(61, 57, days)
    rhr = trend + noise + 5.5 * sick + 1.8 * travel + 1.1 * np.roll(weekend, 1) + rng.normal(0, 0.6, days)
    hrv = np.clip(np.linspace(44, 50, days) - 1.6 * (rhr - trend) + rng.normal(0, 5, days), 14, 120)
    wake = (6.75 * 3600 + 3600 * weekend + rng.normal(0, 1500, days)).astype(int)
    bed = (23.3 * 3600 + 2700 * weekend + rng.normal(0, 1800, days)).astype(int)
    steps = np.clip(rng.normal(8200, 2600, days) - 3500 * sick, 900, None).astype(int)
    workouts = []
    for i, d in enumerate(dates):
        today = []
        if not sick[i] and worn[i]:
            if d.weekday() in (0, 2, 5) and rng.random() < 0.8:
                today.append((int(17.5 * 3600 + rng.normal(0, 1800)) if d.weekday() != 5 else 9 * 3600,
                              int(rng.integers(28, 65)), "run"))
            elif d.weekday() in (1, 3) and rng.random() < 0.6:
                today.append((int(12.25 * 3600 + rng.normal(0, 900)), int(rng.integers(35, 55)), "strength"))
            elif d.weekday() == 6 and rng.random() < 0.35:
                today.append((10 * 3600, int(rng.integers(60, 150)), "cycle" if rng.random() < 0.6 else "hike"))
        workouts.append(today)
    return Plan(start, tz, worn, rng.random(days) > 0.04, sick, rhr, hrv, wake, bed, steps, workouts)


class _Writer:
    def __init__(self, out: IO[str], p: Plan):
        self.out, self.p, self.records = out, p, 0
        self.prefix = [f"{p.start + timedelta(days=i):%Y-%m-%d} " for i in range(-1, p.days + 2)]
        self.off = {m: f" {'-' if m < 0 else '+'}{abs(m) // 60:02d}{abs(m) % 60:02d}" for m in set(p.tz.tolist())}
        self.upgrade = p.days // 2

    def local(self, a: int) -> tuple[int, int]:
        off = int(self.p.tz[min(max(a // DAY, 0), self.p.days - 1)])
        return a + off * 60, off

    def ts(self, a: int) -> str:
        wall, off = self.local(a)
        return self.prefix[wall // DAY + 1] + HMS[wall % DAY] + self.off[off]

    def watch(self, day: int) -> str:
        return WATCH_NEW if day >= self.upgrade else WATCH_OLD

    def record(self, kind: str, src: str, unit: str | None, a: int, b: int, value, body: str = "") -> None:
        unit_attr = f' unit="{unit}"' if unit else ""
        head = (f' <Record type="{kind}" {src}{unit_attr} creationDate="{self.ts(b + 41)}" startDate="{self.ts(a)}" '
                f'endDate="{self.ts(b)}" value="{value}"')
        self.out.write(f"{head}>\n{body} </Record>\n" if body else f"{head}/>\n")
        self.records += 1


def _beats(w: _Writer, rng: np.random.Generator, t: int, mean_ms: float, sdnn_ms: float) -> tuple[np.ndarray, str]:
    """A minute of beat-to-beat intervals with this spread, and the beats as Health writes them: local clock times to a
    hundredth of a second, each beside its whole-number rate from the interval that ends at it."""
    rr = np.clip(mean_ms + sdnn_ms * rng.standard_normal(int(60_000 // mean_ms) - 1), 300, 2000)
    wall = w.local(t)[0] + float(rng.uniform(0.3, 2.0)) + np.concatenate([[0.0], np.cumsum(rr) / 1000])
    rates = np.concatenate([[round(60_000 / mean_ms)], np.round(60_000 / rr)])
    lines = []
    for at, bpm in zip(wall, rates):
        centis = round(at * 100)
        clock = centis // 100 % DAY
        lines.append(f'   <InstantaneousBeatsPerMinute bpm="{int(bpm)}" time="{(clock // 3600 - 1) % 12 + 1}:{clock // 60 % 60:02d}:'
                     f'{clock % 60:02d}.{centis % 100:02d} {"AM" if clock < 43200 else "PM"}"/>\n')
    return rr, "".join(lines)


def _awake(p: Plan, d: int) -> tuple[int, int]:
    return p.at(d, p.wake[d]), p.at(d, p.bed[d])


def _night_span(p: Plan, d: int) -> tuple[int, int]:
    """Bedtime on day d-1 to waking on day d; a flight east can squeeze it, but never below three hours."""
    start = p.at(d - 1, p.bed[d - 1])
    return start, max(p.at(d, p.wake[d]), start + 3 * 3600)


def _spaced(rng: np.random.Generator, a: int, b: int, mean: float) -> np.ndarray:
    n = max(1, int((b - a) / mean * 1.3) + 4)
    times = a + np.cumsum(rng.exponential(mean, n)).astype(int)
    return times[times < b]


def _night(p: Plan, rng: np.random.Generator, d: int) -> list[tuple[int, int, str]]:
    """The night ending on the morning of day d, as (start, end, stage) segments in roughly 90-minute cycles."""
    t, end = _night_span(p, d)
    t += int(rng.integers(300, 1500))
    segments, cycle = [], 0
    while t < end - 600:
        deep = max(0, int(rng.normal(1500 - 380 * cycle, 300)))
        rem = max(300, int(rng.normal(900 + 300 * cycle, 240)))
        for stage, length in (("core", int(rng.normal(1800, 400))), ("deep", deep), ("core", 1200), ("rem", rem)):
            if length > 60 and t < end:
                segments.append((t, min(end, t + length), stage))
                t = min(end, t + length)
        if rng.random() < 0.55 and t < end:
            segments.append((t, min(end, t + int(rng.integers(60, 420))), "awake"))
            t = segments[-1][1]
        cycle += 1
    return segments


def _hr_times(p: Plan, rng: np.random.Generator, d: int) -> list[tuple[int, float, bool]]:
    a, b = _awake(p, d)
    rhr = float(p.rhr[d])
    out = [(int(t), rhr + 14 + rng.normal(0, 7), True) for t in _spaced(rng, a, b, 290)]
    if d:
        night_a, morning = _night_span(p, d)
        out += [(int(t), rhr - 3 + rng.normal(0, 2.5), True) for t in _spaced(rng, night_a, morning, 420)]
    for start, minutes, sport in p.workouts[d]:
        peak = 158 if sport == "run" else 128 if sport != "strength" else 118
        ts = np.arange(p.at(d, start), p.at(d, start) + minutes * 60, 5)
        ramp = np.minimum(1, (ts - ts[0]) / 420)
        out += [(int(t), rhr + (peak - rhr) * r + rng.normal(0, 4), False) for t, r in zip(ts, ramp)]
    return sorted(out)


def _quantities(w: _Writer, rng: np.random.Generator) -> None:
    p = w.p
    days = range(p.days)
    for d in days:  # StepCount and distance, Watch and iPhone overlapping as they do in real exports
        a, b = _awake(p, d)
        for src, share, on in ((w.watch(d), 0.62, p.worn[d]), (PHONE, 0.48, p.phone[d])):
            if not on:
                continue
            times = _spaced(rng, a, b, 420 if src == PHONE else 300)
            per = p.steps[d] * share / max(1, len(times))
            for t in times:
                span = int(rng.integers(60, 600))
                w.record(f"{HK}StepCount", src, "count", int(t), int(t) + span, max(1, int(rng.normal(per, per / 3))))
    for d in days:
        a, b = _awake(p, d)
        for src, on in ((w.watch(d), p.worn[d]), (PHONE, p.phone[d])):
            if on:
                for t in _spaced(rng, a, b, 420 if src == PHONE else 300):
                    w.record(f"{HK}DistanceWalkingRunning", src, "km", int(t), int(t) + 240,
                             f"{abs(rng.normal(0.11, 0.05)):.5f}")
    for kind, mean, per_min in ((f"{HK}BasalEnergyBurned", 170, 1.15), (f"{HK}ActiveEnergyBurned", 80, 0.42)):
        for d in days:
            if not p.worn[d]:
                continue
            a, b = (p.at(d, 0), p.at(d, DAY - 1)) if "Basal" in kind else _awake(p, d)
            src = w.watch(d)
            for t in _spaced(rng, a, b, mean):
                w.record(kind, src, "Cal", int(t), int(t) + int(mean), f"{abs(rng.normal(per_min, 0.2)) * mean / 60:.3f}")
            if "Active" in kind:
                for start, minutes, _ in p.workouts[d]:
                    for m in range(minutes):
                        t = p.at(d, start) + m * 60
                        w.record(kind, src, "Cal", t, t + 60, f"{rng.normal(9.5, 1.5):.3f}")
    for d in days:
        if p.phone[d]:
            a, b = _awake(p, d)
            for t in _spaced(rng, a, b, 5400):
                w.record(f"{HK}FlightsClimbed", PHONE, "count", int(t), int(t) + 30, int(rng.integers(1, 4)))
    for d in days:
        if p.worn[d]:
            src = w.watch(d)
            for start, minutes, _ in p.workouts[d]:
                for m in range(minutes):
                    t = p.at(d, start) + m * 60
                    w.record(f"{HK}AppleExerciseTime", src, "min", t, t + 60, 1)
    for d in days:
        if not p.worn[d]:
            continue
        src, ctx = w.watch(d), '  <MetadataEntry key="HKMetadataKeyHeartRateMotionContext" value="{}"/>\n'
        for t, value, background in _hr_times(p, rng, d):
            w.record(f"{HK}HeartRate", src, "count/min", t, t, round(max(38.0, value)),
                     ctx.format(int(rng.integers(0, 2))) if background else "")
    for d in days:
        if p.worn[d]:
            a, b = _awake(p, d)
            w.record(f"{HK}RestingHeartRate", w.watch(d), "count/min", a, b, round(float(p.rhr[d])))
            w.record(f"{HK}WalkingHeartRateAverage", w.watch(d), "count/min", a, b, round(float(p.rhr[d]) + 41))
    for d in days[1:]:
        if not p.worn[d]:
            continue
        night_a, morning = _night_span(p, d)
        readings = _spaced(rng, night_a, morning + 4 * 3600, 6000)
        for t in readings[np.diff(readings, prepend=-DAY) >= 120]:
            rr, beats = _beats(w, rng, int(t), 60_000 / (float(p.rhr[d]) + 4), max(8.0, rng.normal(float(p.hrv[d]), 7)))
            w.record(f"{HK}HeartRateVariabilitySDNN", w.watch(d), "ms", int(t), int(t) + 60, f"{np.std(rr, ddof=1):.4f}",
                     f"  <HeartRateVariabilityMetadataList>\n{beats}  </HeartRateVariabilityMetadataList>\n")
        for t in _spaced(rng, night_a, morning, 4200):
            w.record(f"{HK}OxygenSaturation", w.watch(d), "%", int(t), int(t), f"{min(1.0, rng.normal(0.965, 0.012)):.2f}")
        for t in _spaced(rng, night_a, morning, 3300):
            w.record(f"{HK}RespiratoryRate", w.watch(d), "count/min", int(t), int(t) + 120, f"{rng.normal(14.6, 0.9):.1f}")
        if d >= w.upgrade:
            w.record(f"{HK}AppleSleepingWristTemperature", w.watch(d), "degC", night_a, morning,
                     f"{rng.normal(35.9, 0.25) + 0.6 * p.sick[d]:.2f}")
    for d in days:
        for start, minutes, sport in p.workouts[d]:
            if sport == "run" and rng.random() < 0.5:
                t = p.at(d, start + minutes * 60)
                w.record(f"{HK}VO2Max", w.watch(d), "mL/min·kg", t, t, f"{42 + 4 * d / p.days + rng.normal(0, 0.8):.2f}",
                         '  <MetadataEntry key="HKVO2MaxTestType" value="2"/>\n')
    lb = 172.0
    for d in days:
        lb += rng.normal(-0.004, 0.15)
        if rng.random() < 0.35:
            t = p.at(d, p.wake[d] + 600)
            fat = round(float(rng.normal(0.24, 0.006)), 3)
            w.record(f"{HK}BodyMass", SCALE, "lb", t, t, f"{lb:.1f}")
            w.record(f"{HK}BodyFatPercentage", SCALE, "%", t, t, f"{fat:.3f}")
            w.record(f"{HK}LeanBodyMass", SCALE, "lb", t, t, f"{lb * (1 - fat):.1f}")
    for d in days:
        if d % 23 == 4:
            t = p.at(d, p.wake[d] + 900)
            w.record(f"{HK}BloodPressureSystolic", SCALE, "mmHg", t, t, int(rng.normal(118, 6)))
            w.record(f"{HK}BloodPressureDiastolic", SCALE, "mmHg", t, t, int(rng.normal(76, 5)))
    for kind, unit, src_of, mean, value in (
        (f"{HK}AppleStandTime", "min", "watch", 1100, lambda: int(rng.integers(1, 6))),
        (f"{HK}EnvironmentalAudioExposure", "dBASPL", "watch", 1800, lambda: f"{rng.normal(64, 8):.4f}"),
        (f"{HK}PhysicalEffort", "kcal/hr·kg", "watch-new", 420, lambda: f"{abs(rng.normal(2.1, 0.9)):.1f}"),
        (f"{HK}HeadphoneAudioExposure", "dBASPL", "phone", 3600, lambda: f"{rng.normal(71, 6):.4f}"),
        (f"{HK}WalkingSpeed", "km/hr", "phone", 3600, lambda: f"{rng.normal(4.9, 0.4):.2f}"),
        (f"{HK}WalkingStepLength", "cm", "phone", 3600, lambda: f"{rng.normal(71, 3):.0f}"),
        (f"{HK}WalkingDoubleSupportPercentage", "%", "phone", 3600, lambda: f"{rng.normal(0.27, 0.01):.3f}"),
        (f"{HK}WalkingAsymmetryPercentage", "%", "phone", 7200, lambda: f"{abs(rng.normal(0.02, 0.02)):.2f}"),
    ):
        for d in days:
            on = p.phone[d] if src_of == "phone" else p.worn[d] and (src_of == "watch" or d >= w.upgrade)
            if on:
                src = PHONE if src_of == "phone" else w.watch(d)
                a, b = _awake(p, d)
                for t in _spaced(rng, a, b, mean):
                    w.record(kind, src, unit, int(t), int(t) + 60, value())


def _categories(w: _Writer, rng: np.random.Generator) -> None:
    p = w.p
    for d in range(1, p.days):
        if p.phone[d]:
            night_a, morning = _night_span(p, d)
            w.record(f"{CAT}SleepAnalysis", CLOCK, None, night_a - 900, morning + 300, "HKCategoryValueSleepAnalysisInBed")
        if p.worn[d] and p.worn[d - 1]:
            for a, b, stage in _night(p, rng, d):
                w.record(f"{CAT}SleepAnalysis", w.watch(d), None, a, b, f"HKCategoryValueSleepAnalysis{STAGE[stage]}")
    for d in range(p.days):
        if p.worn[d]:
            for h in range(int(p.wake[d]) // 3600 + 1, min(24, int(p.bed[d]) // 3600)):
                stood = "Stood" if rng.random() < 0.8 else "Idle"
                w.record(f"{CAT}AppleStandHour", w.watch(d), None, p.at(d, h * 3600), p.at(d, h * 3600) + 3600,
                         f"HKCategoryValueAppleStandHour{stood}")
    for d in range(p.days):
        if rng.random() < 0.3:
            t = p.at(d, p.bed[d] - 1800)
            w.record(f"{CAT}MindfulSession", CALM, None, t, t + 600, "HKCategoryValueNotApplicable")


def _food(w: _Writer, rng: np.random.Generator) -> None:
    """Meals logged in a food app on most days, written type by type like everything else; water and coffee in Health."""
    p = w.p
    meals = [[(p.at(d, int(p.wake[d]) + 1800 + k * 5 * 3600 + int(rng.integers(-1800, 1800))), float(rng.uniform(0.7, 1.3)))
              for k in range(3) if rng.random() < 0.9] if rng.random() < 0.75 else [] for d in range(p.days)]
    for kind, unit, mean, spread in MEAL:
        for d in range(p.days):
            for t, size in meals[d]:
                w.record(f"{HK}{kind}", FOOD, unit, t, t, f"{max(0.0, rng.normal(mean, spread) * size):.1f}")
    for d in range(p.days):
        if meals[d]:
            t = p.at(d, int(p.wake[d]) + 1200)
            w.record(f"{HK}DietaryCaffeine", FOOD, "mg", t, t, f"{rng.normal(95, 15):.0f}")
    for d in range(p.days):
        for k in range(int(rng.integers(0, 5))):
            t = p.at(d, int(p.wake[d]) + 3600 + k * 3 * 3600)
            w.record(f"{HK}DietaryWater", HEALTH, "mL", t, t, 250 if rng.random() < 0.7 else 500)


def _observation(rid: str, loinc: str, name: str, unit: str, value: float, low, high, when: str, r4: bool) -> dict:
    category = {"coding": [{"system": "http://hl7.org/fhir/observation-category", "code": "laboratory"}]}
    obs = {"resourceType": "Observation", "id": rid, "status": "final", "category": [category] if r4 else category,
           "code": {"coding": [{"system": "http://loinc.org", "code": loinc}], "text": name},
           "subject": {"reference": "Patient/synthetic-1"}, "effectiveDateTime": when,
           "performer": [{"display": f"{(LAB if r4 else CLINIC)[0]} Laboratory"}],
           "valueQuantity": {"value": value, "unit": unit, "system": "http://unitsofmeasure.org", "code": unit}}
    bounds = {k: {"value": v, "unit": unit} for k, v in (("low", low), ("high", high)) if v is not None}
    if bounds:
        obs["referenceRange"] = [bounds]
    return obs


def _clinical(w: _Writer, rng: np.random.Generator, files: dict[str, str]) -> None:
    """Health Records from a lab company (R4, a panel every 90 days) and a clinic (DSTU2, yearly), with their JSON."""
    p = w.p

    def record(kind: str, rid: str, origin: tuple[str, str, str], received: int, resource: dict) -> None:
        path = f"clinical-records/{resource['resourceType']}-{rid}.json"
        files[path] = json.dumps(resource, indent=1)
        w.out.write(f' <ClinicalRecord type="HKClinicalTypeIdentifier{kind}Record" identifier="{rid}" sourceName="{origin[0]}" '
                    f'sourceURL="{origin[1]}" fhirVersion="{origin[2]}" receivedDate="{w.ts(received)}" '
                    f'resourceFilePath="/{path}"/>\n')

    def iso(a: int) -> str:
        stamp = w.ts(a)
        return f"{stamp[:10]}T{stamp[11:19]}{stamp[20:23]}:{stamp[23:25]}"

    for d in range(p.days - 20, -1, -90):
        drawn = p.at(d, 8 * 3600 + 900)
        for i, (loinc, name, unit, mean, spread, low, high) in enumerate(PANEL):
            value = round(max(0.1, float(rng.normal(mean, spread))), 2 if mean < 10 else 0)
            record("LabResult", f"r4-{d}-{i}", LAB, drawn + 30 * 3600,
                   _observation(f"r4-{d}-{i}", loinc, name, unit, value, low, high, iso(drawn), True))
        record("LabResult", f"r4-{d}-report", LAB, drawn + 30 * 3600, {
            "resourceType": "DiagnosticReport", "id": f"r4-{d}-report", "status": "final", "code": {"text": "Lipid Panel"},
            "effectiveDateTime": iso(drawn), "result": [{"reference": f"Observation/r4-{d}-{i}"} for i in range(4)]})
    for d in range(max(p.days - 50, 0), -1, -365):
        drawn = p.at(d, 10 * 3600)
        mmol = round(float(rng.normal(5.1, 0.3)), 1)
        record("LabResult", f"dstu2-{d}-glu", CLINIC, drawn + 2 * DAY,
               _observation(f"dstu2-{d}-glu", "2345-7", "GLUCOSE", "mmol/L", mmol, 3.9, 5.5, iso(drawn), False))
        record("Condition", f"dstu2-{d}-cond", CLINIC, drawn + 2 * DAY,
               {"resourceType": "Condition", "id": f"dstu2-{d}-cond", "code": {"text": "Seasonal allergic rhinitis"}})
        record("Medication", f"dstu2-{d}-med", CLINIC, drawn + 2 * DAY,
               {"resourceType": "MedicationOrder", "id": f"dstu2-{d}-med", "medicationCodeableConcept": {"text": "Cetirizine 10 mg"}})


def _ecgs(w: _Writer, rng: np.random.Generator, files: dict[str, str]) -> None:
    """Every few weeks a 30-second ECG from the Watch, as the export writes it: its header block, then microvolts."""
    p = w.p
    n = ECG_RATE * ECG_SECONDS
    for d in range(p.days - 5, -1, -20):
        if not p.worn[d]:
            continue
        a = p.at(d, int(p.wake[d]) + 2 * 3600)
        beat = 60 / max(45.0, float(p.rhr[d]) + 8)
        t = np.arange(n) / ECG_RATE
        wave = 900 * np.exp(-(((t % beat) - 0.2) / 0.012) ** 2) - 120 * np.exp(-(((t % beat) - 0.45) / 0.05) ** 2)
        wave += rng.normal(0, 12, n)
        label = "Sinus Rhythm" if rng.random() < 0.85 else "Inconclusive"
        symptoms = "Skipped heartbeat" if rng.random() < 0.2 else ""
        head = ["Name,Avery Example", 'Date of Birth,"Apr 12, 1991"', f"Recorded Date,{w.ts(a)}", f"Classification,{label}",
                f"Symptoms,{symptoms}", "Software Version,1.90", f'Device,"{"Watch7,1" if d >= w.upgrade else "Watch6,2"}"',
                f"Sample Rate,{ECG_RATE} hertz", "", "", "Lead,Lead I", "Unit,µV", ""]
        stamp = w.ts(a)[:10]
        name = f"electrocardiograms/ecg_{stamp}.csv"
        files[name] = "\n".join(head) + "\n" + "\n".join(f"{v:.3f}" for v in wave) + "\n"


def _correlations_and_workouts(w: _Writer, rng: np.random.Generator, routes: list[str]) -> None:
    p = w.p
    for d in range(p.days):
        if d % 23 == 4:
            t = w.ts(p.at(d, p.wake[d] + 900))
            w.out.write(f' <Correlation type="HKCorrelationTypeIdentifierBloodPressure" {SCALE} creationDate="{t}" '
                        f'startDate="{t}" endDate="{t}">\n')
            for kind, v in (("Systolic", 118), ("Diastolic", 76)):
                w.out.write(f'  <Record type="{HK}BloodPressure{kind}" {SCALE} unit="mmHg" creationDate="{t}" '
                            f'startDate="{t}" endDate="{t}" value="{v}"/>\n')
            w.out.write(" </Correlation>\n")
    for d in range(p.days):
        src = w.watch(d)
        for start, minutes, sport in p.workouts[d]:
            a = p.at(d, start)
            b = a + minutes * 60
            ta, tb = w.ts(a), w.ts(b)
            km = minutes / 5.6 if sport == "run" else minutes / 2.4 if sport == "cycle" else minutes / 14 if sport == "hike" else 0
            outdoor = sport != "strength"
            body = [f'  <MetadataEntry key="HKIndoorWorkout" value="{0 if outdoor else 1}"/>\n',
                    '  <MetadataEntry key="HKTimeZone" value="America/New_York"/>\n',
                    f'  <MetadataEntry key="HKAverageMETs" value="{rng.normal(8, 1.5):.4f} kcal/hr·kg"/>\n']
            if outdoor:
                body += [f'  <MetadataEntry key="HKWeatherTemperature" value="{rng.normal(60, 15):.0f} degF"/>\n',
                         f'  <MetadataEntry key="HKElevationAscended" value="{int(rng.integers(500, 9000))} cm"/>\n']
            for k in range(int(km)):
                body.append(f'  <WorkoutEvent type="HKWorkoutEventTypeSegment" date="{w.ts(a + int(k * 330))}" '
                            f'duration="{rng.normal(5.5, 0.3):.4f}" durationUnit="min"/>\n')
            kcal = minutes * rng.normal(9.5, 1)
            stats = [("ActiveEnergyBurned", f'sum="{kcal:.2f}" unit="Cal"'),
                     ("BasalEnergyBurned", f'sum="{minutes * 1.15:.2f}" unit="Cal"'),
                     ("HeartRate", f'average="{rng.normal(148, 6):.0f}" minimum="96" maximum="{rng.normal(171, 4):.0f}" '
                                   'unit="count/min"')]
            if km:
                stats.append(("DistanceWalkingRunning" if sport != "cycle" else "DistanceCycling",
                              f'sum="{km:.3f}" unit="km"'))
            body += [f'  <WorkoutStatistics type="{HK}{k}" startDate="{ta}" endDate="{tb}" {v}/>\n' for k, v in stats]
            if outdoor:
                name = f"route_{p.start + timedelta(days=d):%Y-%m-%d}_{start // 3600 % 12 or 12}.{start // 60 % 60:02d}{'am' if start < 43200 else 'pm'}.gpx"
                routes.append(name)
                body.append(f'  <WorkoutRoute {src} creationDate="{tb}" startDate="{ta}" endDate="{tb}">\n'
                            '   <MetadataEntry key="HKMetadataKeySyncVersion" value="2"/>\n'
                            f'   <FileReference path="/workout-routes/{name}"/>\n  </WorkoutRoute>\n')
            w.out.write(f' <Workout workoutActivityType="HKWorkoutActivityType{SPORTS[sport]}" duration="{minutes:.4f}" '
                        f'durationUnit="min" {src} creationDate="{tb}" startDate="{ta}" endDate="{tb}">\n'
                        + "".join(body) + " </Workout>\n")
            w.records += 1


def _write(out: IO[str], p: Plan, seed: int, routes: list[str], files: dict[str, str]) -> int:
    rng = np.random.default_rng(seed + 1)
    w = _Writer(out, p)
    out.write(HEADER.replace("{exported}", w.ts(p.at(p.days - 1, 20 * 3600))))
    _quantities(w, rng)
    _food(w, np.random.default_rng(seed + 2))
    _categories(w, rng)
    _correlations_and_workouts(w, rng, routes)
    _ecgs(w, np.random.default_rng(seed + 3), files)
    for d in range(p.days):
        out.write(f' <ActivitySummary dateComponents="{w.prefix[d + 1].strip()}" activeEnergyBurned="{rng.normal(520, 120):.3f}" '
                  'activeEnergyBurnedGoal="600" activeEnergyBurnedUnit="Cal" appleMoveTime="0" appleMoveTimeGoal="0" '
                  f'appleExerciseTime="{sum(m for _, m, _ in p.workouts[d])}" appleExerciseTimeGoal="30" '
                  f'appleStandHours="{int(rng.integers(6, 14))}" appleStandHoursGoal="12"/>\n')
    _clinical(w, np.random.default_rng(seed + 4), files)
    out.write("</HealthData>\n")
    return w.records


def _gpx(name: str) -> str:
    points = "".join(f'<trkpt lon="-73.96{i:02d}" lat="40.78{i:02d}"><ele>12.0</ele></trkpt>' for i in range(20))
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1"><trk><name>{name}</name><trkseg>{points}</trkseg></trk></gpx>\n'


def generate(path: Path | str, days: int = 1800, end: date = date(2026, 11, 14), seed: int = 7) -> dict:
    """Write export.zip laid out like the iPhone's (`apple_health_export/...`) if the path ends .zip, else export.xml
    with its clinical-records/ and electrocardiograms/ folders beside it, as the unzipped export has them."""
    path = Path(path)
    p = plan(days, end, seed)
    routes: list[str] = []
    files: dict[str, str] = {}
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            with z.open("apple_health_export/export.xml", "w", force_zip64=True) as raw:
                with _text(raw) as out:
                    records = _write(out, p, seed, routes, files)
            z.writestr("apple_health_export/export_cda.xml",
                       '<?xml version="1.0" encoding="UTF-8"?>\n<ClinicalDocument xmlns="urn:hl7-org:v3"/>\n')
            for name in routes[-12:]:
                z.writestr(f"apple_health_export/workout-routes/{name}", _gpx(name))
            for name, body in files.items():
                z.writestr(f"apple_health_export/{name}", body)
            size = z.getinfo("apple_health_export/export.xml").file_size
    else:
        with path.open("w", encoding="utf-8", buffering=1 << 20, newline="\n") as out:
            records = _write(out, p, seed, routes, files)
        for name, body in files.items():
            (path.parent / name).parent.mkdir(parents=True, exist_ok=True)
            (path.parent / name).write_text(body, encoding="utf-8")
        size = path.stat().st_size
    kinds = lambda folder: sum(n.startswith(folder) for n in files)  # noqa: E731
    return {"days": days, "records": records, "bytes": size, "start": p.start.isoformat(), "end": end.isoformat(),
            "clinical_records": kinds("clinical-records/"), "ecgs": kinds("electrocardiograms/")}


def _text(raw: IO[bytes]) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BufferedWriter(raw, 1 << 20), encoding="utf-8", newline="\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, type=Path, help="export.xml, or export.zip to zip it like the iPhone does")
    ap.add_argument("--days", type=int, default=1800, help="days of history; 1800 is about 2 GB of XML")
    ap.add_argument("--end", type=date.fromisoformat, default=date(2026, 11, 14))
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    began = time.perf_counter()
    stats = generate(args.out, args.days, args.end, args.seed)
    print(f"{stats['records']:,} records, {stats['bytes'] / 1e9:.2f} GB of XML, {stats['start']}..{stats['end']}, "
          f"{time.perf_counter() - began:.0f}s -> {args.out}")


if __name__ == "__main__":
    main()
