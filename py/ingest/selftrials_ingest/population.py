"""`python -m selftrials_ingest.population <file> (--reader <id> | --reader-json <json>) --store <dir> --prefix
_outside/<key> --at <ISO time> [--numbers <json>] [--retired <json>] [--workbook-sha256 <hex>]`: a study's tables, one
record per participant under `<prefix>/<n>`. The last line on stdout is a JSON summary; warnings also go to stderr."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from selftrials_core import schema
from selftrials_core.store import Store

from . import fitbit
from .xlsx import sheet_rows
from .common import US, Collector, members, to_us
from .generic_csv import _number


@dataclass(frozen=True)
class Column:
    """One kept column: its selftrials type, the factor and offset into that type's unit, an exclusive floor and an
    inclusive ceiling in that unit (a value at or below the floor, or above the ceiling, is dropped), and an inclusive
    floor (`least`) for a column whose zero is a real value (a value below it is dropped)."""

    type: str
    scale: float = 1.0
    min: float | None = None
    offset: float = 0.0
    max: float | None = None
    least: float | None = None


DATE_FORMATS = ("iso", "mdy", "dmy")
DELIMITERS = (",", ";", "\t")
# A whole number of days counted from each person's own first day of a trial (day 1); 0 and below are days before it.
TRIAL_DAY = "trial-day"
MAX_TRIAL_DAY = 3_650
# The store keeps a trial's day d as the date d days after 1970-01-01, where the date column counts from, so the integer
# it holds is the day itself. No page, file or figure shows that date: lib/outside/serve.ts reads the day back.
TRIAL_ZERO = date(1970, 1, 1)


@dataclass(frozen=True)
class Table:
    """A wide table: one row per person and day, or with `hour` (a column naming the hour of the day on the person's own
    clock) one row per person and hour, and one column per measure. Every other column is never read. `worn` names a kept
    column whose reading shows the tracker was worn: in a row without one, a zero in another column is left out."""

    member: str
    person: str
    date: str
    columns: dict[str, Column]
    date_format: str = "iso"
    delimiter: str = ","
    arm: str | None = None
    hour: str | None = None
    worn: str | None = None
    sheet: str | None = None  # an .xlsx workbook's worksheet, read in place of a CSV and opened only by its pinned sha256
    missing: tuple[str, ...] = ()  # cell texts that mean no value
    arms: dict[str, str] | None = None  # the study's arms renamed as its paper names them
    day_add: int = 0  # added to a day of the trial so each person's first day of it is day 1


@dataclass(frozen=True)
class Reader:
    """One or more tables, merged per person and day: the same person key in two tables is one person. `fitbit` names
    the folder inside each person's own folder (`p01/fitbit/`) that holds their Fitbit export, read by fitbit.py, the
    path of the person's folder being their key."""

    source: str
    tables: tuple[Table, ...]
    fitbit: str | None = None


