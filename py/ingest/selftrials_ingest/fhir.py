"""FHIR R4 health records, the format patient portals and clinical servers speak: a Bundle, an NDJSON bulk export, a zip of
either (Apple Health's export.zip keeps its hospital records as FHIR files under clinical-records/), or a FHIR server's
search pages (Medplum's among them, fetched by web/lib/sync/providers/fhir.ts). One mapping reads them all.

Lab results go through `selftrials_core.labs` by LOINC code, as a lab report's rows do, so a code no marker lists is kept
under `lab.loinc.<code>` in the unit it came in. Vital signs take the type whose LOINC code schema/mappings.yaml gives it,
the reverse of the FHIR export's table, plus the other sites and methods of one measure a clinic records. Everything else
(conditions, medicines, visits, a questionnaire's answers) stays out and is counted. A stream is `fhir`, or
`fhir.<organisation>` when a record names the organisation that issued it, never a clinician's own name.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from selftrials_core import labs as lab
from selftrials_core import schema, spec

from .common import Collector, ImportResult, ParquetSink, converter, local_day, members, slug, to_us

SOURCE = "fhir"
LOINC_SYSTEM = "http://loinc.org"
COMPARATORS = ("<", ">", "<=", ">=")
SKIPPED_STATUS = ("entered-in-error", "cancelled")
LAB_CATEGORY = "laboratory"
# The vital signs a clinic records (FHIR's vital signs profile, less height and BMI, which have no type here); a wearable's
# measures, like HRV or VO2 max, are never read back from a health record.
VITALS = ("hr", "spo2", "resp_rate", "body_temp", "weight", "body_fat", "bp.systolic", "bp.diastolic", "glucose")
# Codes a clinic or portal writes for a measure mappings.yaml names by one code only.
MORE_VITALS = {
    "8889-8": "hr", "2708-6": "spo2", "59417-6": "spo2", "3141-9": "weight", "8331-1": "body_temp", "8328-7": "body_temp",
    "8332-9": "body_temp", "8333-7": "body_temp", "2339-0": "glucose", "41653-7": "glucose", "15074-8": "glucose",
    "14743-9": "glucose", "2345-7": "glucose",
}
# UCUM codes as converter() names the unit.
UCUM = {
    "/min": "count/min", "{beats}/min": "bpm", "{Beats}/min": "bpm", "{beat}/min": "bpm", "{breaths}/min": "breaths/min",
    "{Breaths}/min": "breaths/min", "mm[Hg]": "mmHg", "Cel": "degC", "[degF]": "degF", "[lb_av]": "lb", "%": "%",
}
# Resources that only describe who or where a record came from: read for an organisation's name, never counted as left out.
SUPPORTING = {"Patient", "Organization", "Practitioner", "PractitionerRole", "Location", "Encounter", "DiagnosticReport",
              "Provenance", "Device", "Bundle", "OperationOutcome"}
FHIR_FILES = (".json", ".ndjson", ".jsonl")
MANY_PEOPLE = "This file holds health records for more than one person. Export just your own record, then import that."
NOTHING = "No FHIR health records were found in this file. Export your record as FHIR from your portal or server, then import that."


@cache
def vitals() -> dict[str, str]:
    """LOINC code -> the sample type it is read as: the code mappings.yaml gives each of VITALS, then MORE_VITALS."""
    mapped = {(spec.mappings()["types"][t].get("loinc") or {}).get("code"): t for t in VITALS}
    return {**{c: t for c, t in mapped.items() if c}, **MORE_VITALS}


def concept_text(concept) -> str | None:
    if not isinstance(concept, dict):
        return None
    return concept.get("text") or next((c.get("display") for c in concept.get("coding") or [] if c.get("display")), None)


def has_value(o: dict) -> bool:
    q = o.get("valueQuantity") or {}
    return q.get("value") is not None or bool(o.get("valueString")) or bool(concept_text(o.get("valueCodeableConcept")))


def loinc_of(o: dict) -> str | None:
    return next((c.get("code") for c in (o.get("code") or {}).get("coding") or []
                 if (c.get("system") or "").rstrip("/") == LOINC_SYSTEM and c.get("code")), None)


def lab_reading(o: dict, performer: str | None) -> lab.Reading:
    """An Observation (or one of its components) as printed: LOINC code, name, value or written result, and range."""
    name = concept_text(o.get("code") or {})
    quantity = o.get("valueQuantity") or {}
    comparator = quantity.get("comparator") if quantity.get("comparator") in COMPARATORS else None
    unit = None
    if quantity.get("value") is not None:
        value: str | float = float(quantity["value"])
        unit = quantity.get("unit") or quantity.get("code")
        if lab.unit_id(unit) is None and lab.unit_id(quantity.get("code")):
            unit = quantity["code"]
    else:
        value = o.get("valueString") or concept_text(o.get("valueCodeableConcept"))
    ranges = [r for r in o.get("referenceRange") or [] if isinstance(r, dict)]
    first = ranges[0] if ranges else {}
    low, high = ((first.get(end) or {}).get("value") for end in ("low", "high"))
    printed = first.get("text") if low is None and high is None else None
    reading = lab.reading(value=value, unit=unit, code=loinc_of(o), name=name, ref=printed,
                          ref_low=None if low is None else float(low), ref_high=None if high is None else float(high),
                          attrs={"performer": performer})
    if printed and reading.ref_low is None and reading.ref_high is None:
        reading = replace(reading, attrs={**reading.attrs, "range": printed})
    return replace(reading, comparator=comparator) if comparator else reading


def when(o: dict, fallback: int | ZoneInfo) -> tuple[date, int | None, int | None] | None:
    """(local day, UTC microseconds, offset) of when the sample was taken; a date alone has no time. A time in UTC or with no
    offset takes `fallback`: the member's zone, or a fixed offset (Apple's phone's, from the record's receivedDate)."""
    raw = o.get("effectiveDateTime") or (o.get("effectivePeriod") or {}).get("start") or o.get("issued")
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    try:
        if "T" not in raw:
            return date.fromisoformat(raw[:10]), None, None
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    offset = dt.utcoffset()
    if isinstance(fallback, ZoneInfo):
        dt = dt.replace(tzinfo=fallback) if dt.tzinfo is None else dt
        tz = int(dt.astimezone(fallback).utcoffset().total_seconds() // 60) if not offset else int(offset.total_seconds() // 60)
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(minutes=fallback)))
        tz = fallback if offset is None or offset == timedelta(0) else int(offset.total_seconds() // 60)
    t = to_us(dt)
    return local_day(t, tz), t, tz


def _noon(day: date, fallback: int | ZoneInfo) -> tuple[int, int]:
    """A vital sign dated without a time is placed at noon of its day, where no clock change or zone moves it a day."""
    zone = fallback if isinstance(fallback, ZoneInfo) else timezone(timedelta(minutes=fallback))
    dt = datetime(day.year, day.month, day.day, 12, tzinfo=zone)
    return to_us(dt), int(dt.utcoffset().total_seconds() // 60)


def _key(ref: str | None) -> str | None:
    """`Observation/1`, `https://host/fhir/R4/Observation/1/_history/2` and `urn:uuid:…` as one reference key."""
    if not isinstance(ref, str) or not ref:
        return None
    if ref.startswith(("urn:", "#")):
        return ref
    parts = ref.split("?")[0].split("/_history/")[0].rstrip("/").split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else None


def _names_org(ref: str) -> bool:
    """`Organization/1`, a server's full address for one, or Synthea's conditional `Organization?identifier=…`."""
    return ref.split("?")[0].rstrip("/").split("/")[-2:][0] == "Organization" or ref.startswith("Organization?")


def _categories(obs: dict) -> set[str]:
    """R4 lists an Observation's categories; DSTU2, which Apple's older records use, gives one."""
    cats = obs.get("category")
    cats = [cats] if isinstance(cats, dict) else cats if isinstance(cats, list) else []
    return {c.get("code") for cat in cats if isinstance(cat, dict) for c in cat.get("coding") or [] if isinstance(c, dict)}


class Reader:
    """Resources in any order, then `finish`: an Observation can come before the organisation or report that names its issuer."""

    def __init__(self, out: Collector, fallback: int | ZoneInfo = 0):
        self.out = out
        self.fallback = fallback
        self.observations: list[tuple[dict, str | None]] = []
        self.orgs: dict[str, str] = {}
        self.encounters: dict[str, dict] = {}
        self.reported: dict[str, dict] = {}
        self.patients: set[str] = set()
        self.stats: Counter[str] = Counter()

    def add(self, resource: Any, full_url: str | None = None) -> None:
        if not isinstance(resource, dict):
            return
        kind = resource.get("resourceType")
        if kind == "Bundle":
            for entry in resource.get("entry") or []:
                if isinstance(entry, dict):
                    self.add(entry.get("resource"), entry.get("fullUrl"))
            return
        if not isinstance(kind, str):
            return
        rid = resource.get("id")
        # A bundle's `urn:uuid:` reference names the resource's own id once it is split out into a bulk export's lines.
        keys = [k for k in (f"{kind}/{rid}" if rid else None, f"urn:uuid:{rid}" if rid else None, _key(full_url)) if k]
        if kind == "Observation":
            self.observations.append((resource, None))
        elif kind == "Organization" and resource.get("name"):
            self.orgs.update({k: resource["name"] for k in keys})
        elif kind == "Encounter":
            self.encounters.update({k: resource for k in keys})
        elif kind == "DiagnosticReport":
            self._report(resource)
        elif kind == "Patient":
            self.patients.add(str(resource.get("id") or full_url or len(self.patients)))
        if kind not in SUPPORTING and kind != "Observation":
            self.stats["other_entries"] += 1

    def _report(self, report: dict) -> None:
        """A report's results take its issuer; Apple's files carry the results inside the report itself."""
        contained = [c for c in report.get("contained") or [] if isinstance(c, dict) and c.get("resourceType") == "Observation"]
        for c in contained:
            self.observations.append((c, self._org(report.get("performer"), report)))
        for ref in report.get("result") or []:
            if key := _key((ref or {}).get("reference")):
                self.reported[key] = report

    def _org(self, refs, holder: dict | None = None) -> str | None:
        """The first organisation among `refs`, by the name its own resource gives, else the display beside the reference."""
        for r in refs or []:
            if not isinstance(r, dict):
                continue
            ref = r.get("reference") or ""
            if ref.startswith("#") and holder:
                found = next((c for c in holder.get("contained") or [] if isinstance(c, dict) and f"#{c.get('id')}" == ref), None)
                if found and found.get("resourceType") == "Organization" and found.get("name"):
                    return found["name"]
                continue
            key = _key(ref)
            if key in self.orgs:
                return self.orgs[key]
            if (r.get("type") == "Organization" or _names_org(ref)) and r.get("display"):
                return r["display"]
        return None

    def _issuer(self, obs: dict, given: str | None) -> str | None:
        if given:
            return given
        if org := self._org(obs.get("performer"), obs):
            return org
        report = next((self.reported[k] for k in (f"Observation/{obs.get('id')}", f"urn:uuid:{obs.get('id')}") if k in self.reported), None)
        if report and (org := self._org(report.get("performer"), report)):
            return org
        encounter = self.encounters.get(_key((obs.get("encounter") or {}).get("reference")) or "")
        provider = (encounter or {}).get("serviceProvider")
        return self._org([provider], encounter) if isinstance(provider, dict) else None

    def finish(self) -> None:
        if len(self.patients) > 1:
            raise ValueError(MANY_PEOPLE)
        for obs, org in self.observations:
            self.observation(obs, self._issuer(obs, org))

    def observation(self, obs: dict, org: str | None) -> None:
        self.stats["observations"] += 1
        if obs.get("status") in SKIPPED_STATUS:
            self.stats["withdrawn"] += 1
            return
        at = when(obs, self.fallback)
        if at is None:
            self.stats["undated"] += 1
            return
        parts = [obs] if has_value(obs) else [c for c in obs.get("component") or [] if isinstance(c, dict) and has_value(c)]
        if not parts:
            self.stats["no_value"] += 1
            return
        source = f"{SOURCE}.{slug(org)}" if org and slug(org) else SOURCE
        labs_category = LAB_CATEGORY in _categories(obs)
        performer = self._org(obs.get("performer"), obs) or org
        read = False
        for part in parts:
            code = loinc_of(part)
            if not labs_category and code in vitals():
                read |= self.vital(part, vitals()[code], at, source)
            elif labs_category or (code and lab.match(code=code)):
                self.out.lab(at[0], at[1], at[2], lab_reading(part, performer), source)
                self.stats["labs"] += 1
                read = True
        if not read:
            self.stats["unread"] += 1

    def vital(self, part: dict, kind: str, at: tuple[date, int | None, int | None], source: str) -> bool:
        q = part.get("valueQuantity") or {}
        unit = schema.registry().types[kind].unit
        rule = None
        for raw in (UCUM.get(q.get("code") or "", q.get("code")), q.get("unit")):
            try:
                rule = converter(raw, unit) if raw else None
            except ValueError:
                continue
            if rule:
                break
        if rule is None or not isinstance(q.get("value"), (int, float)):
            self.stats["unknown_units"] += 1
            return False
        value = float(q["value"]) * rule[0] + rule[1]
        t, tz = (at[1], at[2]) if at[1] is not None else _noon(at[0], self.fallback)
        self.out.sample(t, tz, kind, value, unit, source)
        self.stats["vitals"] += 1
        return True

    def warnings(self) -> list[str]:
        s = self.stats
        out = []
        if n := s["unread"] + s["unknown_units"]:
            out.append(f"{n:,} {'result' if n == 1 else 'results'} we don’t read yet, like height or a questionnaire’s answers")
        if n := s["other_entries"]:
            out.append(f"{n:,} other {'entry' if n == 1 else 'entries'}, like conditions, medicines and vaccines, that we don’t read yet")
        if n := s["undated"] + s["no_value"]:
            out.append(f"{n:,} {'result' if n == 1 else 'results'} with no date or no value, left out")
        if n := s["unreadable_files"]:
            out.append(f"{n:,} {'file' if n == 1 else 'files'} in the export that couldn’t be read")
        return out


def _documents(name: str, opener) -> Iterator[Any]:
    """Each JSON document in one file: the whole file, or a resource per line of an NDJSON export."""
    with opener() as raw:
        data = raw.read()
    text = data.decode("utf-8-sig")
    if not name.lower().endswith((".ndjson", ".jsonl")):
        try:
            yield json.loads(text)
            return
        except json.JSONDecodeError as e:
            if e.msg != "Extra data":
                raise
    for line in text.splitlines():
        if line.strip():
            yield json.loads(line)


def import_fhir(path: Path | str, *, tz: str | None = None, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                reproductive: bool = False) -> ImportResult:
    """A Bundle, an NDJSON export, or a zip or folder of them; in an Apple Health export only clinical-records/ is read."""
    path = Path(path)
    out = Collector(sink, batch_rows, reproductive)
    reader = Reader(out, ZoneInfo(tz) if tz else 0)
    files = list(members(path))
    apple = any(n.lower().rsplit("/", 1)[-1] == "export.xml" for n, _ in files)
    found = 0
    for name, opener in files:
        lower = name.lower()
        if len(files) > 1 and not lower.endswith(FHIR_FILES):
            continue
        if apple and "clinical-records/" not in lower:
            continue
        try:
            for doc in _documents(name, opener):
                found += isinstance(doc, dict) and isinstance(doc.get("resourceType"), str)
                reader.add(doc)
        except (ValueError, UnicodeDecodeError):
            if len(files) == 1:
                raise ValueError(NOTHING) from None
            reader.stats["unreadable_files"] += 1
    if not found:
        raise ValueError(NOTHING)
    reader.finish()
    return out.result(SOURCE, reader.warnings(), fhir=dict(sorted(reader.stats.items())))


def normalize(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """A FHIR server's resources as the live sync fetched them: Observations, and what they name as their issuer."""
    out = Collector(reproductive=reproductive)
    reader = Reader(out)
    for resource in docs.get("resources", []):
        reader.add(resource)
    reader.finish()
    return out.result(SOURCE, reader.warnings(), fhir=dict(sorted(reader.stats.items())))
