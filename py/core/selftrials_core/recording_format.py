"""The paired-recording format in schema/recording.yaml, and the three files written from it: the JSON Schema of
recording.json, the tables bodydata's checker reads (py/client/bodydata/recording_format.json) and FORMAT.md's section.

`python -m selftrials_core.spec --write` writes all of them; tests fail when one no longer matches the YAML."""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path

import yaml

from selftrials_core import schema

COLUMN_TYPES = ("float64", "timestamp", "string", "date")
TIMINGS = ("grain", "rate", "beats", "spans", "events", "records")
SCHEMA_FILE = "recording.schema.json"
CLIENT_FILE = Path("py") / "client" / "bodydata" / "recording_format.json"
SLUG = "^[a-z0-9][a-z0-9-]{0,63}$"
UTC = "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]{1,6})?Z$"


def path() -> Path:
    return schema.types_path().with_name("recording.yaml")


@cache
def raw() -> dict:
    return yaml.safe_load(path().read_text())


def schema_path() -> Path:
    return path().with_name(SCHEMA_FILE)


def client_path() -> Path:
    return path().parent.parent / CLIENT_FILE


def columns(spec: dict | str) -> list[list] | str:
    """A kind's columns as [name, type, nullable]; a type ending in `?` may be empty."""
    if spec == "channels":
        return spec
    return [[name, kind.rstrip("?"), kind.endswith("?")] for name, kind in spec.items()]


def record_types(kind: dict) -> list[str]:
    rec = kind.get("record")
    return [] if rec in (None, "any") else [rec] if isinstance(rec, str) else list(rec)


def problems() -> list[str]:
    """Everything wrong with recording.yaml on its own and against types.yaml and mappings.yaml; empty when sound."""
    r, out = raw(), []
    types = schema._raw()["types"]
    if r.get("format_version") not in r.get("versions", []):
        out.append(f"format_version {r.get('format_version')!r} is not among versions")
    sites = r["sites"]
    out += [f"site_words: {s!r} is not a site" for s in r["site_words"] if s not in sites]
    out += [f"stages: {s} collapses to {to!r}, not a stage" for s, to in r["stages"].items() if to not in r["stages"]]
    out += [f"rhythms: {s} is rhythm.{to}, not a type in types.yaml" for s, to in r["rhythms"].items() if f"rhythm.{to}" not in types]
    for name, k in r["kinds"].items():
        where = f"kinds.{name}: "
        if not re.match(SLUG, name):
            out.append(f"{where}not a lowercase name")
        if set(k) != {"label", "columns", "units", "timing", "record", "since"}:
            out.append(f"{where}needs exactly label, columns, units, timing, record and since")
            continue
        if k["timing"] not in TIMINGS:
            out.append(f"{where}timing {k['timing']!r} is not one of {', '.join(TIMINGS)}")
        if k["since"] not in r["versions"]:
            out.append(f"{where}since {k['since']!r} is not among versions")
        cols = columns(k["columns"])
        if cols != "channels":
            out += [f"{where}column {c} has type {t!r}" for c, t, _ in cols if t not in COLUMN_TYPES]
            out += [f"{where}a column may not be called {c}" for c, _, _ in cols if c in ("t", "status")]
        if k["timing"] == "spans" and (cols == "channels" or cols[:1] != [["end", "timestamp", False]]):
            out.append(f"{where}a span kind's first column must be end")
        out += [f"{where}record {t!r} is not a type in types.yaml" for t in record_types(k) if t not in types]
    placement = (_mappings().get("placement") or {})
    out += [f"mappings.yaml placement: no entry for site {s}" for s in sites if s not in placement]
    out += [f"mappings.yaml placement: {s!r} is not a site" for s in placement if s not in sites]
    for site, entry in placement.items():
        for std, code in (entry or {}).items():
            if std not in ("healthkit", "health_connect") or not isinstance(code, dict) or not str(code.get("value", "")).strip():
                out.append(f"mappings.yaml placement.{site}.{std}: must be healthkit or health_connect with a value")
            elif std == "healthkit" and not code["value"].startswith("HKHeartRateSensorLocation"):
                out.append(f"mappings.yaml placement.{site}.healthkit: {code['value']!r} is not an HKHeartRateSensorLocation")
    return out


def _mappings() -> dict:
    return yaml.safe_load(path().with_name("mappings.yaml").read_text())