READERS: dict[str, Reader] = {
    # LifeSnaps (Zenodo 7229547), Fitbit Sense: every kept column is already in its type's unit. A column that only
    # resembles a measure is left out: `daily_temperature_variation` reads the wrist sensor against Fitbit's own
    # reference, not against the person's baseline as `skin_temp.deviation` means.
    "lifesnaps": Reader(source="fitbit", tables=(Table(
        member="daily_fitbit_sema_df_unprocessed.csv", person="id", date="date",
        columns={
            "resting_hr": Column("hr.resting", min=20),
            "rmssd": Column("hrv.rmssd.nightly", min=0),
            # A day with no steps is a day the tracker wasn't worn.
            "steps": Column("steps.total", min=0),
            "minutesAsleep": Column("sleep.duration", min=0),
            "sleep_efficiency": Column("sleep.efficiency", min=0),
            "full_sleep_breathing_rate": Column("resp_rate.nightly", min=0),
            "spo2": Column("spo2.nightly", min=50),
            "nightly_temperature": Column("skin_temp.nightly", min=0),
            "filteredDemographicVO2Max": Column("vo2max", min=0),
        },
    ), Table(
        # The same people hour by hour: `bpm` is the hour's average heart rate and `steps` its count. A worn hour with no
        # steps is a real zero, and an hour with neither a heart rate nor a step was almost always not worn.
        member="hourly_fitbit_sema_df_unprocessed.csv", person="id", date="date", hour="hour", worn="bpm",
        columns={"bpm": Column("hr", min=20), "steps": Column("steps", least=0)},
    ))),
    # Crowd-sourced Fitbit datasets (Zenodo 53894), the second month's archive: Fitabase's merged daily tables, whose
    # dates are written month first. A day with no steps is a day the tracker wasn't worn.
    "fitbit-mturk-daily": Reader(source="fitbit", tables=(
        Table(member="dailyActivity_merged.csv", person="Id", date="ActivityDate", date_format="mdy",
              columns={"TotalSteps": Column("steps.total", min=0)}),
        Table(member="sleepDay_merged.csv", person="Id", date="SleepDay", date_format="mdy",
              columns={"TotalMinutesAsleep": Column("sleep.duration", min=0)}),
        Table(member="weightLogInfo_merged.csv", person="Id", date="Date", date_format="mdy",
              columns={"WeightKg": Column("weight", min=20), "Fat": Column("body_fat", min=0)}),
    )),
    # 4HAIE (Zenodo 20829133), Fitbit Charge 3 and 4: steps while awake, summed per day.
    "4haie-daily": Reader(source="fitbit", tables=(Table(
        member="4HAIE_study_data.csv", person="id", date="date", columns={"steps_wake_daysum": Column("steps.total", min=0)},
    ),)),
    # PMData (datasets.simula.no/pmdata), Fitbit Versa 2: each person's own Fitbit export, and nothing else they gave.
    "pmdata": Reader(source="fitbit", tables=(), fitbit="fitbit"),
    # The WHOOP breathwork trial (Dryad 10.5061/dryad.mpg4f4r0v): one workbook, dated only by each person's day of the
    # trial, which counts their first day of practice as 0. `arms` gives the paper's names for the sheet's.
    "whoop-breathwork": Reader(source="whoop", tables=(Table(
        member="BWPilot_CombinedData_20210803_fordryad_addvars_cleaned_noround2_v3.xlsx", sheet="Sheet1",
        person="ScrSubjectID", date="Days from  Round1 Day1", date_format=TRIAL_DAY, day_add=1, arm="Round 1 Exercise", missing=(".",),
        arms={"Box Breathing": "Box breathing", "Slow Breathing": "Cyclic sighing", "Super Oxygenation": "Cyclic hyperventilation with retention",
              "Mindful Meditation": "Mindfulness meditation"},
        columns={
            "RHR": Column("hr.resting", min=20),
            "HRV": Column("hrv.rmssd.nightly", min=0),
            "Hours of Sleep": Column("sleep.duration", scale=60, min=0),
            "Sleep Efficiency": Column("sleep.efficiency", min=0, max=100),
            "Respiration Rate": Column("resp_rate.nightly", min=0),
        },
    ),)),
}

# No handle may start with `_`, so a study's records can never share a path with a member's `refs/<handle>`.
_PREFIX = re.compile(r"_outside/[a-z0-9][a-z0-9.-]*")
_NOON = time(12, 0, tzinfo=timezone.utc)

Days = dict[date, dict[str, float]]
# An hour on the person's own clock, as the table writes it: no time zone is known.
Hours = dict[datetime, dict[str, float]]


@dataclass
class Held:
    """One person's kept values: by day from daily tables and by hour from hourly ones."""

    days: Days = field(default_factory=dict)
    hours: Hours = field(default_factory=dict)

    def dates(self) -> set[date]:
        return set(self.days) | {h.date() for h in self.hours}

    def readings(self) -> Iterable[dict[str, float]]:
        return [*self.days.values(), *self.hours.values()]


def _cell(raw: str | None, missing: tuple[str, ...] = ()) -> float | None:
    """A cell's number; an empty or `nan` cell, or one of `missing`, is None, anything else that isn't a plain number
    raises ValueError."""
    raw = (raw or "").strip()
    if not raw or raw.lower() == "nan" or raw in missing:
        return None
    return _number(raw)


