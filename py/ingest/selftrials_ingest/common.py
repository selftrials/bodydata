"""Plumbing every importer shares: row buffers flushed as validated Arrow batches, time and unit helpers."""

from __future__ import annotations

import io
import json
import re
import shutil
import tempfile
import zipfile
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

import pyarrow as pa
import pyarrow.parquet as pq

from selftrials_core import labs
from selftrials_core import reproductive as repro
from selftrials_core import schema

US = 1_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
EPOCH_ORDINAL = date(1970, 1, 1).toordinal()
# Importers write nullable Arrow fields; validate() still rejects nulls where the contract forbids them.
LOOSE = {shape: pa.schema([f.with_nullable(True) for f in s]) for shape, s in schema.SHAPES.items()}


def to_us(dt: datetime) -> int:
    return (dt - EPOCH) // timedelta(microseconds=1)


def offset_min(dt: datetime) -> int:
    return int(dt.utcoffset().total_seconds() // 60)


def parse_iso(text: str) -> tuple[int, int]:
    """An ISO 8601 timestamp with an offset ('...-05:00' or '...Z') as (UTC microseconds, offset minutes)."""
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp has no UTC offset: {text!r}")
    return to_us(dt), offset_min(dt)


def epoch_day(us: int, tz_min: int) -> int:
    return (us // US + tz_min * 60) // 86400


def local_day(us: int, tz_min: int) -> date:
    return date.fromordinal(EPOCH_ORDINAL + epoch_day(us, tz_min))


def day_from_epoch(day: int) -> date:
    return date.fromordinal(EPOCH_ORDINAL + day)


def slug(text: str) -> str:
    """'strengthTraining' -> 'strength_training', 'Have any caffeine? ' -> 'have_any_caffeine'."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text.strip())
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def num(value: Any) -> float | None:
    """A float from a CSV cell or JSON number; blanks and nulls are None."""
    if value is None or value == "":
        return None
    return float(value)


# Affine conversions into each canonical unit: canonical = raw * scale + offset (a bare number means offset 0).
_F_TO_C = (5 / 9, -32 * 5 / 9)
_UNITS: dict[str, dict[str, float | tuple[float, float]]] = {
    "bpm": {"bpm": 1, "count/min": 1, "beats/min": 1, "1/min": 1},
    "ms": {"ms": 1, "s": 1000},
    "pct": {"pct": 1, "%": 1, "fraction": 100},
    "breaths_min": {"breaths_min": 1, "count/min": 1, "breaths/min": 1, "rpm": 1, "brpm": 1},
    "degC": {"degC": 1, "°C": 1, "C": 1, "celsius": 1, "degF": _F_TO_C, "°F": _F_TO_C, "F": _F_TO_C, "fahrenheit": _F_TO_C},
    "kg": {"kg": 1, "g": 0.001, "lb": 0.45359237, "lbs": 0.45359237, "st": 6.35029318},
    "mmHg": {"mmHg": 1, "kPa": 7.50061683},
    "mg_dL": {"mg_dL": 1, "mg/dL": 1, "mmol/L": 18.0156},
    "ml_kg_min": {"ml_kg_min": 1, "mL/min·kg": 1, "mL/(kg·min)": 1, "mL/kg/min": 1, "ml/kg/min": 1},
    "s": {"s": 1, "ms": 0.001, "min": 60, "h": 3600, "hr": 3600},
    "min": {"min": 1, "s": 1 / 60, "ms": 1 / 60000, "h": 60, "hr": 60},
    "count": {"count": 1, "steps": 1},
    "kcal": {"kcal": 1, "Cal": 1, "kJ": 1 / 4.184},
    "m": {"m": 1, "cm": 0.01, "km": 1000, "mi": 1609.344, "ft": 0.3048, "yd": 0.9144},
    "score": {"score": 1},
    "level": {"level": 1},
    "g": {"g": 1, "mg": 0.001, "kg": 1000, "oz": 28.349523125, "lb": 453.59237},
    "mg": {"mg": 1, "g": 1000, "mcg": 0.001, "ug": 0.001, "µg": 0.001},
    "ml": {"ml": 1, "L": 1000, "dL": 100, "fl_oz_us": 29.5735295625, "fl_oz_imp": 28.4130625, "cup_us": 236.5882365,
           "cup_imp": 284.130625},
}
_UNITS_CI = {canon: {k.lower(): v for k, v in table.items()} for canon, table in _UNITS.items()}


def converter(raw_unit: str, canonical: str) -> tuple[float, float]:
    """(scale, offset) taking `raw_unit` values into the canonical unit; ValueError if no rule exists."""
    if raw_unit == canonical:
        return 1.0, 0.0
    rule = _UNITS.get(canonical, {}).get(raw_unit)
    if rule is None:
        rule = _UNITS_CI.get(canonical, {}).get(raw_unit.strip().lower())
    if rule is None:
        raise ValueError(f"cannot convert {raw_unit!r} to {canonical!r}")
    return rule if isinstance(rule, tuple) else (float(rule), 0.0)


class OffsetTimeline:
    """UTC offsets known at some instants; a reading stamped only in UTC borrows the latest earlier one."""

    def __init__(self):
        self._points: list[tuple[int, int]] = []
        self._keys: list[int] = []
        self._offsets: list[int] = []

    def add(self, us: int, tz_min: int) -> None:
        self._points.append((us, tz_min))
        self._keys = []

    def at(self, us: int, default: int = 0) -> int:
        if not self._points:
            return default
        if not self._keys:
            self._points.sort()
            self._keys = [p[0] for p in self._points]
            self._offsets = [p[1] for p in self._points]
        return self._offsets[max(bisect_right(self._keys, us) - 1, 0)]


@dataclass
class ImportResult:
    source: str
    tables: dict[str, pa.Table]
    stats: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        """What summary.json holds: row counts, date range and warnings up front, importer counters under stats."""
        top = ("rows", "types", "tags", "date_range", "reproductive")
        return {
            "source": self.source,
            **{k: self.stats[k] for k in top},
            # Genetic records an importer counted and dropped: never kept, only said how many.
            **({"genetic": self.stats["genetic"]} if "genetic" in self.stats else {}),
            "warnings": self.warnings,
            "stats": {k: v for k, v in self.stats.items() if k not in (*top, "genetic")},
        }


class ParquetSink:
    """Streams each shape's batches into `<out>/<shape>.parquet` so memory stays flat on huge exports."""

    def __init__(self, out_dir: Path | str):
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self._writers: dict[str, pq.ParquetWriter] = {}

    def write(self, shape: str, table: pa.Table) -> None:
        if shape not in self._writers:
            self._writers[shape] = pq.ParquetWriter(self.out / f"{shape}.parquet", LOOSE[shape], compression="zstd")
        self._writers[shape].write_table(table)

    def close(self) -> None:
        for shape in schema.SHAPES:
            if shape in self._writers:
                self._writers.pop(shape).close()
            elif not (self.out / f"{shape}.parquet").exists():
                pq.write_table(LOOSE[shape].empty_table(), self.out / f"{shape}.parquet", compression="zstd")


class Collector:
    """Column buffers per shape; every `batch_rows` rows become a validated Arrow batch for the sink or memory.
    Reproductive and sexual health rows and tags are dropped here, counted but never named, unless `reproductive`; so is
    the name of a source or device that speaks of it ('apple.flo' keeps its vendor, 'apple.app')."""

    def __init__(self, sink: ParquetSink | None = None, batch_rows: int = 65_536, reproductive: bool = False):
        self.sink = sink
        self.batch_rows = batch_rows
        self.reproductive = reproductive
        self._withheld = frozenset() if reproductive else repro.types()
        self.withheld = {"records": 0, "files": 0}
        self._buf = {s: {name: [] for name in schema.SHAPES[s].names} for s in schema.SHAPES}
        self._kept: dict[str, list[pa.Table]] = {s: [] for s in schema.SHAPES}
        self.rows: Counter[str] = Counter()
        self.types: Counter[str] = Counter()
        self.tags: Counter[str] = Counter()
        self._days: list[int] = []
        self._names: dict[str, str | None] = {}

    def _named(self, name: str | None, source: bool) -> str | None:
        if self.reproductive or name is None:
            return name
        if name not in self._names:
            self._names[name] = (repro.neutral_source(name) if source else None) if repro.is_name(name) else name
        return self._names[name]

    def withhold(self, records: int = 0, files: int = 0) -> None:
        """Counts what an importer left out for being reproductive or sexual health data before it became a row."""
        self.withheld["records"] += records
        self.withheld["files"] += files

    def sample(self, t: int, tz: int, kind: str, value: float, unit: str, source: str, device: str | None = None):
        if kind in self._withheld:
            return self.withhold(1)
        b = self._buf["sample"]
        b["t"].append(t)
        b["tz_offset_min"].append(tz)
        b["type"].append(kind)
        b["value"].append(value)
        b["unit"].append(unit)
        b["source"].append(self._named(source, True))
        b["device"].append(self._named(device, False))
        if len(b["t"]) >= self.batch_rows:
            self.flush("sample")

    def interval(self, start: int, end: int, tz: int, kind: str, value: float | None, unit: str, source: str,
                 device: str | None = None, attrs: dict | None = None):
        if kind in self._withheld:
            return self.withhold(1)
        b = self._buf["interval"]
        b["start"].append(start)
        b["end"].append(end)
        b["tz_offset_min"].append(tz)
        b["type"].append(kind)
        b["value"].append(value)
        b["unit"].append(unit)
        b["source"].append(self._named(source, True))
        b["device"].append(self._named(device, False))
        clean = {k: v for k, v in (attrs or {}).items() if v is not None}
        b["attrs"].append(json.dumps(clean, separators=(",", ":")) if clean else None)
        if len(b["start"]) >= self.batch_rows:
            self.flush("interval")

    def daily(self, day: date, kind: str, value: float, unit: str, source: str):
        if kind in self._withheld:
            return self.withhold(1)
        b = self._buf["daily"]
        for name, v in zip(b, (day, kind, float(value), unit, self._named(source, True))):
            b[name].append(v)
        if len(b["date"]) >= self.batch_rows:
            self.flush("daily")

    def annotation(self, day: date, t: int | None, tz: int | None, tag: str, value: str | None,
                   note: str | None, source: str, said: str | None = None):
        """`said` is the text the tag was slugged from, read too: slugging drops what tells "PMSSymptoms" apart."""
        if not self.reproductive and (repro.is_text(tag) or (said is not None and repro.is_text(said))):
            return self.withhold(1)
        b = self._buf["annotation"]
        for name, v in zip(b, (day, t, tz, tag, value, note, self._named(source, True))):
            b[name].append(v)
        if len(b["date"]) >= self.batch_rows:
            self.flush("annotation")

    def withholds_lab(self, r: labs.Reading) -> bool:
        return r.type in self._withheld or (not self.reproductive and repro.is_text(r.attrs.get("name") or ""))

    def lab(self, day: date, t: int | None, tz: int | None, r: labs.Reading, source: str):
        """One lab value. A marker of reproductive or sexual health, or an unlisted one printed under such a name, is
        withheld like any other record of the category."""
        if self.withholds_lab(r):
            return self.withhold(1)
        b = self._buf["result"]
        clean = {k: v for k, v in r.attrs.items() if v is not None}
        row = (day, t, tz, r.type, r.value, r.text, r.comparator, r.unit, r.ref_low, r.ref_high, self._named(source, True),
               json.dumps(clean, separators=(",", ":"), sort_keys=True) if clean else None)
        for name, v in zip(b, row):
            b[name].append(v)
        if len(b["date"]) >= self.batch_rows:
            self.flush("result")

    def flush(self, shape: str) -> None:
        cols = self._buf[shape]
        first = next(iter(cols.values()))
        if not first:
            return
        table = pa.Table.from_arrays([pa.array(cols[f.name], type=f.type) for f in LOOSE[shape]], schema=LOOSE[shape])
        schema.validate(shape, table)
        self.rows[shape] += table.num_rows
        if shape == "annotation":
            self.tags.update(cols["tag"])
        else:
            self.types.update(cols["type"])
        if shape in ("sample", "interval"):
            first, last = ("t", "t") if shape == "sample" else ("start", "end")
            tzs = cols["tz_offset_min"]
            self._days.append(min(epoch_day(us, tz) for us, tz in zip(cols[first], tzs)))
            self._days.append(max(epoch_day(us, tz) for us, tz in zip(cols[last], tzs)))
        # Lab dates stay private, so they never stretch the span a record shows publicly.
        if "date" in cols and shape != "result":
            self._days += [min(cols["date"]).toordinal() - EPOCH_ORDINAL, max(cols["date"]).toordinal() - EPOCH_ORDINAL]
        if self._days:
            self._days = [min(self._days), max(self._days)]
        if self.sink is not None:
            self.sink.write(shape, table)
        else:
            self._kept[shape].append(table)
        self._buf[shape] = {name: [] for name in cols}

    def result(self, source: str, warnings: list[str], **stats: Any) -> ImportResult:
        for shape in schema.SHAPES:
            self.flush(shape)
        tables = {}
        if self.sink is None:
            tables = {s: pa.concat_tables(t) if t else LOOSE[s].empty_table() for s, t in self._kept.items()}
        span = None
        if self._days:
            span = {"start": day_from_epoch(self._days[0]).isoformat(), "end": day_from_epoch(self._days[1]).isoformat()}
        base = {
            "rows": {s: self.rows[s] for s in schema.SHAPES},
            "types": dict(sorted(self.types.items())),
            "tags": dict(sorted(self.tags.items())),
            "date_range": span,
            "reproductive": {"collected": self.reproductive, "skipped": self.withheld["records"], "files": self.withheld["files"]},
        }
        return ImportResult(source, tables, {**base, **stats}, warnings)


def members(path: Path) -> Iterator[tuple[str, Callable[[], IO[bytes]]]]:
    """(relative name, opener) for every file in a directory, a zip, or the single file itself."""
    path = Path(path)
    if path.is_dir():
        for f in sorted(path.rglob("*")):
            name = f.relative_to(path).as_posix()
            if f.is_file() and not _junk(name):
                yield name, (lambda f=f: f.open("rb"))
    elif zipfile.is_zipfile(path):
        z = zipfile.ZipFile(path)  # stays open as long as an opener references it
        for info in z.infolist():
            if not info.is_dir() and not _junk(info.filename):
                yield info.filename, (lambda info=info: z.open(info))
    else:
        yield path.name, (lambda: path.open("rb"))


def _junk(name: str) -> bool:
    """macOS zips carry __MACOSX/._* resource forks and .DS_Store files that only look like data."""
    return name.startswith("__MACOSX/") or any(part.startswith(".") for part in name.split("/"))


def text(opener: Callable[[], IO[bytes]]) -> io.TextIOWrapper:
    return io.TextIOWrapper(opener(), encoding="utf-8-sig", newline="")


def spill(opener: Callable[[], IO[bytes]]) -> IO[bytes]:
    """Copy a nested archive to a temp file: zipfile needs cheap seeks that a compressed stream cannot give."""
    tmp = tempfile.TemporaryFile()
    with opener() as src:
        shutil.copyfileobj(src, tmp, 1 << 20)
    tmp.seek(0)
    return tmp


def top_counts(counter: Counter, n: int = 5) -> str:
    return ", ".join(f"{name} {count:,}" for name, count in counter.most_common(n))
