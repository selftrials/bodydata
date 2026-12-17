"""Files an app writes, each read with no column choices: glucose sensors, a blood pressure cuff, a scale, food and
training logs. Each importer names the columns it reads; web/lib/import-sources.ts recognises a CSV by the same names,
and web/test/import-sources.test.ts holds that to this folder's fixtures."""

from __future__ import annotations

import csv
import itertools
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import NamedTuple

from selftrials_core import schema

from .common import Collector, ImportResult, converter, local_day, offset_min, slug, text, to_us
from .generic_csv import CsvMapping, _number, _zone, import_csv
from .xlsx import sheet_rows


class WrongFileError(ValueError):
    """The file isn't the one its source writes. The message is shown to the member as it is."""


class NeedsZoneError(ValueError):
    """The file's times carry no UTC offset and no member zone was given."""


class _Csv(NamedTuple):
    layout: int
    header: list[str]
    rows: list[dict[str, str]]
    skip: int
    delimiter: str


def _has(cells: list[str], column: str) -> str | None:
    """The header's name for `column`; one ending in * is a prefix ("Historic Glucose*" finds "Historic Glucose mg/dL")."""
    if column.endswith("*"):
        return next((c for c in cells if c.startswith(column[:-1])), None)
    return column if column in cells else None


def _read(path: Path | str, name: str, layouts: list[tuple[str, ...]], limit: int | None = None) -> _Csv:
    """The first layout whose columns all appear on one of the file's first lines, and the rows below that line."""
    wrong = WrongFileError(f"This file isn’t an export from {name}: its columns aren’t the ones {name} writes.")
    try:
        with text(lambda: Path(path).open("rb")) as f:
            head = list(itertools.islice(f, 12))
    except UnicodeDecodeError:
        raise wrong from None
    for skip, line in enumerate(head):
        for delimiter in ",;\t":
            cells = [c.strip() for c in next(csv.reader([line], delimiter=delimiter), [])]
            layout = next((k for k, cols in enumerate(layouts) if all(_has(cells, c) for c in cols)), None)
            if layout is None:
                continue
            rows = []
            with text(lambda: Path(path).open("rb")) as f:
                for raw in itertools.islice(csv.reader(itertools.islice(f, skip + 1, None), delimiter=delimiter), limit):
                    if any(c.strip() for c in raw):
                        rows.append({h: (raw[i].strip() if i < len(raw) else "") for i, h in enumerate(cells)})
            return _Csv(layout, cells, rows, skip, delimiter)
    raise wrong


def _parse(raw: str, fmt: str) -> datetime:
    return datetime.fromisoformat(raw) if fmt == "iso" else datetime.strptime(raw, fmt)


def _reads(fmt: str, s: str) -> bool:
    try:
        _parse(s, fmt)
        return True
    except ValueError:
        return False


def _month_first(fmt: str) -> bool:
    return "%m" in fmt and "%d" in fmt and fmt.index("%m") < fmt.index("%d")


def _clock(samples: list[str], formats: tuple[str, ...], name: str, tz: str | None = None) -> str:
    """The format (or "iso") that reads the most of the file's times, at least 95% of them. When day-first and month-first
    both read every one, the member's zone decides: month first in the Americas, day first elsewhere."""
    xs = [s for s in samples if s]
    if not xs:
        raise WrongFileError(f"This {name} file has no readings in it.")
    read = {fmt: sum(_reads(fmt, s) for s in xs) for fmt in formats}
    best = max(read.values())
    if best < 0.95 * len(xs):
        raise WrongFileError(f"The times in this {name} file are written in a way selftrials can’t read yet, such as “{xs[0]}”.")
    fits = [f for f in formats if read[f] == best]
    american = bool(tz) and tz.startswith(("America/", "US/", "Canada/"))
    return next((f for f in fits if _month_first(f) == american), fits[0])


def _at(dt: datetime, zone: tzinfo | None) -> tuple[int, int]:
    if dt.tzinfo is None:
        if zone is None:
            raise NeedsZoneError("this file's times have no UTC offset; give the member's time zone (--tz)")
        dt = dt.replace(tzinfo=zone)
    return to_us(dt), offset_min(dt)