_ISO_DAY = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ].*)?")
_TRIAL_DAY = re.compile(r"[+-]?\d{1,5}(?:\.0+)?")
_NUMBERED_DAY = re.compile(r"(\d{1,2})([/.-])(\d{1,2})\2(\d{4})(?:[ T]+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)?")


def day_of(raw: str | None, fmt: str, add: int = 0) -> date:
    """The day a cell names, under the table's date format; any time after it is ignored. A day of a trial, moved by
    `add`, is kept at TRIAL_ZERO plus that many days. Raises ValueError."""
    raw = (raw or "").strip()
    if fmt == TRIAL_DAY:
        day = int(float(raw)) + add if _TRIAL_DAY.fullmatch(raw) else None
        if day is None or abs(day) > MAX_TRIAL_DAY:
            raise ValueError(f"not a day of the trial: {raw!r}")
        return TRIAL_ZERO + timedelta(days=day)
    if fmt == "iso":
        m = _ISO_DAY.fullmatch(raw)
        if not m:
            raise ValueError(f"not an ISO date: {raw!r}")
        return date.fromisoformat(m.group(1))
    m = _NUMBERED_DAY.fullmatch(raw)
    if not m or fmt not in ("mdy", "dmy"):
        raise ValueError(f"not a {fmt} date: {raw!r}")
    first, second, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
    month, day = (first, second) if fmt == "mdy" else (second, first)
    return date(year, month, day)


_HOUR = re.compile(r"(\d{1,2})(?:\.0+|:00(?::00)?)?")


def hour_of(raw: str | None) -> int:
    """The hour of the day a cell names, written whole (`14`, `14.0`) or as the hour's start (`14:00`). Raises ValueError."""
    m = _HOUR.fullmatch((raw or "").strip())
    if not m or int(m.group(1)) > 23:
        raise ValueError(f"not an hour of the day: {raw!r}")
    return int(m.group(1))


def _table_source(path: Path, table: Table, alone: bool) -> bytes | Path:
    """A table's bytes: the file itself when it is the reader's only table, or the member of a zip or folder named like it.
    A worksheet's table is its workbook's path, the file itself or the one in a folder named like it, read later a row
    at a time."""
    path = Path(path)
    if table.sheet is not None:
        if path.is_dir():
            if not (path / table.member).is_file():
                raise ValueError(f"{table.member} is not in {path.name}")
            return path / table.member
        if not alone:
            raise ValueError(f"{path.name} is one file, but this reader reads {table.member} and other tables: pass a folder")
        return path
    if path.is_file() and not zipfile.is_zipfile(path):
        if not alone:
            raise ValueError(f"{path.name} is one file, but this reader reads {table.member} and other tables: pass a folder or zip")
        return path.read_bytes()
    for name, opener in members(path):
        if name.split("/")[-1] == table.member:
            with opener() as f:
                return f.read()
    raise ValueError(f"{table.member} is not in {path.name}")


def _exports(path: Path, folder: str) -> dict[str, list[tuple[str, bytes]]]:
    """Each person's export files by their folder's path below the folder every person shares (`p01`, or `site/p01`),
    so an archive packed with or without a top folder keeps its keys, and two folders that share a name in different
    places are two people; read only where fitbit.py reads that kind of file."""
    found: dict[tuple[str, ...], list[tuple[str, bytes]]] = {}
    for name, opener in members(Path(path)):
        parts = name.split("/")
        if len(parts) >= 3 and parts[-2] == folder and fitbit.kind_of(name):
            with opener() as f:
                found.setdefault(tuple(parts[:-2]), []).append((name, f.read()))
    shared = min((len(p) for p in found), default=1) - 1
    while shared and len({p[:shared] for p in found}) > 1:
        shared -= 1
    return {"/".join(p[shared:]): files for p, files in found.items()}


def axis_of(reader: Reader) -> str:
    """`day` for a reader of a trial's tables dated only by day of the trial, else `date`."""
    return "day" if any(t.date_format == TRIAL_DAY for t in reader.tables) else "date"


