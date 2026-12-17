"""What the adapters need from schema/types.yaml, mappings.yaml and labs.yaml, shipped as standards.json so the
package works from PyPI alone, plus the local-time helpers the FHIR and Open mHealth exports share.

tests/test_standards.py holds standards.json equal to the YAML. After the YAML changes, from py/client run:

    uv run python -m bodydata.to.standards --write
"""

from __future__ import annotations

import json
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

if TYPE_CHECKING:
    from bodydata import Record

PATH = Path(__file__).with_name("standards.json")
LOINC_SYSTEM = "http://loinc.org"
UCUM_SYSTEM = "http://unitsofmeasure.org"


@cache
def tables() -> dict[str, Any]:
    """{"ucum": unit -> UCUM code, "types": type -> its unit, label and mappings, "markers": lab marker -> LOINC and
    conversions}, as standards.json ships them."""
    return json.loads(PATH.read_text())


def build(schema_dir: Path) -> dict[str, Any]:
    """standards.json's content, worked out from the YAML in `schema_dir` (needs PyYAML, which only tests use)."""
    import yaml

    types_yaml = yaml.safe_load((schema_dir / "types.yaml").read_text())
    mappings = yaml.safe_load((schema_dir / "mappings.yaml").read_text())
    labs = yaml.safe_load((schema_dir / "labs.yaml").read_text())
    ucum = dict(types_yaml["ucum"]) | {key: unit["ucum"] for key, unit in labs["units"].items()}
    types = {}
    for name, spec in types_yaml["types"].items():
        entry = {key: spec[key] for key in ("shape", "unit", "label", "category")}
        mapped = mappings["types"].get(name) or {}
        for standard in ("omh", "loinc"):
            if standard in mapped:
                entry[standard] = {k: v for k, v in mapped[standard].items() if k != "note"}
        types[name] = entry
    markers = {}
    for name, spec in labs["markers"].items():
        code, long_name = next(iter((spec.get("loinc") or {None: None}).items()))
        markers[name] = {"label": spec["label"], "unit": spec["unit"], "loinc": code, "loinc_name": long_name,
                         "convert": spec.get("convert") or {}}
    notice = next(line[2:] for line in (schema_dir / "labs.yaml").read_text().splitlines() if "LOINC is copyright" in line)
    return {"spec_version": types_yaml["spec_version"], "checked": mappings["checked"], "notice": notice,
            "ucum": ucum, "types": types, "markers": markers}


def local_iso(t: pd.Series, offset_min: pd.Series) -> pd.Series:
    """UTC timestamps as ISO 8601 strings in the wearer's local time at the moment, with its offset."""
    offset = pd.to_numeric(offset_min).fillna(0).astype(int)
    local = (t.dt.tz_convert("UTC").dt.tz_localize(None) + pd.to_timedelta(offset, unit="min"))
    sign = offset.map(lambda m: "-" if m < 0 else "+")
    hours, minutes = offset.abs() // 60, offset.abs() % 60
    stamp = local.dt.strftime("%Y-%m-%dT%H:%M:%S")
    fraction = local.dt.microsecond.map(lambda us: f".{us:06d}".rstrip("0") if us else "")
    return stamp + fraction + sign + hours.map("{:02d}".format) + ":" + minutes.map("{:02d}".format)


def day_offsets(record: Record, dates: pd.Series) -> pd.Series:
    """Each local date's UTC offset in minutes: the commonest among the record's own timestamped rows that day, else
    the nearest day's, else 0 for a record with no timestamps at all."""
    seen = []
    for frame, column in ((record.samples(), "t"), (record.intervals(), "start")):
        if len(frame):
            local = frame[column].dt.tz_convert("UTC").dt.tz_localize(None)
            local += pd.to_timedelta(frame["tz_offset_min"].astype("int64"), unit="min")
            seen.append(pd.DataFrame({"date": local.dt.date, "offset": frame["tz_offset_min"].astype("int64")}))
    wanted = pd.Index(sorted(set(dates)))
    if not seen or not len(wanted):
        return pd.Series(0, index=wanted, dtype="int64")
    both = pd.concat(seen)
    by_day = both.groupby("date")["offset"].agg(lambda s: s.mode().iloc[0])
    by_day.index = pd.to_datetime(by_day.index)
    target = pd.to_datetime(wanted)
    nearest = by_day.reindex(by_day.index.union(target)).interpolate(method="nearest").ffill().bfill()
    return pd.Series(nearest.loc[target].to_numpy().astype("int64"), index=wanted)


def day_span(dates: pd.Series, offsets: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Each local date's start and end as ISO strings at that day's offset."""
    start = pd.to_datetime(dates.astype(str)).dt.tz_localize("UTC")
    minutes = dates.map(offsets).astype("int64")
    utc_start = start - pd.to_timedelta(minutes, unit="min")
    return local_iso(utc_start, minutes), local_iso(utc_start + pd.Timedelta(days=1), minutes)


def _write(schema_dir: Path) -> None:
    PATH.write_text(json.dumps(build(schema_dir), indent=1, ensure_ascii=False, sort_keys=False) + "\n")
    print(f"wrote {PATH}")


if __name__ == "__main__":
    if sys.argv[1:2] != ["--write"]:
        sys.exit("usage: python -m bodydata.to.standards --write [schema_dir]")
    _write(Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parents[4] / "schema")
