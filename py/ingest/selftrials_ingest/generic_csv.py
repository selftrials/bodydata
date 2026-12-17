"""Any CSV with an explicit column mapping: CGM exports, scale logs, hand-kept spreadsheets."""

from __future__ import annotations

import csv
import itertools
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from selftrials_core import reproductive as repro
from selftrials_core import schema

from .common import Collector, ImportResult, ParquetSink, converter, local_day, offset_min, text, to_us


@dataclass
class CsvMapping:
    """Which columns hold what. Give `value` with `type` or `type_column`, and `unit` or `unit_column` (default:
    canonical); or, for a file with one column per measure, `measures`: [{"value": column, "type": t, "unit": u}]."""

    timestamp: str
    value: str | None = None
    type: str | None = None
    type_column: str | None = None
    type_map: dict[str, str] = field(default_factory=dict)
    unit: str | None = None
    unit_column: str | None = None
    tz: str | None = None
    format: str | None = None
    end: str | None = None
    source: str = "csv"
    device: str | None = None
    device_column: str | None = None
    delimiter: str = ","
    skip_rows: int = 0
    measures: list[dict[str, str]] = field(default_factory=list)
    # The whole header the mapping was made for, so a shared copy can be matched to the next file with these columns.
    columns: list[str] | None = None

    @classmethod
    def from_json(cls, value: str) -> CsvMapping:
        """A mapping from inline JSON or a path to a JSON file."""
        raw = json.loads(value if value.lstrip().startswith("{") else Path(value).read_text())
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"unknown mapping keys: {sorted(unknown)}")
        return cls(**raw)


class _NeedsZone(ValueError):
    pass


def import_csv(path: Path | str, mapping: CsvMapping, *, sink: ParquetSink | None = None,
               batch_rows: int = 65_536, reproductive: bool = False) -> ImportResult:
    types = schema.registry().types
    zone = _zone(mapping.tz) if mapping.tz else None
    if (mapping.value is None) == (not mapping.measures):
        raise ValueError("give exactly one of value or measures")
    if mapping.measures:
        if mapping.type or mapping.type_column or mapping.type_map or mapping.unit or mapping.unit_column:
            raise ValueError("with measures, each one names its own type and unit; drop type, type_column and unit")
        for m in mapping.measures:
            if set(m) - {"value", "type", "unit"} or not m.get("value") or not m.get("type"):
                raise ValueError(f"each measure is {{value, type, unit}}: {m}")
            _known(m["type"], m.get("unit"), types)
    elif (mapping.type is None) == (mapping.type_column is None):
        raise ValueError("give exactly one of type or type_column")
    elif mapping.type is not None:
        _known(mapping.type, mapping.unit, types)
    out = Collector(sink, batch_rows, reproductive)
    counts = {"blank_values": 0, "bad_values": 0, "bad_times": 0}
    unknown_types: Counter[str] = Counter()
    bad_units: Counter[str] = Counter()
    units: dict[tuple[str, str], tuple[float, float]] = {}
    with text(lambda: Path(path).open("rb")) as f:
        rows = csv.DictReader(itertools.islice(f, mapping.skip_rows, None), delimiter=mapping.delimiter)
        # Names are read trimmed, as the import screen lists them: Lingo writes ", Measurement(mg/dL)".
        rows.fieldnames = [c.strip() for c in rows.fieldnames or []]
        wanted = [mapping.timestamp, mapping.value, mapping.type_column, mapping.unit_column, mapping.end,
                  mapping.device_column, *(m["value"] for m in mapping.measures)]
        missing = [c for c in wanted if c and c not in (rows.fieldnames or [])]
        if missing:
            # A column the member doesn't collect is never named, here or in the header listed back.
            shown = [c for c in rows.fieldnames or [] if reproductive or not repro.is_text(c)]
            name = repr(missing[0]) if reproductive or not repro.is_text(missing[0]) else "named in the mapping"
            raise ValueError(f"column {name} is not in the CSV header {shown}")
        # A row dated by a column named for the category ("period_start") says when that happened, whatever it holds.
        dated_by_it = not reproductive and any(repro.is_text(c) for c in (mapping.timestamp, mapping.end) if c)
        for row in rows:
            when: tuple[int, int, int] | tuple[()] | None = None
            for column, label, unit in _cells(row, mapping):
                raw = (row.get(column) or "").strip()
                if not raw:
                    counts["blank_values"] += 1
                    continue
                kind = mapping.type_map.get(label, label)
                # A column headed for the category holds it whatever type the mapping reads it as.
                if dated_by_it or not reproductive and (repro.is_text(column) or repro.is_text(label) or repro.is_type(kind)):
                    out.withhold(1)
                    continue
                if kind not in types or types[kind].shape in ("annotation", "result"):
                    unknown_types[label] += 1
                    continue
                canonical = types[kind].unit
                unit = unit or canonical
                try:
                    if (unit, canonical) not in units:
                        units[(unit, canonical)] = converter(unit, canonical)
                except ValueError:
                    bad_units[f"{label} in {unit}"] += 1
                    continue
                try:
                    value = _number(raw)
                except ValueError:
                    counts["bad_values"] += 1
                    continue
                if when is None:
                    try:
                        t, tz = _when(row[mapping.timestamp], mapping.format, zone)
                        end = _when(row[mapping.end], mapping.format, zone)[0] if mapping.end and row.get(mapping.end) else t
                        when = (t, tz, end)
                    except _NeedsZone:
                        raise
                    except ValueError:
                        when = ()
                        counts["bad_times"] += 1
                if not when:
                    continue
                t, tz, end = when
                scale, offset = units[(unit, canonical)]
                value = value * scale + offset
                device = mapping.device
                if mapping.device_column:
                    device = (row.get(mapping.device_column) or "").strip() or None
                shape = types[kind].shape
                if shape == "sample":
                    out.sample(t, tz, kind, value, canonical, mapping.source, device)
                elif shape == "interval":
                    out.interval(t, max(end, t), tz, kind, value, canonical, mapping.source, device)
                else:
                    out.daily(local_day(t, tz), kind, value, canonical, mapping.source)
    warnings = []
    def many(n: int, noun: str) -> str:
        return f"{n:,} {noun}{'' if n == 1 else 's'}"

    if counts["blank_values"]:
        warnings.append(f"skipped {many(counts['blank_values'], 'reading')} with an empty value cell")
    if counts["bad_values"]:
        warnings.append(f"skipped {many(counts['bad_values'], 'reading')} whose value is not a number")
    if counts["bad_times"]:
        warnings.append(f"skipped {many(counts['bad_times'], 'row')} with an unreadable timestamp")
    if unknown_types:
        warnings.append(f"skipped readings of unmapped types: {dict(unknown_types)}; add them to type_map")
    if bad_units:
        warnings.append(f"skipped readings in units with no conversion: {dict(bad_units)}")
    return out.result(mapping.source, warnings, **counts, unknown_types=dict(unknown_types), bad_units=dict(bad_units))