def _check(reader: Reader) -> None:
    """Every kept type is known, is a measure its table's grain can hold (a day's value or a reading in a daily table, a
    reading or a span in an hourly one), and is kept from one column only. A reader's tables share one axis, and a table
    by day of the trial is daily."""
    types = schema.registry().types
    seen: set[str] = set()
    if len({t.date_format == TRIAL_DAY for t in reader.tables}) > 1:
        raise ValueError("this reader reads one by day of the trial and one by date: a reader's tables share one axis")
    for table in reader.tables:
        if table.date_format == TRIAL_DAY and table.hour:
            raise ValueError(f"{table.member} by day of the trial can’t be read by the hour")
        if table.day_add and table.date_format != TRIAL_DAY:
            raise ValueError(f"{table.member} moves its days, which only a table by day of the trial may")
        if table.worn is not None and table.worn not in table.columns:
            raise ValueError(f"worn names {table.worn!r}, which isn't one of {table.member}'s kept columns")
        held = ("sample", "interval") if table.hour else ("daily", "sample")
        for column in table.columns.values():
            if column.type not in types:
                raise ValueError(f"unknown type {column.type!r}; see schema/types.yaml")
            if types[column.type].shape not in held:
                raise ValueError(f"{column.type} is not a {held[0]} or {held[1]} measure")
            if column.type in seen:
                raise ValueError(f"{column.type} is kept twice")
            seen.add(column.type)


def _records(table: Table, source: bytes | Path) -> tuple[list[str], Iterable[dict[str, str]]]:
    """A table's header and its rows by column name, one at a time from a worksheet, whose first row is its header."""
    if isinstance(source, Path):
        sheet = sheet_rows(source, table.sheet)
        header = [h.strip() for h in next(sheet, [])]
        return header, (dict(zip(header, row)) for row in sheet)
    # Read as the web side reads it to map its columns: a byte that isn't UTF-8 becomes a mark, never an error.
    rows = csv.DictReader(io.StringIO(source.decode("utf-8-sig", errors="replace"), newline=""), delimiter=table.delimiter)
    rows.fieldnames = [f.strip() for f in rows.fieldnames or []]
    return list(rows.fieldnames), rows


def _read(tables: list[tuple[Table, bytes | Path]], counts: Counter[str]) -> tuple[dict[str, Held], dict[str, str | None]]:
    """Each person's kept values by day or hour across the tables, and their study arm when a table names one."""
    people: dict[str, Held] = {}
    arms: dict[str, str | None] = {}
    twice_grouped: set[str] = set()
    seen: set[tuple[int, str, date]] = set()
    for i, (table, source) in enumerate(tables):
        header, rows = _records(table, source)
        wanted = [table.person, table.date, *([table.hour] if table.hour else []), *table.columns, *([table.arm] if table.arm else [])]
        missing = [c for c in wanted if c not in header]
        if missing:
            raise ValueError(f"column {missing[0]!r} is not in {table.member}'s header")
        # The web side maps the first column of a name and this reader would take the last, so a repeat is refused.
        twice = [c for c in wanted if header.count(c) > 1]
        if twice:
            raise ValueError(f"column {twice[0]!r} is in {table.member}'s header more than once")
        for row in rows:
            key = (row.get(table.person) or "").strip()
            try:
                day = day_of(row.get(table.date), table.date_format, table.day_add)
            except ValueError:
                counts["bad_days" if table.date_format == TRIAL_DAY else "bad_dates"] += 1
                continue
            if not key:
                counts["no_person"] += 1
                continue
            when: date = day
            if table.hour:
                try:
                    when = datetime.combine(day, time(hour_of(row.get(table.hour))))
                except ValueError:
                    counts["bad_hours"] += 1
                    continue
            if (i, key, when) in seen:
                counts["repeated_hours" if table.hour else "repeated_days"] += 1
                continue
            seen.add((i, key, when))
            named = (row.get(table.arm) or "").strip() if table.arm else ""
            arm = (table.arms or {}).get(named, named) or None
            if arm and arms.get(key) and arm != arms[key] and key not in twice_grouped:
                twice_grouped.add(key)
                counts["two_groups"] += 1
            if table.arm and not arms.get(key):
                arms[key] = arm
            kept: dict[str, float] = {}
            for column, rule in table.columns.items():
                try:
                    value = _cell(row.get(column), table.missing)
                except ValueError:
                    counts["bad_values"] += 1
                    continue
                if value is None:
                    continue
                value *= rule.scale
                if rule.offset:
                    value += rule.offset
                if not math.isfinite(value):
                    counts["bad_values"] += 1
                    continue
                if (rule.min is not None and value <= rule.min) or (rule.least is not None and value < rule.least):
                    counts["below_floor"] += 1
                    continue
                if rule.max is not None and value > rule.max:
                    counts["above_ceiling"] += 1
                    continue
                kept[rule.type] = value
            if table.worn is not None and table.columns[table.worn].type not in kept and 0 in kept.values():
                kept = {t: v for t, v in kept.items() if v != 0}
                counts["unworn_hours"] += 1
            held = people.setdefault(key, Held())
            if kept:
                (held.hours if table.hour else held.days).setdefault(when, {}).update(kept)
    for key in [k for k, held in people.items() if not held.days and not held.hours]:
        del people[key]
        counts["empty_people"] += 1
    return people, {k: arms.get(k) for k in people}


