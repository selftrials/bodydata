"""The canonical schema: four table shapes plus the type registry in schema/types.yaml."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cache
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import yaml


class SchemaError(ValueError):
    pass


@dataclass(frozen=True)
class TypeDef:
    name: str
    shape: str
    unit: str
    category: str
    label: str
    sensitive: bool = False
    vendor: str | None = None


@dataclass(frozen=True)
class Registry:
    units: dict[str, str]
    types: dict[str, TypeDef]
    ucum: dict[str, str | None]


_ARROW = {
    "timestamp_utc": pa.timestamp("us", tz="UTC"),
    "date": pa.date32(),
    "int16": pa.int16(),
    "float64": pa.float64(),
    "string": pa.string(),
    "json": pa.string(),
}


def types_path() -> Path:
    if env := os.environ.get("SELFTRIALS_TYPES"):
        return Path(env)
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "schema" / "types.yaml"
        if candidate.exists():
            return candidate
    raise FileNotFoundError("schema/types.yaml not found; set SELFTRIALS_TYPES")


@cache
def _raw() -> dict:
    return yaml.safe_load(types_path().read_text())


@cache
def labs_raw() -> dict:
    """schema/labs.yaml beside types.yaml: lab markers and the units only they use."""
    path = types_path().with_name("labs.yaml")
    return yaml.safe_load(path.read_text()) if path.exists() else {"units": {}, "markers": {}}


# A lab result whose code or name matches no marker keeps the unit it was printed in.
UNLISTED_LAB = re.compile(r"^lab\.(loinc\.[0-9]{1,7}-[0-9]|other)$")


@cache
def registry() -> Registry:
    raw, labs = _raw(), labs_raw()
    types = {name: TypeDef(name=name, **spec) for name, spec in raw["types"].items()}
    for name, m in (labs.get("markers") or {}).items():
        category = "reproductive" if m.get("reproductive") else "labs"
        types[name] = TypeDef(name=name, shape="result", unit=m["unit"], category=category, label=m["label"], sensitive=True)
    units = dict(raw["units"]) | {k: v["label"] for k, v in (labs.get("units") or {}).items()}
    ucum = dict(raw.get("ucum") or {}) | {k: v.get("ucum") for k, v in (labs.get("units") or {}).items()}
    return Registry(units=units, types=types, ucum=ucum)


EXITS = ("publish", "download", "pool", "api", "model")
SOURCES_OFF = "SELFTRIALS_SOURCES_OFF"


def source_rules() -> dict[str, dict]:
    """`source_rules` in schema/types.yaml, as web/lib/convert/sources.ts reads it: a way out a vendor doesn't list is open."""
    return {k.strip().lower(): dict(v) for k, v in (_raw().get("source_rules") or {}).items()}


SOURCE_NAMES = {"oura": "Oura", "whoop": "WHOOP", "withings": "Withings", "strava": "Strava", "garmin": "Garmin",
                "polar": "Polar", "fitbit": "Fitbit", "apple": "Apple Health", "dexcom": "Dexcom",
                "libre": "FreeStyle Libre", "nightscout": "Nightscout", "lingo": "Lingo", "stelo": "Stelo", "bodyspec": "BodySpec",
                "inbody": "InBody", "omron": "Omron", "openscale": "openScale", "cronometer": "Cronometer",
                "macrofactor": "MacroFactor", "hevy": "Hevy", "peloton": "Peloton", "activity_files": "Activity files",
                "wger": "wger", "sparkyfitness": "SparkyFitness", "quest": "Quest",
                "labcorp": "Labcorp", "function": "Function Health", "superpower": "Superpower", "lab": "Lab report",
                "open_wearables": "Open Wearables", "suunto": "Suunto", "samsung": "Samsung Health", "health_connect": "Health Connect",
                "google_health": "Google Health", "ultrahuman": "Ultrahuman", "sensorbio": "Sensor Bio",
                "fhir": "Health records", "mirobody": "Mirobody"}


def source_name(source: str) -> str:
    """A stream's vendor as people know it ("apple.apple_watch" is Apple Health), as web/lib/convert/sources.ts names it."""
    return SOURCE_NAMES.get(_vendor(source), source)


def _vendor(source: str) -> str:
    return source.split(".")[0].strip().lower()


def blocked(exits: Iterable[str], env: Mapping[str, str] = os.environ) -> set[str]:
    """The vendors whose data may not go out through any of `exits`: by the rules, and by SELFTRIALS_SOURCES_OFF
    (`vendor:exit` pairs, comma-separated), which can only close a way out. The switch is read on every call."""
    exits = set(exits)
    out = {v for v, rule in source_rules().items() if any(rule.get(e) is False for e in exits)}
    for pair in env.get(SOURCES_OFF, "").split(","):
        vendor, _, exit_ = (s.strip().lower() for s in pair.partition(":"))
        if vendor and exit_ in exits:
            out.add(vendor)
    return out