def tables() -> dict:
    """What bodydata's checker reads in place of the YAML, which it ships without: vocabularies, kinds and the record
    types (shape and unit) a `record` stream's rows may name."""
    r = raw()
    keep = ("format", "format_version", "versions", "sites", "sides", "site_words", "form_factors", "sensor_kinds",
            "lights", "processing", "polarity", "settings", "hands", "consent_bases", "session_kinds", "roles",
            "made_by", "clock_kinds", "scorers", "stages", "conditions", "respiratory_events", "energy_parts",
            "rhythms")
    out = {k: r[k] for k in keep}
    out["kinds"] = {name: {**k, "columns": columns(k["columns"]), "record": k["record"]} for name, k in r["kinds"].items()}
    out["record_types"] = {name: [t["shape"], t["unit"]] for name, t in schema._raw()["types"].items()}
    return out


def _channel() -> dict:
    return {"type": "object", "required": ["name", "unit"], "properties": {
        "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"}, "unit": {"type": "string"},
        "light": {"type": ["string", "null"]}, "wavelength_nm": {"type": ["number", "null"]},
        "led": {"type": ["string", "integer"]}, "photodiode": {"type": ["string", "integer"]}}}


def _when(kinds: list[str], then: dict) -> dict:
    return {"if": {"properties": {"kind": {"enum": kinds}}}, "then": then}


