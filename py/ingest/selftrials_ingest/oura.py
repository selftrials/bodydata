"""Oura account export: the membership-hub zip ("App Data/*.csv", ';'-separated, JSON inside cells) or API v2 JSON.

Both carry Oura's API v2 data model, so one normalizer serves the file import and the live connector's payloads.
"""

from __future__ import annotations

import csv
import itertools
import json
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import IO, Any

from selftrials_core import reproductive as repro
from selftrials_core import schema

from .common import (
    US, Collector, ImportResult, OffsetTimeline, ParquetSink, members, num, parse_iso, slug, text, to_us,
)

CSV_ENDPOINTS = {
    "sleepmodel": "sleep", "dailysleep": "daily_sleep", "dailyreadiness": "daily_readiness",
    "dailyactivity": "daily_activity", "dailyspo2": "daily_spo2", "heartrate": "heartrate",
    "temperature": "temperature", "workout": "workout", "enhancedtag": "enhanced_tag", "vo2max": "vo2_max",
    "ringconfiguration": "ring_configuration",
}
STREAMED = {"heartrate", "temperature"}
PHASES = {"1": "deep", "2": "light", "3": "rem", "4": "awake"}
SLEEP_TYPES = {"long_sleep", "sleep", "late_nap"}
DAILY_SCORES = {
    "daily_readiness": {"score": "readiness.oura", "temperature_deviation": "skin_temp.deviation"},
    "daily_sleep": {"score": "sleep_score.oura"},
    "daily_activity": {"score": "activity_score.oura", "steps": "steps.total", "active_calories": "active_energy.total"},
}
MAIN_SLEEP = {
    "total_sleep_duration": ("sleep.duration", 1 / 60),
    "deep_sleep_duration": ("sleep.stage.deep.duration", 1 / 60),
    "rem_sleep_duration": ("sleep.stage.rem.duration", 1 / 60),
    "light_sleep_duration": ("sleep.stage.light.duration", 1 / 60),
    "latency": ("sleep.latency", 1 / 60),
    "efficiency": ("sleep.efficiency", 1),
    "average_hrv": ("hrv.rmssd.nightly", 1),
    "lowest_heart_rate": ("hr.resting", 1),
    "average_breath": ("resp_rate.nightly", 1),
}


def import_oura(path: Path | str, *, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                reproductive: bool = False) -> ImportResult:
    docs, streams, skipped_files = _read(Path(path))
    return _OuraExport(Collector(sink, batch_rows, reproductive), docs, streams, skipped_files).run()


def normalize_api(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """API v2 documents keyed by endpoint, as the live connector fetches them, mapped exactly like an export."""
    return _OuraExport(Collector(reproductive=reproductive), docs, {}, []).run()


def _read(path: Path) -> tuple[dict[str, list[dict]], dict[str, Callable[[], IO[bytes]]], list[str]]:
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text())
        docs = {k.lower(): (v.get("data", []) if isinstance(v, dict) else v) for k, v in raw.items()}
        return docs, {}, []
    docs, streams, skipped = {}, {}, []
    for name, opener in members(path):
        stem = Path(name).stem.lower()
        endpoint = CSV_ENDPOINTS.get(stem) if name.lower().endswith(".csv") else None
        if endpoint in STREAMED:
            streams[endpoint] = opener
        elif endpoint:
            docs[endpoint] = list(_csv_rows(opener, decode=True))
        else:
            skipped.append(stem)
    return docs, streams, sorted(skipped)


def _csv_rows(opener: Callable[[], IO[bytes]], decode: bool) -> Iterator[dict[str, Any]]:
    with text(opener) as f:
        head = f.readline()
        delimiter = ";" if head.count(";") >= head.count(",") else ","
        for row in csv.DictReader(itertools.chain([head], f), delimiter=delimiter):
            yield {k: _cell(v) for k, v in row.items()} if decode else row


def _cell(value: str | None) -> Any:
    if value is None or value == "":
        return None
    if value[0] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return {"True": True, "False": False}.get(value, value)