def number(keys: list[str], given: dict[str, int], retired: Iterable[int] = ()) -> dict[str, int]:
    """Numbers already given stay; new people get the next free numbers in sorted key order, never one in `given` or
    `retired` (a removed person's), so a number is never reused for someone else."""
    out = {k: given[k] for k in keys if k in given}
    used = set(given.values()) | set(retired)
    n = 0
    for key in sorted(keys):
        if key in out:
            continue
        n += 1
        while n in used:
            n += 1
        out[key] = n
        used.add(n)
    return out


def _percentile(values: list[float], p: float) -> float:
    s = sorted(values)
    pos = p * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 3)


def _tables(held: Held, reader: Reader) -> dict[str, Any]:
    """A day's reading is written at noon; an hour's is written at its start and a span covers the hour, each on the
    person's own clock as if it were UTC (offset 0), since the study names no time zone."""
    types = schema.registry().types
    out = Collector()
    for day in sorted(held.days):
        for kind, value in held.days[day].items():
            unit = types[kind].unit
            if types[kind].shape == "sample":
                out.sample(to_us(datetime.combine(day, _NOON)), 0, kind, value, unit, reader.source)
            else:
                out.daily(day, kind, value, unit, reader.source)
    for hour in sorted(held.hours):
        at = to_us(hour.replace(tzinfo=timezone.utc))
        for kind, value in held.hours[hour].items():
            unit = types[kind].unit
            if types[kind].shape == "sample":
                out.sample(at, 0, kind, value, unit, reader.source)
            else:
                out.interval(at, at + 3_600 * US, 0, kind, value, unit, reader.source)
    return {shape: t for shape, t in out.result(reader.source, []).tables.items() if t.num_rows}