def _known(kind: str, unit: str | None, types) -> None:
    if kind not in types:
        raise ValueError(f"unknown type {kind!r}; see schema/types.yaml")
    if unit:
        converter(unit, types[kind].unit)


def _cells(row: dict[str, str], mapping: CsvMapping) -> list[tuple[str, str, str | None]]:
    """(value column, type label, unit) for each reading in one row: one per measure, or the single value column."""
    if mapping.measures:
        return [(m["value"], m["type"], m.get("unit")) for m in mapping.measures]
    label = mapping.type or (row.get(mapping.type_column) or "").strip()
    unit = (row.get(mapping.unit_column) or "").strip() if mapping.unit_column else mapping.unit
    return [(mapping.value, label, unit)]


_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?")


def _number(raw: str) -> float:
    """A cell read the way the import screen's preview reads it: plain decimal digits that come out finite, so no
    nan, inf or 1_000."""
    value = float(raw) if _NUMBER.fullmatch(raw) else math.nan
    if not math.isfinite(value):
        raise ValueError(f"not a number: {raw!r}")
    return value


def _zone(name: str) -> tzinfo:
    m = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", name.strip())
    if m:
        minutes = int(m.group(2)) * 60 + int(m.group(3))
        return timezone(timedelta(minutes=-minutes if m.group(1) == "-" else minutes))
    return ZoneInfo(name.strip())


def _when(raw: str, fmt: str | None, zone: tzinfo | None) -> tuple[int, int]:
    raw = raw.strip()
    if fmt in ("epoch_s", "epoch_ms"):
        dt = datetime.fromtimestamp(float(raw) / (1000 if fmt == "epoch_ms" else 1), timezone.utc)
        dt = dt.astimezone(zone) if zone else dt
    else:
        dt = datetime.strptime(raw, fmt) if fmt else datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        if zone is None:
            raise _NeedsZone(f"timestamp {raw!r} has no UTC offset; set tz in the mapping")
        dt = dt.replace(tzinfo=zone)
    return to_us(dt), offset_min(dt)