def _num(cell: str | None) -> float | None:
    """A cell's number; a dash, "Out of range" or a blank is None. A decimal comma is read as a point."""
    raw = (cell or "").strip()
    if re.fullmatch(r"[+-]?\d+,\d+", raw):
        raw = raw.replace(",", ".")
    try:
        return _number(raw)
    except ValueError:
        return None


def _skipped(bad: int) -> list[str]:
    return [f"skipped {bad} row{'' if bad == 1 else 's'} with an unreadable time"] if bad else []


def _quiet(result: ImportResult) -> ImportResult:
    """A known file leaves cells empty by its own layout, so its blank cells are not worth a note."""
    result.warnings = [w for w in result.warnings if not w.endswith("with an empty value cell")]
    return result



# --- glucose -------------------------------------------------------------------------------------------------------

LINGO_TIME = "Time of Glucose Reading [T=(local time) +/- (time zone offset)]"
LINGO_VALUE = "Measurement(mg/dL)"


def import_lingo(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """Lingo's CSV: one reading every five minutes, stamped with its own UTC offset, "Out of range" past 55 to 200."""
    _read(path, "Lingo", [(LINGO_TIME, LINGO_VALUE)], limit=1)
    mapping = CsvMapping(timestamp=LINGO_TIME, value=LINGO_VALUE, type="glucose", unit="mg/dL", tz=tz, source="lingo")
    return _quiet(import_csv(path, mapping, **kw))


LIBRE_TIMES = ("%m-%d-%Y %I:%M %p", "%d-%m-%Y %H:%M", "%m-%d-%Y %H:%M", "%Y-%m-%d %H:%M", "%m/%d/%Y %I:%M %p",
               "%d/%m/%Y %H:%M", "%m/%d/%Y %H:%M", "%d.%m.%Y %H:%M")


def import_libre(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """LibreView's CSV: title lines, then sensor (historic), scanned and test-strip glucose in the unit the header names.
    US files write times like 11-01-2026 11:40 PM, most others day first on a 24-hour clock."""
    found = _read(path, "FreeStyle Libre", [("Device Timestamp", "Record Type", "Historic Glucose*")])
    columns = [c for c in (_has(found.header, p) for p in ("Historic Glucose*", "Scan Glucose*", "Strip Glucose*")) if c]
    unit = "mmol/L" if "mmol" in columns[0] else "mg/dL"
    mapping = CsvMapping(
        timestamp="Device Timestamp", tz=tz, skip_rows=found.skip, delimiter=found.delimiter, source="libre",
        format=_clock([r["Device Timestamp"] for r in found.rows], LIBRE_TIMES, "FreeStyle Libre", tz), device_column="Device",
        measures=[{"value": c, "type": "glucose", "unit": unit} for c in columns],
    )
    return _quiet(import_csv(path, mapping, **kw))


# --- blood pressure and scales ---------------------------------------------------------------------------------------


def body_samples(out: Collector, t: int, off: int, values: dict[str, float | None], source: str) -> None:
    """Body measures taken at one moment, each already in its type's unit; a blank or 0 is a measure not taken."""
    types = schema.registry().types
    for kind, value in values.items():
        if value:
            out.sample(t, off, kind, value, types[kind].unit, source)


OMRON = ("Date", "Time", "Systolic (mmHg)", "Diastolic (mmHg)", "Pulse (bpm)")
DAYS = ("%d %b %Y", "%b %d %Y", "%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d")
CLOCKS = ("%H:%M", "%I:%M %p", "%H:%M:%S")


def import_omron(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """Omron Connect's CSV: a reading per row, its date and local time in two columns."""
    found = _read(path, "Omron", [OMRON])
    zone = _zone(tz) if tz else None
    stamps = [f"{r['Date']} {r['Time']}" for r in found.rows]
    fmt = _clock(stamps, tuple(f"{d} {c}" for d in DAYS for c in CLOCKS), "Omron", tz)
    out = Collector(**kw)
    bad = 0
    for row, stamp in zip(found.rows, stamps):
        try:
            t, off = _at(_parse(stamp, fmt), zone)
        except NeedsZoneError:
            raise
        except ValueError:
            bad += 1
            continue
        device = row.get("Device") or None
        for column, kind, unit in (("Systolic (mmHg)", "bp.systolic", "mmHg"), ("Diastolic (mmHg)", "bp.diastolic", "mmHg"),
                                   ("Pulse (bpm)", "hr", "bpm")):
            value = _num(row[column])
            if value:
                out.sample(t, off, kind, value, unit, "omron", device)
    return out.result("omron", _skipped(bad))


OPENSCALE = [("dateTime", "weight"), ("DATE", "TIME", "WEIGHT")]


def import_openscale(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """openScale's export. Version 2 writes kg and percent under lower-case names, and 0 for a measure not taken;
    version 3 writes each measure in the unit its owner chose without naming it, read here as openScale's defaults."""
    found = _read(path, "openScale", OPENSCALE)
    v3 = found.layout == 1
    names = dict(zip(("weight", "fat", "water", "muscle", "lbm", "bone"),
                     ("WEIGHT", "BODY_FAT", "WATER", "MUSCLE", "LBM", "BONE") if v3 else ("weight", "fat", "water", "muscle", "lbm", "bone")))
    zone = _zone(tz) if tz else None
    stamps = [f"{r['DATE']}T{r['TIME']}" if v3 else r["dateTime"] for r in found.rows]
    formats = ("iso", "%d.%m.%YT%H:%M", "%d.%m.%YT%H:%M:%S", "%m/%d/%YT%H:%M", "%d/%m/%YT%H:%M") if v3 else \
        ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "iso")
    fmt = _clock(stamps, formats, "openScale", tz)
    out = Collector(**kw)
    bad = 0
    for row, stamp in zip(found.rows, stamps):
        try:
            t, off = _at(_parse(stamp, fmt), zone)
        except NeedsZoneError:
            raise
        except ValueError:
            bad += 1
            continue
        cell = {k: _num(row.get(column)) for k, column in names.items()}
        weight = cell["weight"]
        body_samples(out, t, off, {"weight": weight, "body_fat": cell["fat"], "body_water": cell["water"], "lean_mass": cell["lbm"],
                                   "bone_mass": cell["bone"], "muscle_mass": cell["muscle"] * weight / 100 if cell["muscle"] and weight else None},
                     "openscale")
    warnings = ["openScale 3 files don’t say their units, so weights were read as kg and body fat, water and muscle as "
                "percent, openScale’s defaults"] if v3 else []
    return out.result("openscale", warnings + _skipped(bad))


# --- food ------------------------------------------------------------------------------------------------------------

# Cronometer and MacroFactor name their columns alike. Their "Water (g)" is all the water in food and drink, so it is
# left out: `nutrition.water` is water drunk, as Apple Health logs it.
FOOD = {"Energy (kcal)": "nutrition.energy", "Calories (kcal)": "nutrition.energy", "Protein (g)": "nutrition.protein",
        "Carbs (g)": "nutrition.carbs", "Fat (g)": "nutrition.fat", "Fiber (g)": "nutrition.fiber", "Sugars (g)": "nutrition.sugar",
        "Alcohol (g)": "nutrition.alcohol", "Sodium (mg)": "nutrition.sodium", "Caffeine (mg)": "nutrition.caffeine"}


def food_day(out: Collector, day: date, totals: dict[str, float], source: str) -> None:
    """A day's totals. A day with no energy logged is a day nothing was logged, never a day of eating nothing."""
    if not totals.get("nutrition.energy"):
        return
    types = schema.registry().types
    for kind, value in totals.items():
        out.daily(day, kind, value, types[kind].unit, source)


def import_cronometer(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """Cronometer's daily nutrition summary (a row per day), or its servings file (a row per food, summed per day)."""
    found = _read(path, "Cronometer", [("Date", "Energy (kcal)"), ("Day", "Food Name", "Energy (kcal)")])
    when = "Day" if found.layout else "Date"
    days: dict[date, dict[str, float]] = defaultdict(dict)
    for row in found.rows:
        try:
            day = date.fromisoformat(row[when])
        except ValueError:
            continue
        for column, kind in FOOD.items():
            value = _num(row.get(column))
            if value is not None:
                days[day][kind] = days[day].get(kind, 0.0) + value
    out = Collector(**kw)
    for day in sorted(days):
        food_day(out, day, days[day], "cronometer")
    return out.result("cronometer", [])


MACROFACTOR_SHEETS = ("Quick Export", "Calories & Macros", "Micronutrients", "Scale Weight")
EXCEL_EPOCH = date(1899, 12, 30)


def _sheet_day(cell: str) -> date | None:
    """A date cell: a spreadsheet's day number, or the text of a date."""
    try:
        return EXCEL_EPOCH + timedelta(days=int(float(cell))) if re.fullmatch(r"\d+(\.\d+)?", cell) else date.fromisoformat(cell[:10])
    except ValueError:
        return None


def import_macrofactor(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """MacroFactor's export workbook: its Quick Export sheet, or the granular export's sheets, a row per day. A weigh-in
    has a day and no time, so it is placed at noon on that day."""
    days: dict[date, dict[str, float]] = defaultdict(dict)
    weights: dict[date, float] = {}
    read = 0
    for sheet in MACROFACTOR_SHEETS:
        try:
            rows = iter(sheet_rows(path, sheet))
            header = [c.strip() for c in next(rows, [])]
        except ValueError as e:
            if "has no sheet named" in str(e):
                continue
            raise WrongFileError("This file isn’t an export from MacroFactor: it isn’t a spreadsheet MacroFactor wrote.") from None
        if "Date" not in header:
            continue
        read += 1
        at = {c: i for i, c in enumerate(header)}
        weight = next((c for c in ("Weight (kg)", "Weight (lb)") if c in at), None)
        for cells in rows:
            def cell(column: str) -> str:
                return cells[at[column]] if column in at and at[column] < len(cells) else ""

            day = _sheet_day(cell("Date"))
            if day is None:
                continue
            for column, kind in FOOD.items():
                value = _num(cell(column))
                if value is not None:
                    days[day][kind] = value
            if weight and (weighed := _num(cell(weight))):
                weights[day] = weighed * converter(weight[8:-1], "kg")[0]
    if not read:
        raise WrongFileError("This file isn’t an export from MacroFactor: it has no Quick Export sheet.")
    zone = _zone(tz) if tz else timezone.utc
    out = Collector(**kw)
    for day in sorted(days):
        food_day(out, day, days[day], "macrofactor")
    for day, kg in sorted(weights.items()):
        t, off = _at(datetime.combine(day, time(12)), zone)
        out.sample(t, off, "weight", kg, "kg", "macrofactor")
    return out.result("macrofactor", [])


# --- training --------------------------------------------------------------------------------------------------------

HEVY = [("title", "start_time", "end_time", "exercise_title", "set_type", "reps", "weight_kg"),
        ("title", "start_time", "end_time", "exercise_title", "set_type", "reps", "weight_lbs")]


class Lifts:
    """One strength session's working sets: their count, reps, and volume as weight times reps."""

    def __init__(self):
        self.sets, self.reps, self.volume_kg = 0, 0, 0.0

    def add(self, reps: float | None, kg: float | None) -> None:
        self.sets += 1
        self.reps += int(reps or 0)
        self.volume_kg += (kg or 0) * (reps or 0)


def strength_sessions(out: Collector, sessions: list[tuple[int, int | None, int, Lifts]], source: str) -> None:
    """Each (start, end, offset, lifts) as a strength workout, and each local day's `strength.volume` summed over them.
    An end of None is a session whose length nobody recorded: it keeps no duration."""
    volume: dict[date, float] = defaultdict(float)
    for t0, t1, off, s in sessions:
        attrs = {"sport": "strength", "sets": s.sets, "reps": s.reps, "volume_kg": round(s.volume_kg, 1)}
        seconds = None if t1 is None else max(t1 - t0, 0) / 1e6
        out.interval(t0, t0 if t1 is None else max(t0, t1), off, "workout", seconds, "s", source, None, attrs)
        volume[local_day(t0, off)] += s.volume_kg
    for day, kg in sorted(volume.items()):
        if kg > 0:
            out.daily(day, "strength.volume", round(kg, 1), "kg", source)


def import_hevy(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """Hevy's workouts CSV: a row per set, summed into one workout per session. Warm-up sets are left out of its sets,
    reps and volume; the day's `strength.volume` is the weight times reps of every other set."""
    found = _read(path, "Hevy", HEVY)
    weight, per = ("weight_kg", 1.0) if found.layout == 0 else ("weight_lbs", converter("lb", "kg")[0])
    zone = _zone(tz) if tz else None
    fmt = _clock([r["start_time"] for r in found.rows], ("%d %b %Y, %H:%M", "iso", "%b %d, %Y %I:%M %p"), "Hevy", tz)
    sessions: dict[tuple[str, str, str], Lifts] = {}
    for row in found.rows:
        s = sessions.setdefault((row["start_time"], row["end_time"], row["title"]), Lifts())
        if row["set_type"] != "warmup":
            s.add(_num(row["reps"]), (_num(row[weight]) or 0) * per)
    out = Collector(**kw)
    timed = []
    bad = 0
    for (start, end, _title), s in sessions.items():
        try:
            t0, off = _at(_parse(start, fmt), zone)
            t1 = _at(_parse(end, fmt), zone)[0] if end else t0
        except NeedsZoneError:
            raise
        except ValueError:
            bad += 1
            continue
        timed.append((t0, t1, off, s))
    strength_sessions(out, timed, "hevy")
    return out.result("hevy", _skipped(bad))


PELOTON = ("Workout Timestamp", "Fitness Discipline", "Length (minutes)")
# Peloton's exports come from the US, Canada, the UK, Germany and Australia; CST, AST and the like are North America's.
ZONE_NAMES = {"UTC": 0, "GMT": 0, "EST": -300, "EDT": -240, "CST": -360, "CDT": -300, "MST": -420, "MDT": -360,
              "PST": -480, "PDT": -420, "AKST": -540, "AKDT": -480, "HST": -600, "AST": -240, "ADT": -180, "NST": -210,
              "NDT": -150, "BST": 60, "CET": 60, "CEST": 120, "AEST": 600, "AEDT": 660, "ACST": 570, "ACDT": 630, "AWST": 480}


def _peloton_time(raw: str, zone: tzinfo | None) -> tuple[int, int]:
    """"2026-11-01 07:36 (EST)" or "... (-05)": the zone in brackets wins, and the member's is used when it is unknown."""
    m = re.fullmatch(r"(.+?)\s*\(([^)]*)\)", raw.strip())
    stamp, label = (m.group(1), m.group(2).strip()) if m else (raw.strip(), "")
    dt = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
    offset = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})?", label)
    if offset:
        minutes = int(offset.group(2)) * 60 + int(offset.group(3) or 0)
        dt = dt.replace(tzinfo=timezone(timedelta(minutes=-minutes if offset.group(1) == "-" else minutes)))
    elif label.upper() in ZONE_NAMES:
        dt = dt.replace(tzinfo=timezone(timedelta(minutes=ZONE_NAMES[label.upper()])))
    return _at(dt, zone)


def import_peloton(path: Path | str, *, tz: str | None = None, **kw) -> ImportResult:
    """Peloton's workouts CSV: a row per class. A meditation is a mindful session, every other class a workout."""
    found = _read(path, "Peloton", [PELOTON])
    zone = _zone(tz) if tz else None
    distance = next(((c, u) for c, u in (("Distance (mi)", "mi"), ("Distance (km)", "km")) if c in found.header), None)
    out = Collector(**kw)
    bad = 0
    for row in found.rows:
        try:
            t, off = _peloton_time(row["Workout Timestamp"], zone)
        except NeedsZoneError:
            raise
        except ValueError:
            bad += 1
            continue
        minutes = _num(row["Length (minutes)"])
        end = t + int((minutes or 0) * 60 * 1e6)
        sport = slug(row["Fitness Discipline"]) or "unknown"
        if sport == "meditation":
            out.interval(t, end, off, "mindful", None, "s", "peloton")
            continue
        far = _num(row.get(distance[0])) if distance else None
        attrs = {"sport": sport, "kcal": _num(row.get("Calories Burned")), "hr_avg": _num(row.get("Avg. Heartrate")),
                 "distance_m": far * converter(distance[1], "m")[0] if far else None}
        out.interval(t, end, off, "workout", minutes * 60 if minutes else None, "s", "peloton", None, attrs)
    return out.result("peloton", _skipped(bad))


KNOWN: dict[str, Callable[..., ImportResult]] = {
    "lingo": import_lingo, "libre": import_libre, "omron": import_omron, "openscale": import_openscale,
    "cronometer": import_cronometer, "macrofactor": import_macrofactor, "hevy": import_hevy, "peloton": import_peloton,
}