def import_population(path: Path | str, reader_id: str, store_root: Path | str, prefix: str, at: datetime,
                      numbers: dict[str, int] | None = None, retired: Iterable[int] = (), reader: Reader | None = None,
                      max_people: int | None = None, max_days: int | None = None, max_cells: int | None = None,
                      max_files: int | None = None, workbook_sha256: str | None = None) -> dict[str, Any]:
    """Commits each participant's kept values under `<prefix>/<n>` and returns the summary the import stores; `reader` is a
    declared one named `reader_id`, else `reader_id` names one of READERS. A table past a `max_*` cap is refused before
    anything is written, and a workbook opens only when its sha256 is `workbook_sha256`, the one its registration pins."""
    if reader is None and reader_id not in READERS:
        raise ValueError(f"unknown reader {reader_id!r}")
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(f"prefix must look like _outside/<key>, got {prefix!r}")
    reader = reader or READERS[reader_id]
    workbooks = any(t.sheet is not None for t in reader.tables)
    if workbooks and not workbook_sha256:
        raise PermissionError(f"{reader_id} reads a workbook, opened only with the sha256 its study's registration pins (--workbook-sha256)")
    if workbook_sha256 and not workbooks:
        raise PermissionError(f"{reader_id} reads no workbook, so a pinned sha256 means its registration and its reader disagree")
    _check(reader)
    by_day = axis_of(reader) == "day"
    tables = [(t, _table_source(Path(path), t, len(reader.tables) == 1)) for t in reader.tables]
    for _, source in tables:
        if isinstance(source, Path) and _fingerprint([_chunks(source)]) != workbook_sha256:
            raise PermissionError(f"{source.name} isn’t the workbook its registration pins: a new version of the study has to be read and registered again")
    exports = _exports(Path(path), reader.fitbit) if reader.fitbit else {}
    counts: Counter[str] = Counter()
    people, arms = _read(tables, counts)
    for key, files in sorted(exports.items()):
        days = fitbit.days_of(files, counts)
        if not days:
            counts["empty_people"] += 1
            continue
        held = people.setdefault(key, Held())
        arms.setdefault(key, None)
        for day, kept in days.items():
            held.days.setdefault(day, {}).update(kept)
    dates = {key: held.dates() for key, held in people.items()}
    days_held = sum(len(d) for d in dates.values())
    if max_people is not None and len(people) > max_people:
        raise ValueError(f"limit: {len(people):,} people, more than the {max_people:,} one import takes")
    if max_days is not None and days_held > max_days:
        raise ValueError(f"limit: {days_held:,} days of data, more than the {max_days:,} one import takes")
    cells = sum(len(kept) for held in people.values() for kept in held.readings())
    if max_cells is not None and cells > max_cells:
        raise ValueError(f"limit: {cells:,} readings, more than the {max_cells:,} one import takes")
    months = sum(len({day.strftime("%Y-%m") for day in d}) for d in dates.values())
    types = schema.registry().types
    shapes = len({types[c.type].shape for t in reader.tables for c in t.columns.values()} | ({"daily"} if reader.fitbit else set())) or 1
    if max_files is not None and 3 * len(people) + months * shapes > max_files:
        raise ValueError(f"limit: {len(people):,} people over {months:,} person-months, more than the {max_files:,} files one import takes")
    store = Store(store_root)
    numbered = number(list(people), numbers or {}, retired)
    order = list(dict.fromkeys([*(c.type for t in reader.tables for c in t.columns.values()), *(fitbit.TYPES if reader.fitbit else ())]))
    hourly = {c.type for t in reader.tables if t.hour for c in t.columns.values()}
    values: dict[str, list[float]] = {t: [] for t in order}
    holders: Counter[str] = Counter()
    days_of: Counter[str] = Counter()
    out_people = []
    for key in sorted(people, key=lambda k: numbered[k]):
        n = numbered[key]
        held = people[key]
        head = store.commit(f"{prefix}/{n}", _tables(held, reader), f"{reader_id}: participant {n}", at=at, allow_empty=False, replace=True)
        kinds = sorted({t for kept in held.readings() for t in kept})
        for t in kinds:
            holders[t] += 1
            days_of[t] += len({d for d, kept in held.days.items() if t in kept} | {h.date() for h, kept in held.hours.items() if t in kept})
        for kept in held.readings():
            for t, v in kept.items():
                values[t].append(v)
        out_people.append({
            "key": key, "n": n, "arm": arms[key], "head": head, "types": kinds, "days": len(dates[key]),
            **_span(min(dates[key]), max(dates[key]), by_day),
        })
    measures = [
        {"type": t, **({"every": "hour", "hours": len(values[t])} if t in hourly else {}), "people": holders[t], "days": days_of[t],
         "low": _percentile(values[t], 0.1), "mid": _percentile(values[t], 0.5), "high": _percentile(values[t], 0.9)}
        for t in order if values[t]
    ]
    every = [day for d in dates.values() for day in d]
    return {
        "people": out_people,
        "measures": measures,
        "days": sum(p["days"] for p in out_people),
        **({"axis": "day", "days_from": next({"column": t.date, "add": t.day_add} for t in reader.tables)} if by_day else {}),
        **(_span(min(every), max(every), by_day) if every else {"start": None, "end": None}),
        "fingerprint": _fingerprint([*(_chunks(source) for _, source in tables), *([data] for key in sorted(exports) for _, data in sorted(exports[key]))]),
        "warnings": _warnings(counts),
    }


