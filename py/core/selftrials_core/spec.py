"""The Body Data Standard: types.yaml's spec version, the translation table in schema/mappings.yaml, and
schema/FORMAT.md written from those files, labs.yaml and recording.yaml, so the readable spec cannot drift from them.

`python -m selftrials_core.spec` prints FORMAT.md; `--write` replaces it and the files recording_format writes."""

from __future__ import annotations

import re
import sys
from functools import cache
from pathlib import Path

import yaml

from selftrials_core import recording_format, schema
from selftrials_core.labs import LOINC

STANDARDS = ("omh", "loinc", "healthkit", "health_connect")
QUALIFIERS = ("field", "value", "note")
SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
IDS = {
    "omh": re.compile(r"^(omh:[a-z0-9-]+:[0-9]+\.[0-9]+|https://w3id\.org/ieee/ieee-1752-schema/[a-z0-9-]+\.json)$"),
    "healthkit": re.compile(r"^HK(QuantityTypeIdentifier|CategoryTypeIdentifier|DataTypeIdentifier)[A-Z][A-Za-z0-9]*$"
                            r"|^HK(WorkoutTypeIdentifier|WorkoutRouteTypeIdentifier|ElectrocardiogramType)$"),
    "health_connect": re.compile(r"^[A-Z][A-Za-z0-9]*Record$"),
}
FILE = "FORMAT.md"
LOINC_NOTICE = ("This material contains content from LOINC (http://loinc.org). LOINC is copyright © Regenstrief Institute, "
                "Inc. and the Logical Observation Identifiers Names and Codes (LOINC) Committee and is available at no cost "
                "under the license at http://loinc.org/license. LOINC® is a registered United States trademark of "
                "Regenstrief Institute, Inc.")


def mappings_path() -> Path:
    return schema.types_path().with_name("mappings.yaml")


@cache
def mappings() -> dict:
    return yaml.safe_load(mappings_path().read_text())


def spec_version() -> str:
    return str(schema._raw()["spec_version"])


def problems() -> list[str]:
    """Everything wrong with mappings.yaml against types.yaml; empty when every type has a well-formed entry."""
    out: list[str] = []
    if not SEMVER.match(spec_version()):
        out.append(f"spec_version {spec_version()!r} is not MAJOR.MINOR.PATCH")
    types = schema._raw()["types"]
    entries = mappings().get("types") or {}
    out += [f"{t}: no entry in mappings.yaml" for t in types if t not in entries]
    out += [f"{t}: in mappings.yaml but not a type in types.yaml" for t in entries if t not in types]
    for t, entry in entries.items():
        if not isinstance(entry, dict):
            out.append(f"{t}: not a mapping")
            continue
        found = [s for s in STANDARDS if s in entry]
        out += [f"{t}: unknown key {k!r}" for k in entry if k not in (*STANDARDS, "none")]
        if "none" in entry and found:
            out.append(f"{t}: says none but maps {', '.join(found)}")
        if "none" not in entry and not found:
            out.append(f"{t}: maps nothing and gives no reason under none")
        if "none" in entry and not str(entry["none"] or "").strip():
            out.append(f"{t}: none has no reason")
        for s in found:
            out += [f"{t}.{s}: {p}" for p in _code_problems(s, entry[s])]
    sources = schema._raw()["sources"]
    for t, makers in (schema._raw().get("windows") or {}).items():
        if t not in types:
            out.append(f"windows: {t} is not a type")
        out += [f"windows.{t}: {m} is not a source" for m in makers if m not in sources]
    return out


def _code_problems(standard: str, code: object) -> list[str]:
    if not isinstance(code, dict):
        return ["not a mapping"]
    key = "code" if standard == "loinc" else "id"
    allowed = {key, *QUALIFIERS} | ({"name"} if standard == "loinc" else set())
    out = [f"unknown key {k!r}" for k in code if k not in allowed]
    value = code.get(key)
    if not isinstance(value, str):
        return [*out, f"no {key}"]
    if standard == "loinc":
        if not LOINC.match(value) or not _loinc_check_digit_ok(value):
            out.append(f"{value!r} is not a LOINC code")
        if not str(code.get("name") or "").strip():
            out.append("no LOINC long common name")
    elif not IDS[standard].match(value):
        out.append(f"{value!r} is not a {standard} id")
    out += [f"{q} is empty" for q in QUALIFIERS if q in code and not str(code[q]).strip()]
    return out


def _loinc_check_digit_ok(code: str) -> bool:
    """LOINC's mod-10 check digit: double every other digit from the right of the item number, then sum the digits."""
    body, check = code.split("-")
    total = 0
    for i, ch in enumerate(reversed(body)):
        n = int(ch) * (2 if i % 2 == 0 else 1)
        total += n // 10 + n % 10
    return (10 - total % 10) % 10 == int(check)


def _md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _cell(standard: str, code: dict | None) -> str:
    if not code:
        return ""
    if standard == "loinc":
        head = f"`{code['code']}` {_md(code['name'])}"
    elif standard == "omh" and code["id"].startswith("https://"):
        head = f"[IEEE {code['id'].rsplit('/', 1)[1].removesuffix('.json')}]({code['id']})"
    else:
        head = f"`{code['id']}`"
    text = "<br>".join([head] + [f"{q}: `{_md(code[q])}`" for q in ("field", "value") if q in code])
    return f"{text} ({_md(code['note'])})" if "note" in code else text