def may_leave(sources: Iterable[str] | None, exits: Iterable[str], env: Mapping[str, str] = os.environ) -> bool:
    """Whether data from every one of `sources` may go out through all of `exits`."""
    off = blocked(exits, env)
    return not off or not any(_vendor(s) in off for s in sources or [])


def leaving(t: pa.Table, exits: Iterable[str], env: Mapping[str, str] = os.environ) -> pa.Table:
    """A table's rows whose vendor may go out through `exits`, cut before any per-day merge picks one device a day."""
    off = blocked(exits, env)
    if not off or not t.num_rows:
        return t
    vendor = pc.utf8_lower(pc.utf8_trim_whitespace(pc.list_element(pc.split_pattern(t["source"], "."), 0)))
    return t.filter(pc.invert(pc.is_in(vendor, pa.array(sorted(off)))))


def fed_by(counts: Mapping[str, Mapping[str, int]], types: Iterable[str]) -> list[str]:
    """A result's lineage: the vendors holding any of `types` in a data version's counts (`oura/daily/2026-01`), any shape."""
    wanted = set(types)
    return sorted({_vendor(key.split("/")[0]) for key, per in counts.items() if any(n > 0 and t in wanted for t, n in per.items())})


def lineage(types: Iterable[str | None], counts: Mapping[str, Mapping[str, int]], record_sources: Iterable[str],
            window: tuple[date, date] | None = None) -> list[str]:
    """`fed_by` for one result, over the months `window` touches when it has one (a trial's baseline to its end). A type of
    None, a score or formula the web works out with look-backs of up to a year before each day, counts every vendor in the
    whole version, whatever the window, or the record's sources when the version has none."""
    types = list(types)
    every = {_vendor(k.split("/")[0]) for k in counts} or {_vendor(s) for s in record_sources}
    if window:
        months, m = set(), window[0].replace(day=1)
        while m <= window[1]:
            months.add(m.strftime("%Y-%m"))
            m = (m + timedelta(days=32)).replace(day=1)
        counts = {k: v for k, v in counts.items() if k.split("/")[-1] in months}
    vendors = set(fed_by(counts, [t for t in types if t]))
    if any(t is None for t in types):
        vendors |= every
    return sorted(vendors)


def _arrow_schema(columns: list[dict]) -> pa.Schema:
    return pa.schema(
        [pa.field(c["name"], _ARROW[c["type"]], nullable=c.get("nullable", False)) for c in columns]
    )


SHAPES: dict[str, pa.Schema] = {name: _arrow_schema(cols) for name, cols in _raw()["shapes"].items()}


def empty(shape: str) -> pa.Table:
    return SHAPES[shape].empty_table()


def table(shape: str, rows: list[dict]) -> pa.Table:
    """Build a shape table from row dicts; nulls survive so validate() can report them."""
    loose = pa.schema([f.with_nullable(True) for f in SHAPES[shape]])
    return pa.Table.from_pylist(rows, schema=loose)


def validate(shape: str, t: pa.Table) -> None:
    """Raise SchemaError unless `t` is a well-formed table of `shape`."""
    expected = SHAPES[shape]
    if t.schema.names != expected.names:
        raise SchemaError(f"{shape} columns must be {expected.names}, got {t.schema.names}")
    for field in expected:
        actual = t.schema.field(field.name).type
        if actual != field.type:
            raise SchemaError(f"column '{field.name}' must be {field.type}, got {actual}")
        if not field.nullable and t.column(field.name).null_count:
            raise SchemaError(f"nulls in '{field.name}'")
    if shape == "annotation":
        return
    if shape == "result":
        _validate_result(t)
    reg = registry()
    pairs = t.select(["type", "unit"]).group_by(["type", "unit"]).aggregate([]).to_pylist()
    for pair in pairs:
        if shape == "result" and UNLISTED_LAB.match(pair["type"]):
            continue
        typedef = reg.types.get(pair["type"])
        if typedef is None:
            raise SchemaError(f"unknown type '{pair['type']}'")
        if typedef.shape != shape:
            raise SchemaError(f"'{typedef.name}' is a {typedef.shape} type, not {shape}")
        if pair["unit"] != typedef.unit:
            raise SchemaError(f"'{typedef.name}' must be in '{typedef.unit}', got '{pair['unit']}'")
    if shape == "interval" and pc.any(pc.less(t["end"], t["start"])).as_py():
        raise SchemaError("an interval ends before it starts")


def _validate_result(t: pa.Table) -> None:
    if pc.any(pc.and_(pc.is_null(t["value"]), pc.is_null(t["text"]))).as_py():
        raise SchemaError("a lab result has neither a value nor a written result")
    bad = pc.and_(pc.is_valid(t["comparator"]), pc.invert(pc.is_in(t["comparator"], pa.array(["<", ">", "<=", ">="]))))
    if pc.any(bad).as_py():
        raise SchemaError("a lab result's comparator must be <, >, <= or >=")
    if pc.any(pc.and_(pc.is_valid(t["comparator"]), pc.is_null(t["value"]))).as_py():
        raise SchemaError("a lab result with a comparator has no value")