def _span(first: date, last: date, by_day: bool) -> dict[str, Any]:
    """A first and last day: ISO dates, or for a trial's days, each as its day of the trial and no date at all."""
    if by_day:
        return {"start": None, "end": None, "first": (first - TRIAL_ZERO).days, "last": (last - TRIAL_ZERO).days}
    return {"start": first.isoformat(), "end": last.isoformat()}


def _chunks(source: bytes | Path) -> Iterator[bytes]:
    if isinstance(source, bytes):
        yield source
        return
    with open(source, "rb") as f:
        while block := f.read(1 << 20):
            yield block


def _fingerprint(parts: Iterable[Iterable[bytes]]) -> str:
    """sha256 over the tables' bytes in the reader's order: for one table, the file's own sha256."""
    h = hashlib.sha256()
    for part in parts:
        for chunk in part:
            h.update(chunk)
    return h.hexdigest()


def _warnings(counts: Counter[str]) -> list[str]:
    def many(n: int, noun: str, nouns: str | None = None) -> str:
        return f"{n:,} {noun if n == 1 else nouns or noun + 's'}"

    words = {
        "below_floor": lambda n: f"dropped {many(n, 'value')} at or below its column's floor",
        "above_ceiling": lambda n: f"dropped {many(n, 'value')} above its column's ceiling",
        "bad_values": lambda n: f"skipped {many(n, 'cell')} that {'is' if n == 1 else 'are'} not a number",
        "bad_dates": lambda n: f"skipped {many(n, 'row')} with an unreadable date",
        "bad_days": lambda n: f"skipped {many(n, 'row')} with an unreadable day of the trial",
        "two_groups": lambda n: f"kept the first group of {many(n, 'person', 'people')} the table lists in more than one",
        "bad_hours": lambda n: f"skipped {many(n, 'row')} with an unreadable hour",
        "no_person": lambda n: f"skipped {many(n, 'row')} with no person",
        "repeated_days": lambda n: f"skipped {many(n, 'row')} repeating a person's day",
        "repeated_hours": lambda n: f"skipped {many(n, 'row')} repeating a person's hour",
        "unworn_hours": lambda n: f"left out zeros from {many(n, 'hour')} with no sign the tracker was worn",
        "empty_people": lambda n: f"left out {many(n, 'person', 'people')} with no value kept",
    }
    return [say(counts[k]) for k, say in words.items() if counts[k]]


_KEYS = {"reader": {"source", "tables"}, "table": {"member", "person", "date", "date_format", "delimiter", "columns", "arm"},
         "column": {"type", "scale", "offset", "min", "max"}}