class _OuraExport:
    def __init__(self, out: Collector, docs, streams, skipped_files):
        cycle = [] if out.reproductive else [f for f in skipped_files if repro.is_oura_file(f)]
        out.withhold(files=len(cycle))
        self.out, self.docs, self.streams = out, docs, streams
        self.skipped_files = [f for f in skipped_files if f not in cycle]
        self.units = {t.name: t.unit for t in schema.registry().types.values()}
        self.timeline = OffsetTimeline()
        self.dailies: dict[tuple[str, date], float] = {}
        self.sleep_hr: list[tuple[int, int, float, str]] = []
        self.periods_skipped: Counter[str] = Counter()
        self.hr_sources: Counter[str] = Counter()
        rings = []
        for ring in docs.get("ring_configuration", []):
            hardware = (ring.get("hardware_type") or "").capitalize()
            rings.append((parse_iso(ring["set_up_at"])[0], f"Oura Ring {hardware}".strip()))
        rings.sort()
        self.ring_since = [r[0] for r in rings]
        self.ring_names = [r[1] for r in rings] or ["Oura Ring"]

    def run(self) -> ImportResult:
        self._learn_offsets()
        for endpoint, columns in DAILY_SCORES.items():
            for row in self.docs.get(endpoint, []):
                for column, kind in columns.items():
                    self._daily(kind, row["day"], num(row.get(column)))
        for row in self.docs.get("daily_spo2", []):
            self._daily("spo2.nightly", row["day"], num((row.get("spo2_percentage") or {}).get("average")))
        self._sleep_periods()
        self._workouts()
        self._tags()
        for row in self.docs.get("vo2_max", []):
            self._utc_sample(row["timestamp"], "vo2max", row.get("vo2_max"), "ml_kg_min")
        for row in self._rows("heartrate"):
            self.hr_sources[row.get("source") or "unknown"] += 1
            self._utc_sample(row["timestamp"], "hr", row["bpm"], "bpm")
        if not self.hr_sources["sleep"]:
            for us, tz, value, device in self.sleep_hr:
                self.out.sample(us, tz, "hr", value, "bpm", "oura", device)
        for row in self._rows("temperature"):
            self._utc_sample(row["timestamp"], "skin_temp", row["skin_temp"], "degC")
        for (kind, day), value in sorted(self.dailies.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            self.out.daily(day, kind, value, self.units[kind], "oura")
        warnings = []
        if self.skipped_files:
            warnings.append(f"skipped Oura files with no mapping yet: {', '.join(self.skipped_files)}")
        return self.out.result(
            "oura", warnings, skipped_files=self.skipped_files, sleep_periods_skipped=dict(self.periods_skipped),
            heart_rate_sources=dict(self.hr_sources),
        )

    def _learn_offsets(self) -> None:
        stamps = [(r, ("bedtime_start", "bedtime_end")) for r in self.docs.get("sleep", [])]
        stamps += [(r, ("timestamp",)) for r in self.docs.get("daily_activity", [])]
        stamps += [(r, ("start_datetime", "end_datetime")) for r in self.docs.get("workout", [])]
        stamps += [(r, ("start_time",)) for r in self.docs.get("enhanced_tag", [])]
        for row, keys in stamps:
            for key in keys:
                if row.get(key):
                    self.timeline.add(*parse_iso(row[key]))

    def _sleep_periods(self) -> None:
        main: dict[str, dict] = {}
        for row in self.docs.get("sleep", []):
            kind = row.get("type")
            if kind not in SLEEP_TYPES:
                self.periods_skipped[kind or "unknown"] += 1
                continue
            start, tz = parse_iso(row["bedtime_start"])
            end = parse_iso(row["bedtime_end"])[0]
            device = self.ring(start)
            attrs = {"oura_type": kind, "asleep_s": num(row.get("total_sleep_duration")),
                     "awake_s": num(row.get("awake_time")), "in_bed_s": num(row.get("time_in_bed"))}
            self.out.interval(start, end, tz, "sleep.session", None, "s", "oura", device, attrs)
            self._hypnogram(row, start, end, tz, device)
            for us, value in _series(row.get("hrv")):
                self.out.sample(us, tz, "hrv.rmssd", value, "ms", "oura", device)
            self.sleep_hr += [(us, tz, value, device) for us, value in _series(row.get("heart_rate"))]
            if kind == "long_sleep":
                best = main.get(row["day"])
                if best is None or _asleep(row) > _asleep(best):
                    main[row["day"]] = row
        for day, row in main.items():
            for column, (kind, scale) in MAIN_SLEEP.items():
                value = num(row.get(column))
                self._daily(kind, day, None if value is None else value * scale)

    def _hypnogram(self, row, start: int, end: int, tz: int, device: str) -> None:
        phases, step = row.get("sleep_phase_30_sec") or "", 30
        if not phases:
            phases, step = row.get("sleep_phase_5_min") or "", 300
        offset = 0
        for char, run in itertools.groupby(str(phases)):
            n = len(list(run))
            lo, hi = start + offset * step * US, min(start + (offset + n) * step * US, end)
            offset += n
            if char in PHASES and hi > lo:
                self.out.interval(lo, hi, tz, f"sleep.stage.{PHASES[char]}", None, "s", "oura", device)

    def _workouts(self) -> None:
        for row in self.docs.get("workout", []):
            start, tz = parse_iso(row["start_datetime"])
            end = parse_iso(row["end_datetime"])[0]
            attrs = {"sport": slug(row.get("activity") or "") or "unknown", "kcal": num(row.get("calories")),
                     "distance_m": num(row.get("distance")), "intensity": row.get("intensity"),
                     "label": row.get("label"), "oura_source": row.get("source")}
            self.out.interval(start, end, tz, "workout", (end - start) / US, "s", "oura", self.ring(start), attrs)

    def _tags(self) -> None:
        for row in self.docs.get("enhanced_tag", []):
            code = row.get("tag_type_code") or ""
            # The API names it custom_name; older exports custom_tag_name. Either one is the member's own words.
            name = row.get("custom_name") or row.get("custom_tag_name")
            tag = slug(name) if name else re.sub(r"^tag_(generic_|sleep_)?", "", code)
            us, tz = parse_iso(row["start_time"]) if row.get("start_time") else (None, None)
            self.out.annotation(date.fromisoformat(row["start_day"]), us, tz, tag, "yes", row.get("comment"), "oura", said=name or code)

    def _rows(self, endpoint: str) -> Iterable[dict]:
        if endpoint in self.streams:
            return _csv_rows(self.streams[endpoint], decode=False)
        return self.docs.get(endpoint, [])

    def _utc_sample(self, stamp: str, kind: str, value: Any, unit: str) -> None:
        if value in (None, ""):
            return
        dt = datetime.fromisoformat(stamp)
        us = to_us(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
        self.out.sample(us, self.timeline.at(us), kind, float(value), unit, "oura", self.ring(us))

    def _daily(self, kind: str, day: str, value: float | None) -> None:
        if value is not None:
            self.dailies[(kind, date.fromisoformat(day))] = value

    def ring(self, us: int) -> str:
        return self.ring_names[max(bisect_right(self.ring_since, us) - 1, 0)]


def _asleep(row: dict) -> float:
    return num(row.get("total_sleep_duration")) or 0


def _series(sample: dict | None) -> Iterator[tuple[int, float]]:
    """Oura's {"interval": 300.0, "items": [...], "timestamp": ...} as (UTC microseconds, value), nulls dropped."""
    if not sample or not sample.get("items"):
        return
    start = parse_iso(sample["timestamp"])[0]
    step = int(float(sample.get("interval") or 300) * US)
    for i, value in enumerate(sample["items"]):
        if value is not None:
            yield start + i * step, float(value)