def render() -> str:
    """FORMAT.md: the shapes, units, every type with its UCUM code, the translation table and the lab markers."""
    raw, m, labs = schema._raw(), mappings(), schema.labs_raw()
    reg = schema.registry()
    version = spec_version()
    lines = [
        f"# The Body Data Standard, version {version}",
        "",
        "Written by `python -m selftrials_core.spec --write` (in `py/core`) from `schema/types.yaml`, "
        "`schema/labs.yaml` and `schema/mappings.yaml`. Change those files, never this one: a test fails when "
        "this file no longer matches them.",
        "",
        "## Versions",
        "",
        f"This is version {version}. A type is added only in a minor version (1.1.0 adds to 1.0.0) and renamed or "
        "removed only in a major one (2.0.0). Labels, notes and mappings to other standards can change in any version. "
        "Every value is stored in its type's unit; a vendor's own score carries the vendor's name at the end of its type.",
        "",
        "## Shapes",
        "",
        "Each row is one of five shapes. Timestamps are UTC; `tz_offset_min` holds the local offset from UTC in "
        "minutes when the row was captured.",
        "",
    ]
    for shape, columns in raw["shapes"].items():
        lines += [f"### {shape}", "", _md(raw.get("shape_notes", {}).get(shape, "")), "",
                  "| Column | Type | Can be empty |", "|---|---|---|"]
        lines += [f"| `{c['name']}` | {c['type']} | {'yes' if c.get('nullable') else ''} |" for c in columns]
        lines.append("")
    download = raw["download"]
    lines += ["## The download", "", _md(" ".join(download["files"].split())), "",
              "`manifest.json` holds:", "", "| Key | What it holds |", "|---|---|"]
    lines += [f"| `{key}` | {_md(what)} |" for key, what in download["manifest"].items()]
    lines += ["", "## Units", "", "| Unit | Meaning | UCUM |", "|---|---|---|"]
    lines += [f"| `{u}` | {_md(label)} | `{_md(raw['ucum'][u])}` |" for u, label in raw["units"].items()]
    lines += ["", "## Types", "",
              "Sensitive types stay private unless their owner opts each one in.", ""]
    for shape in ("sample", "interval", "daily"):
        rows = [(n, t) for n, t in raw["types"].items() if t["shape"] == shape]
        lines += [f"### {shape} ({len(rows)})", "", "| Type | Label | Unit | UCUM | Category | |", "|---|---|---|---|---|---|"]
        for name, t in rows:
            flags = ", ".join(f for f in ("sensitive" if t.get("sensitive") else "", f"vendor: {t['vendor']}" if t.get("vendor") else "") if f)
            lines.append(f"| `{name}` | {_md(t['label'])} | `{t['unit']}` | `{_md(raw['ucum'][t['unit']])}` | {t['category']} | {flags} |")
        lines.append("")
    lines += ["### Each maker's window", "",
              "Where a type alone can't say how a nightly number was worked out, how each maker does it. A row's source "
              "names its maker.", "", "| Type | Maker | Window |", "|---|---|---|"]
    lines += [f"| `{t}` | {maker} | {_md(words)} |" for t, makers in raw.get("windows", {}).items() for maker, words in makers.items()]
    lines.append("")
    standards = m["standards"]
    lines += ["## Translation table", "",
              f"The nearest equivalent of each type in four other standards, checked against each one's own reference on "
              f"{m['checked']}. A blank cell has no equivalent; types with none at all are listed after the table.", ""]
    lines += [f"- **{s['name']}** ({s['url']}): {_md(s['id'])}" for s in standards.values()]
    lines += ["", "| Type | " + " | ".join(standards[s]["name"] for s in STANDARDS) + " |", "|---|" + "---|" * len(STANDARDS)]
    nones = []
    for name, entry in m["types"].items():
        if "none" in entry:
            nones.append((name, entry["none"]))
            continue
        lines.append(f"| `{name}` | " + " | ".join(_cell(s, entry.get(s)) for s in STANDARDS) + " |")
    lines += ["", "### No equivalent", ""] + [f"- `{n}`: {_md(why)}" for n, why in nones]
    markers = labs.get("markers") or {}
    lines += ["", f"## Lab markers ({len(markers)})", "",
              "A `result` row's type is one of these markers, or `lab.loinc.<code>` / `lab.other` for a result no marker "
              "matches, which keeps the unit the lab printed. Each marker's LOINC codes (the FHIR Observation code) come "
              "from `schema/labs.yaml`; a value in another unit is converted with the factor listed there.", "",
              "| Marker | Label | Unit | UCUM | LOINC |", "|---|---|---|---|---|"]
    for name, mk in markers.items():
        ucum = reg.ucum.get(mk["unit"])
        codes = ", ".join(f"`{c}`" for c in (mk.get("loinc") or {}))
        lines.append(f"| `{name}` | {_md(mk['label'])} | `{mk['unit']}` | {f'`{_md(ucum)}`' if ucum else ''} | {codes} |")
    lines += ["", *recording_format.markdown(), "## Notice", "", LOINC_NOTICE]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--write" in argv:
        path = schema.types_path().with_name(FILE)
        path.write_text(text)
        print(f"wrote {path}")
        for other, body in recording_format.rendered().items():
            other.write_text(body)
            print(f"wrote {other}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