def parse_reader(raw: Any) -> Reader:
    """A reader declared as JSON, checked strictly: known keys only, known daily or sample types, finite numbers."""
    def obj(x: Any, kind: str) -> dict[str, Any]:
        if not isinstance(x, dict):
            raise ValueError(f"a {kind} must be a JSON object")
        extra = sorted(set(x) - _KEYS[kind])
        if extra:
            raise ValueError(f"a {kind} can't hold {extra[0]!r}")
        return x

    def name(x: Any, what: str) -> str:
        if not isinstance(x, str) or not x.strip() or len(x) > 200:
            raise ValueError(f"{what} must be a column or file name")
        return x

    def num(x: Any, what: str, default: float | None) -> float | None:
        if x is None:
            return default
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise ValueError(f"{what} must be a number")
        if not math.isfinite(x):
            raise ValueError(f"{what} must be finite")
        return float(x)

    r = obj(raw, "reader")
    source = r.get("source")
    if not isinstance(source, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,39}", source):
        raise ValueError("source must be a short lower-case name")
    if not isinstance(r.get("tables"), list) or not 1 <= len(r["tables"]) <= 10:
        raise ValueError("tables must list one to ten tables")
    tables = []
    for t in (obj(x, "table") for x in r["tables"]):
        member = name(t.get("member"), "member")
        if "/" in member or "\\" in member or member.startswith("."):
            raise ValueError("member must be a file's own name, with no folder")
        if t.get("date_format", "iso") not in DATE_FORMATS:
            raise ValueError(f"date_format must be one of {', '.join(DATE_FORMATS)}")
        if t.get("delimiter", ",") not in DELIMITERS:
            raise ValueError("delimiter must be a comma, a semicolon or a tab")
        if not isinstance(t.get("columns"), dict) or not 1 <= len(t["columns"]) <= 40:
            raise ValueError("columns must name one to forty kept columns")
        columns = {}
        for column, c in t["columns"].items():
            c = obj(c, "column")
            if not isinstance(c.get("type"), str):
                raise ValueError(f"{name(column, 'a kept column')} needs a type")
            scale = num(c.get("scale"), "scale", 1.0)
            if not scale:
                raise ValueError("scale must not be zero")
            columns[name(column, "a kept column")] = Column(
                c["type"], scale=scale, offset=num(c.get("offset"), "offset", 0.0) or 0.0, min=num(c.get("min"), "min", None), max=num(c.get("max"), "max", None))
        tables.append(Table(member=member, person=name(t.get("person"), "person"), date=name(t.get("date"), "date"), columns=columns,
                            date_format=t.get("date_format", "iso"), delimiter=t.get("delimiter", ","),
                            arm=name(t["arm"], "arm") if t.get("arm") is not None else None))
    reader = Reader(source=source, tables=tuple(tables))
    _check(reader)
    return reader


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m selftrials_ingest.population", description=__doc__.split("\n\n")[0])
    ap.add_argument("path", type=Path, help="the table: a .csv, or a zip or folder holding the reader's tables")
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--reader", choices=sorted(READERS))
    which.add_argument("--reader-json", help="a reader declared as JSON: {source, tables: [{member, person, date, columns, ...}]}")
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--prefix", required=True, help="_outside/<key>: every record is <prefix>/<n>")
    ap.add_argument("--at", required=True, type=datetime.fromisoformat, help="commit time, ISO 8601 with offset")
    ap.add_argument("--numbers", default="{}", help="JSON {source key: number} of the people already numbered")
    ap.add_argument("--retired", default="[]", help="JSON [number] of removed people's numbers, never given again")
    ap.add_argument("--max-people", type=int, help="refuse a table naming more people than this, before writing anything")
    ap.add_argument("--max-days", type=int, help="refuse a table holding more person-days than this, before writing anything")
    ap.add_argument("--max-cells", type=int, help="refuse a table holding more kept readings than this, before writing anything")
    ap.add_argument("--max-files", type=int, help="refuse a table that would write more files than this (3 a person, 1 a person-month)")
    ap.add_argument("--workbook-sha256", help="the sha256 the study's registration pins for its .xlsx workbook: the operator's import only")
    args = ap.parse_args(argv)
    given, retired = json.loads(args.numbers), json.loads(args.retired)
    if not isinstance(given, dict) or not all(isinstance(v, int) for v in given.values()):
        ap.error("--numbers must be a JSON object of whole numbers")
    if not isinstance(retired, list) or not all(isinstance(v, int) for v in retired):
        ap.error("--retired must be a JSON list of whole numbers")
    declared = None
    if args.reader_json is not None:
        try:
            declared = parse_reader(json.loads(args.reader_json))
        except ValueError as e:
            ap.error(f"--reader-json: {e}")
    summary = import_population(args.path, args.reader or "generic", args.store, args.prefix, args.at, given, retired, declared,
                                max_people=args.max_people, max_days=args.max_days, max_cells=args.max_cells, max_files=args.max_files,
                                workbook_sha256=args.workbook_sha256)
    for warning in summary["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    print(json.dumps(summary, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
