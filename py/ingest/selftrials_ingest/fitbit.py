"""Fitbit's own export files, one a month (`Physical Activity/steps-2019-11-01.json`) or one a kind (`p01/fitbit/steps.json`,
as PMData keeps them), read into one person's days of what is the same thing as a selftrials type: each day's steps,
resting heart rate, and the main night's sleep with its stages. A file of any other kind is never opened."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

# What is kept, in the order a study's page lists it; every one is a day's value in its type's own unit.
TYPES = ("steps.total", "hr.resting", "sleep.duration", "sleep.efficiency", "sleep.stage.deep.duration", "sleep.stage.light.duration",
         "sleep.stage.rem.duration")
# Each stage's minutes, from a night Fitbit scored in stages; a "classic" night names only asleep, restless and awake.
STAGES = {"deep": "sleep.stage.deep.duration", "light": "sleep.stage.light.duration", "rem": "sleep.stage.rem.duration"}

_KIND = re.compile(r"(steps|resting_heart_rate|sleep)(?:-\d{4}-\d{2}-\d{2})?\.json")
_MOMENT = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?|(\d{2})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2})")

Days = dict[date, dict[str, float]]


def kind_of(name: str) -> str | None:
    """Which kind of reading a file holds, by its own name in either layout; None for every kind this never reads."""
    m = _KIND.fullmatch(name.split("/")[-1])
    return m.group(1) if m else None


def moment(raw: str) -> datetime:
    """A time as the export writes it, on the person's own clock: `2019-11-01 08:01:00`, with a `T` and fraction, or
    month first with a two-digit year (`11/01/19 08:01:00`). Raises ValueError."""
    m = _MOMENT.fullmatch((raw or "").strip())
    if not m:
        raise ValueError(f"not a Fitbit time: {raw!r}")
    if m.group(1):
        y, mo, d, h, mi, s = (int(g) for g in m.groups()[:6])
    else:
        mo, d, y, h, mi, s = (int(g) for g in m.groups()[6:])
        y += 2000
    return datetime(y, mo, d, h, mi, s)


def _number(raw: Any) -> float:
    """A finite number: a word, `NaN`, `Infinity`, `1e400` or a whole number too large for a float raises ValueError."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"not a number: {raw!r}")
    try:
        value = float(raw)
    except OverflowError as e:
        raise ValueError("a number too large to read") from e
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {raw!r}")
    return value


def _asleep(log: dict) -> float:
    try:
        return _number(log.get("minutesAsleep"))
    except ValueError:
        return -1.0


def _main_nights(logs: list[dict], counts: Counter[str]) -> dict[date, dict]:
    """Each night's main sleep by the day it ends: the longest log Fitbit marked main, or with no mark, the longest."""
    marked = any("mainSleep" in log for log in logs)
    out: dict[date, dict] = {}
    for log in logs:
        if marked and not log.get("mainSleep"):
            continue
        try:
            day = date.fromisoformat(str(log["dateOfSleep"]))
        except ValueError:
            counts["bad_dates"] += 1
            continue
        if day not in out or _asleep(log) > _asleep(out[day]):
            out[day] = log
    return out


def days_of(files: Iterable[tuple[str, bytes]], counts: Counter[str]) -> Days:
    """One person's days from their export's files, given as (name, bytes). A day with no steps is a day the tracker
    wasn't worn, and a resting heart rate of zero is one Fitbit couldn't work out, so neither is kept; nothing below zero is."""
    steps: Counter[date] = Counter()
    days: Days = {}

    def keep(day: date, kind: str, raw: Any, floor: float | None = 0) -> None:
        try:
            value = _number(raw)
        except ValueError:
            counts["bad_values"] += 1
            return
        if value < 0 or (floor is not None and value <= floor):
            counts["below_floor"] += 1
            return
        days.setdefault(day, {})[kind] = value

    sleep: list[dict] = []
    for name, data in sorted(files, key=lambda f: f[0]):
        kind = kind_of(name)
        if kind is None:
            continue
        rows = json.loads(data.decode("utf-8-sig", errors="replace"))
        if not isinstance(rows, list):
            raise ValueError(f"{name.split('/')[-1]} isn't a list of readings")
        if kind == "sleep":
            sleep += [r for r in rows if isinstance(r, dict) and r.get("dateOfSleep")]
            continue
        for row in rows:
            try:
                day = moment(row["dateTime"]).date()
                value = _number(row["value"]["value"] if kind == "resting_heart_rate" else row["value"])
            except (KeyError, TypeError, ValueError):
                counts["bad_values"] += 1
                continue
            if value < 0:
                counts["below_floor"] += 1
                continue
            if kind == "steps":
                steps[day] += value
            else:
                keep(day, "hr.resting", value, floor=20)
    for day, total in sorted(steps.items()):
        keep(day, "steps.total", total)
    for day, log in sorted(_main_nights(sleep, counts).items()):
        keep(day, "sleep.duration", log.get("minutesAsleep"))
        keep(day, "sleep.efficiency", log.get("efficiency"))
        summary = (log.get("levels") or {}).get("summary") or {}
        if log.get("type") == "stages":
            for stage, kind in STAGES.items():
                keep(day, kind, (summary.get(stage) or {}).get("minutes"), floor=None)
    return {day: days[day] for day in sorted(days)}