def json_schema() -> dict:
    """recording.schema.json: every field the description may hold; the checker also reads the stream files."""
    r = raw()
    kinds = r["kinds"]
    by = lambda test: [n for n, k in kinds.items() if test(k)]  # noqa: E731
    slug = {"$ref": "#/$defs/slug"}
    nullable_enum = lambda values: {"enum": [*values, None]}  # noqa: E731
    device = {
        "type": "object",
        "required": ["id", "model", "firmware", "role", "route"],
        "properties": {
            "id": slug, "model": {"type": "string", "minLength": 1}, "maker": {"type": "string"},
            "firmware": {"type": ["string", "null"]}, "worn": {"type": "string", "minLength": 1},
            "role": {"enum": r["roles"]},
            "route": {"type": "object", "required": ["name", "tool", "tool_version"], "properties": {
                "name": {"type": "string"}, "tool": {"type": "string"}, "tool_version": {"type": ["string", "null"]}}},
            "form_factor": {"enum": r["form_factors"]},
            "placement": {"type": "object", "required": ["site"], "additionalProperties": False, "properties": {
                "site": {"enum": r["sites"]}, "side": nullable_enum(r["sides"]), "dominant": {"type": ["boolean", "null"]},
                "detail": {"type": "string"}}},
            "sensors": {"type": "array", "items": {"type": "object", "required": ["id", "kind"], "properties": {
                "id": slug, "kind": {"enum": r["sensor_kinds"]}, "model": {"type": "string"}, "maker": {"type": "string"}}}},
        },
        "if": {"properties": {"form_factor": {"const": "annotation"}}, "required": ["form_factor"]},
        "then": {"properties": {"route": {"properties": {"name": {"const": "annotated"}}}}},
        "else": {"required": ["worn"]},
    }
    stream = {
        "type": "object",
        "required": ["id", "device", "kind", "made_by", "unit", "clock", "file", "rows", "sha256", "first", "last"],
        "properties": {
            "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,63}\\.[a-z0-9][a-z0-9-]{0,63}$"},
            "device": slug,
            "kind": {"enum": list(kinds)},
            "made_by": {"type": "object", "required": ["kind"], "properties": {
                "kind": {"enum": r["made_by"]}, "name": {"type": "string"}, "version": {"type": "string"},
                "from": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
                "if": {"properties": {"kind": {"const": "algorithm"}}}, "then": {"required": ["name", "version", "from"]}},
            "unit": {"type": "string"}, "clock": {"type": "string"}, "sensor": slug,
            "rate_hz": {"type": "number", "exclusiveMinimum": 0}, "even": {"type": "boolean"},
            "grain_s": {"type": "number", "exclusiveMinimum": 0}, "stamp": {"enum": ["start", "end"]},
            "channels": {"type": "array", "minItems": 1, "items": _channel()},
            "processing": {"enum": r["processing"]}, "polarity": {"enum": r["polarity"]},
            "range_g": {"type": "number", "exclusiveMinimum": 0}, "axes": {"type": "string", "minLength": 1},
            "scored_by": {"type": "object", "required": ["kind"], "properties": {
                "kind": {"enum": r["scorers"]}, "rules": {"type": "string"}, "scorers": {"type": "integer", "minimum": 1}}},
            "part": {"enum": r["energy_parts"]},
            "vocabulary": {"type": "string", "minLength": 1},
            "question": {"type": "string", "minLength": 1},
            "scale": {"type": "object", "required": ["min", "max"], "properties": {"min": {"type": "number"}, "max": {"type": "number"}}},
            "status_ok": {"type": "array", "items": {"type": "integer"}},
            "note": {"type": "string"},
            "file": {"type": "string", "pattern": "^streams/[a-z0-9.-]+\\.parquet$"},
            "rows": {"type": "integer", "minimum": 0},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "first": {"anyOf": [{"$ref": "#/$defs/utc"}, {"type": "null"}]},
            "last": {"anyOf": [{"$ref": "#/$defs/utc"}, {"type": "null"}]},
        },
        "allOf": [
            _when(by(lambda k: k["timing"] == "grain"), {"required": ["grain_s", "stamp"]}),
            _when(by(lambda k: k["timing"] == "rate"), {"required": ["rate_hz"]}),
            _when(by(lambda k: k["columns"] == "channels"), {"required": ["channels"]}),
            *[_when([n], {"properties": {"unit": {"enum": k["units"]}}}) for n, k in kinds.items() if k["units"]],
            _when(["energy"], {"required": ["part"]}),
            _when(["label"], {"required": ["vocabulary"]}),
            _when(["rating"], {"required": ["question", "scale"]}),
            {"if": {"required": ["kind", "made_by"], "properties": {"kind": {"const": "sleep-stage"},
                                                                     "made_by": {"properties": {"kind": {"const": "reference"}}}}},
             "then": {"required": ["scored_by"]}},
        ],
    }
    newer = {"properties": {
        "devices": {"items": {"if": {"not": {"required": ["form_factor"], "properties": {"form_factor": {"const": "annotation"}}}},
                              "then": {"required": ["placement"]}}},
        "streams": {"items": {"properties": {"channels": {"items": {"properties": {"light": {"enum": [*r["lights"], None]}}}}},
                              **_when(["ppg"], {"properties": {"channels": {"items": {"required": ["light"]}}}})}}}}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://selftrials.com/schema/recording.schema.json",
        "title": f"Paired recording description (recording.json), format {r['format_version']}",
        "description": "Written from schema/recording.yaml. One person's night or session, worn with several devices beside "
                       "a reference. docs/paired-recording.md is the spec; bodydata.recording.check also checks the stream "
                       "files, their hashes and their columns, which a schema cannot.",
        "type": "object",
        "required": ["format", "format_version", "id", "person", "session", "devices", "reference", "clocks", "streams",
                     "licence", "consent", "digest", "written_at", "written_by"],
        "properties": {
            "format": {"const": r["format"]},
            "format_version": {"type": "string", "pattern": "^0\\.[0-9]+\\.[0-9]+$"},
            "id": slug,
            "person": {"type": "object", "required": ["pseudonym"], "properties": {
                "pseudonym": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$"},
                "sex": {"enum": ["female", "male", "other", None]},
                "age_band": {"type": ["string", "null"], "pattern": "^[0-9]{1,3}-[0-9]{1,3}$"},
                "skin_tone": {"type": ["object", "null"], "required": ["scale", "value"], "properties": {
                    "scale": {"enum": ["MST", "Fitzpatrick", "ITA"]}, "value": {"type": ["string", "number"]}}},
                "dominant_hand": nullable_enum(r["hands"]),
                "mass_kg": {"type": ["number", "null"], "exclusiveMinimum": 0}}},
            "session": {"type": "object", "required": ["kind", "start", "end", "tz_offset_min"], "properties": {
                "kind": {"enum": r["session_kinds"]}, "start": {"$ref": "#/$defs/utc"}, "end": {"$ref": "#/$defs/utc"},
                "tz_offset_min": {"type": "integer", "minimum": -840, "maximum": 840}, "note": {"type": "string"},
                "setting": {"enum": r["settings"]}, "protocol": {"type": "string", "minLength": 1}}},
            "devices": {"type": "array", "minItems": 2, "items": device},
            "reference": slug,
            "references": {"type": "object", "propertyNames": {"pattern": SLUG}, "additionalProperties": slug},
            "clocks": {"type": "array", "minItems": 1, "items": {"type": "object", "required": ["id", "kind", "to_utc_ms"],
                       "properties": {"id": {"type": "string", "minLength": 1}, "kind": {"enum": r["clock_kinds"]},
                                      "to_utc_ms": {"type": "integer"}, "note": {"type": "string"}}}},
            "streams": {"type": "array", "minItems": 1, "items": stream},
            "licence": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string", "minLength": 1}, "url": {"type": "string"}}},
            "consent": {"type": "object", "required": ["public", "basis"], "properties": {
                "public": {"type": "boolean"}, "basis": {"enum": r["consent_bases"]}, "date": {"type": "string"}, "note": {"type": "string"}}},
            "source": {"type": "object", "properties": {
                "dataset": {"type": "string"}, "doi": {"type": ["string", "null"]}, "cite": {"type": ["string", "null"]},
                "originals": {"type": "array", "items": {"type": "object", "required": ["path", "sha256"], "properties": {
                    "path": {"type": "string"}, "sha256": {"type": "string"}, "bytes": {"type": "integer"}}}}}},
            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "written_at": {"$ref": "#/$defs/utc"},
            "written_by": {"type": "object", "required": ["name", "version"]},
        },
        "if": {"properties": {"format_version": {"not": {"pattern": "^0\\.1\\."}}}},
        "then": newer,
        "$defs": {"slug": {"type": "string", "pattern": SLUG}, "utc": {"type": "string", "pattern": UTC}},
    }


