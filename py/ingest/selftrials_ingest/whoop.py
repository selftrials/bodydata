"""Whoop app export: physiological_cycles.csv, sleeps.csv, workouts.csv and journal_entries.csv.

Times in the export are local wall-clock times with the offset in "Cycle timezone" (e.g. "UTC-05:00").
"""

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from selftrials_core import reproductive as repro
from selftrials_core import schema

from .common import US, Collector, ImportResult, ParquetSink, members, num, offset_min, slug, text, to_us

FILES = ("physiological_cycles", "sleeps", "workouts", "journal_entries")
CYCLE_METRICS = {
    "Recovery score %": "recovery.whoop",
    "Resting heart rate (bpm)": "hr.resting",
    "Heart rate variability (ms)": "hrv.rmssd.nightly",
    "Skin temp (celsius)": "skin_temp.nightly",
    "Blood oxygen %": "spo2.nightly",
    "Day Strain": "strain.whoop",
}
SLEEP_METRICS = {
    "Sleep performance %": "sleep_performance.whoop",
    "Respiratory rate (rpm)": "resp_rate.nightly",
    "Asleep duration (min)": "sleep.duration",
    "Light sleep duration (min)": "sleep.stage.light.duration",
    "Deep (SWS) duration (min)": "sleep.stage.deep.duration",
    "REM duration (min)": "sleep.stage.rem.duration",
    "Sleep efficiency %": "sleep.efficiency",
}
HALF_DAY = timedelta(hours=12)


def import_whoop(path: Path | str, *, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                 reproductive: bool = False) -> ImportResult:
    out = Collector(sink, batch_rows, reproductive)
    found, skipped_files = {}, []
    for name, opener in members(Path(path)):
        stem = Path(name).stem
        if name.lower().endswith(".csv") and stem in FILES:
            found[stem] = opener
        elif not reproductive and repro.is_text(stem):
            out.withhold(files=1)
        else:
            skipped_files.append(name)
    units = {t.name: t.unit for t in schema.registry().types.values()}
    dailies: dict[tuple[str, date], float] = {}
    counts = {}
    for stem in FILES:
        if stem not in found:
            continue
        with text(found[stem]) as f:
            rows = list(csv.DictReader(f))
        counts[stem] = len(rows)
        for row in rows:
            tz = row["Cycle timezone"]
            if stem == "physiological_cycles":
                day = _cycle_day(row)
                _metrics(dailies, row, day, CYCLE_METRICS)
                if row.get("Wake onset"):
                    _metrics(dailies, row, day, SLEEP_METRICS)
            elif stem == "sleeps":
                _sleep(out, dailies, row, tz)
            elif stem == "workouts":
                _workout(out, row, tz)
            else:
                _journal(out, row, tz)
    for (kind, day), value in sorted(dailies.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        out.daily(day, kind, value, units[kind], "whoop")
    warnings = [f"skipped files not in a Whoop export: {', '.join(skipped_files)}"] if skipped_files else []
    return out.result("whoop", warnings, csv_rows=counts, skipped_files=skipped_files)


def _metrics(dailies, row, day, columns) -> None:
    for column, kind in columns.items():
        value = num(row.get(column))
        if value is not None:
            dailies.setdefault((kind, day), value)


def _sleep(out: Collector, dailies, row, tz) -> None:
    start, _ = _local(row["Sleep onset"], tz)
    end, off = _local(row["Wake onset"], tz)
    nap = row.get("Nap", "").strip().lower() == "true"
    minutes = lambda col: None if num(row.get(col)) is None else num(row.get(col)) * 60
    attrs = {"asleep_s": minutes("Asleep duration (min)"), "awake_s": minutes("Awake duration (min)"),
             "in_bed_s": minutes("In bed duration (min)"), "nap": nap}
    out.interval(start, end, off, "sleep.session", None, "s", "whoop", None, attrs)
    if not nap:
        _metrics(dailies, row, _wall(row["Wake onset"]).date(), SLEEP_METRICS)


def _workout(out: Collector, row, tz) -> None:
    start, off = _local(row["Workout start time"], tz)
    end, _ = _local(row["Workout end time"], tz)
    minutes = num(row.get("Duration (min)"))
    attrs = {
        "sport": slug(row.get("Activity name") or "") or "unknown",
        "strain_whoop": num(row.get("Activity Strain")),
        "kcal": num(row.get("Energy burned (cal)")),
        "hr_avg": num(row.get("Average HR (bpm)")),
        "hr_max": num(row.get("Max HR (bpm)")),
        "distance_m": num(row.get("Distance (meters)")),
        "ascent_m": num(row.get("Altitude gain (meters)")),
    }
    value = minutes * 60 if minutes is not None else (end - start) / US
    out.interval(start, end, off, "workout", value, "s", "whoop", None, attrs)


def _journal(out: Collector, row, tz) -> None:
    """Answers sit on the cycle whose recovery they affect, so they describe the day before its sleep."""
    answer = (row.get("Answered yes") or row.get("Answered yes/no") or "").strip().lower()
    value = {"true": "yes", "yes": "yes", "false": "no", "no": "no"}.get(answer)
    day = (_wall(row["Cycle start time"]) - HALF_DAY).date()
    note = (row.get("Notes") or "").strip() or None
    off = _local(row["Cycle start time"], tz)[1]
    out.annotation(day, None, off, slug(row["Question text"]), value, note, "whoop", said=row["Question text"])


def _cycle_day(row) -> date:
    """The wake day; a cycle with no recorded sleep counts from noon after it started."""
    if row.get("Wake onset"):
        return _wall(row["Wake onset"]).date()
    return (_wall(row["Cycle start time"]) + HALF_DAY).date()


def _wall(value: str) -> datetime:
    return datetime.fromisoformat(value.strip())


def _local(value: str, tz: str) -> tuple[int, int]:
    """A wall-clock time plus "UTC-05:00" (or an IANA zone) as (UTC microseconds, offset minutes)."""
    wall = _wall(value)
    m = re.fullmatch(r"UTC(?:([+-])(\d{1,2}):?(\d{2}))?", tz.strip())
    if m is None:
        off = offset_min(wall.replace(tzinfo=ZoneInfo(tz.strip())))
    else:
        off = 0 if m.group(1) is None else (int(m.group(2)) * 60 + int(m.group(3))) * (-1 if m.group(1) == "-" else 1)
    return to_us(wall.replace(tzinfo=timezone.utc)) - off * 60 * US, off