def _md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def markdown() -> list[str]:
    """FORMAT.md's section on paired recordings: the fixed lists and every kind with its record type."""
    r = raw()
    code = lambda values: ", ".join(f"`{v}`" for v in values)  # noqa: E731
    lines = [
        f"## Paired recordings, format {r['format_version']}", "",
        "The raw side of the standard, from `schema/recording.yaml`: one person's night or session worn with several "
        "devices beside a reference, as a folder of `recording.json` and one Parquet table per stream. "
        "`docs/paired-recording.md` explains each field; `schema/recording.schema.json` is the description's JSON "
        f"Schema. A reader takes {code(r['versions'])}.", "",
        "| List | Values |", "|---|---|",
        f"| Placement `site` | {code(r['sites'])} |",
        f"| `form_factor` | {code(r['form_factors'])} |",
        f"| Sensor `kind` | {code(r['sensor_kinds'])} |",
        f"| PPG channel `light` | {code(r['lights'])} |",
        f"| Stream `processing` | {code(r['processing'])} |",
        f"| PPG `polarity` | {code(r['polarity'])} |",
        f"| Session `setting` | {code(r['settings'])} |",
        f"| `scored_by.kind` | {code(r['scorers'])} |",
        f"| `condition` | {code(r['conditions'])} |",
        f"| Respiratory `event` | {code(r['respiratory_events'])} |",
        f"| Energy `part` | {code(r['energy_parts'])} |",
        "",
        "Sleep stages, and what each collapses to on four stages: "
        + ", ".join(f"`{s}` → `{to}`" for s, to in r["stages"].items()) + ".", "",
        "Heart rhythms, and the record type each is: "
        + ", ".join(f"`{s}` → `rhythm.{to}`" for s, to in r["rhythms"].items()) + ".", "",
        "| Kind | What it holds | Columns after `t` | Unit | Timing | Record type | Since |", "|---|---|---|---|---|---|---|",
    ]
    for name, k in r["kinds"].items():
        cols = columns(k["columns"])
        cols_md = "one per channel" if cols == "channels" else ", ".join(f"`{c}`" + (" (may be empty)" if n else "") for c, _, n in cols) or "none"
        units = code(k["units"]) if k["units"] else "each channel's own"
        rec = "each row's own `type`" if k["record"] == "any" else code(record_types(k)) or ""
        lines.append(f"| `{name}` | {_md(k['label'])} | {cols_md} | {units} | {k['timing']} | {rec} | {k['since']} |")
    lines += ["", "Timing: " + "; ".join(f"**{t}**: {_md(w).lower()}" for t, w in r["timings"].items()) + ".", ""]
    m = _mappings()["placement"]
    lines += ["### Placement in other standards", "",
              "Each `site` beside HealthKit's heart-rate sensor location (`HKMetadataKeyHeartRateSensorLocation`) and "
              "Health Connect's measurement locations.", "",
              "| Site | HealthKit | Health Connect |", "|---|---|---|"]
    cell = lambda c: "" if not c else f"`{c['value']}`" + (f" ({_md(c['note'])})" if c.get("note") else "")  # noqa: E731
    lines += [f"| `{s}` | {cell(m[s].get('healthkit'))} | {cell(m[s].get('health_connect'))} |" for s in r["sites"]]
    return lines + [""]


def rendered() -> dict[Path, str]:
    """Each written file's path and the text it must hold."""
    return {schema_path(): json.dumps(json_schema(), indent=2, ensure_ascii=False) + "\n",
            client_path(): json.dumps(tables(), indent=1, ensure_ascii=False) + "\n"}
