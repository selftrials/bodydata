"""Mirobody (github.com/thetahealth/mirobody), a health record people run on their own computer. Its way out is a file: the
Data page's Export (`mirobody-indicators.csv`) or the whole-record download (`/api/user/data-export`, NDJSON or a JSON page),
both one row per reading in the same columns. A row names its measure by LOINC code, or by Mirobody's own device metric name
when no code fits, so watches, scales and lab reports all arrive through one table.

A device measure becomes the type it means here; a lab report's row goes through `selftrials_core.labs` by LOINC code, as the
FHIR import's do. Genetic data is never kept: a genetic result in the table, a VCF or a genetic FHIR export is counted and
dropped, and the count goes up front in the summary. Journal entries and measures with no type here are skipped and counted.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from selftrials_core import labs as lab
from selftrials_core import reproductive as repro
from selftrials_core import schema

from .apple import FLOW
from .common import Collector, ImportResult, ParquetSink, converter, local_day, members, slug, to_us
from .fhir import UCUM

SOURCE = "mirobody"
LOINC = ("http://loinc.org", "loinc")
DEVICE = "mirobody-device"
MEASUREMENT = "measurement"
LAB_REPORT = "lab-report"
# The columns every Mirobody export writes (collect/query.py RECORD_EXPORT_COLUMNS); a CSV whose header has them is one.
COLUMNS = ("row_id", "kind", "indicator", "name", "code", "system", "time", "date", "value", "unit", "modality")

# A measure at one moment, by LOINC code or by Mirobody's metric name (res/catalog/metrics.tsv).
SAMPLES = {
    "8867-4": "hr", "heartRates": "hr", "112429-6": "hrv.sdnn", "hrvSDNN": "hrv.sdnn", "hrvRMSSD": "hrv.rmssd",
    "59408-5": "spo2", "2708-6": "spo2", "oxygenSaturations": "spo2", "9279-1": "resp_rate", "respiratoryRates": "resp_rate",
    "8310-5": "body_temp", "bodyTemperatures": "body_temp", "61008-9": "skin_temp", "skinTemperature": "skin_temp",
    "wristTemperatures": "skin_temp", "29463-7": "weight", "bodyMasss": "weight", "dailyWeight": "weight",
    "41982-0": "body_fat", "bodyFatPercentages": "body_fat", "8480-6": "bp.systolic", "systolicPressures": "bp.systolic",
    "8462-4": "bp.diastolic", "diastolicPressures": "bp.diastolic", "2339-0": "glucose", "15074-8": "glucose",
    "bloodGlucoses": "glucose", "bloodGlucoseMoles": "glucose", "94122-9": "vo2max", "vo2Maxs": "vo2max",
    "73708-0": "fat_mass", "bodyFatMass": "fat_mass", "73964-9": "muscle_mass", "bodyMuscleMass": "muscle_mass",
    "101685-6": "bone_mass", "bodyBone": "bone_mass", "101684-9": "body_water", "bodyWater": "body_water",
    "91557-9": "lean_mass", "bodyFatFreeWeight": "lean_mass", "reproductiveBasalBodyTemperature": "basal_body_temp",
}
# One value a device gave for a whole day. Sleep stage codes also name a night's segments, which carry a clock time.
DAILY = {
    "41950-7": "steps.total", "dailySteps": "steps.total", "40443-4": "hr.resting", "restingHeartRates": "hr.resting",
    "dailyRestingHeartRates": "hr.resting", "41979-6": "active_energy.total", "dailyCaloriesActive": "active_energy.total",
    "93832-4": "sleep.duration", "dailyTotalSleepTime": "sleep.duration", "93831-6": "sleep.stage.deep.duration",
    "dailyDeepSleep": "sleep.stage.deep.duration", "93829-0": "sleep.stage.rem.duration", "dailyRemSleep": "sleep.stage.rem.duration",
    "93830-8": "sleep.stage.light.duration", "dailyLightSleep": "sleep.stage.light.duration", "103212-7": "sleep.latency",
    "dailySleepLatency": "sleep.latency", "dailySleepEfficiency": "sleep.efficiency", "dailySleepRespiratoryRate": "resp_rate.nightly", "reproductiveMenstruationFlow": "menstrual.flow",
}
# Any time of day is still one figure for the day: a resting heart rate or a period's flow.
DAILY_AT_ANY_TIME = {"hr.resting", "menstrual.flow"}
# Amounts over a window, added up over their local day; a sleep segment counts toward the night it is in.
SUMMED = {
    "55423-8": "steps.total", "steps": "steps.total", "41981-2": "active_energy.total", "activeCalories": "active_energy.total",
    "93832-4": "sleep.duration", "93831-6": "sleep.stage.deep.duration", "93829-0": "sleep.stage.rem.duration",
    "93830-8": "sleep.stage.light.duration", "energyes": "nutrition.energy", "proteins": "nutrition.protein",
    "carbohydrates": "nutrition.carbs", "fats": "nutrition.fat", "fibre": "nutrition.fiber", "sugar": "nutrition.sugar",
    "sodium": "nutrition.sodium", "caffeine": "nutrition.caffeine", "waters": "nutrition.water", "alcohol": "nutrition.alcohol",
}
# Mirobody's sleep metrics start the day at 18:00 (metrics.tsv `window`), so a night belongs to the day you wake up.
NIGHT_STARTS = time(18)
# Units as Mirobody prints them, as converter() names them.
UNITS = {**UCUM, "hours": "h", "hour": "h", "seconds": "s", "°C": "degC", "{#}": "count", "{count}": "count",
         "{steps}": "count", "mL/min/kg": "mL/kg/min"}

# LOINC's genetic variant and genotype codes, for a row whose long name doesn't say so.
GENETIC_CODES = {"21619-2", "69548-6", "48018-6", "81252-9", "48004-6", "48005-3", "69547-8", "53037-8", "51958-7",
                 "84413-4", "82121-5", "47998-0", "92822-6", "93044-6"}
# LOINC writes a genetic test's method and property into its long name; a report prints a genotype, allele or rsID.
GENETIC_WORDS = re.compile(r"genotyp|allele|haplotype|karyotype|chromosom|pharmacogen|gene mutation|gene variant|"
                           r"molecular genetic|\bmolgen\b|\brs\d{3,}\b|\bgene\b", re.IGNORECASE)
GENETIC_MARKERS = {"lab.apoe_genotype"}

NOTHING = ("No Mirobody records were found in this file. In Mirobody, open Data and choose Export, then import the "
           "mirobody-indicators.csv it downloads.")
MANY_FORMATS = (".csv", ".ndjson", ".jsonl", ".json", ".vcf", ".vcf.gz")


def is_genetic(row: dict) -> bool:
    if (row.get("system") or "") in LOINC and (row.get("code") or "").strip() in GENETIC_CODES:
        return True
    words = " ".join(str(row.get(k) or "") for k in ("indicator", "name"))
    return bool(GENETIC_WORDS.search(words))


def _spoken(name: str) -> str:
    """'reproductiveMenstruationFlow' -> 'reproductive menstruation flow', so the category's words can be found in it."""
    return slug(name).replace("_", " ")


def _number(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value == value else None


def _flow(raw: str) -> float | None:
    """Apple's flow words as Mirobody keeps them ('HKCategoryValueMenstrualFlowMedium'), or the bare word."""
    word = raw.removeprefix("HKCategoryValueMenstrualFlow").removeprefix("HKCategoryValueVaginalBleeding")
    return FLOW.get(word[:1].upper() + word[1:].lower() if word else word)


class Reader:
    def __init__(self, out: Collector, zone: ZoneInfo | None):
        self.out = out
        self.zone = zone or ZoneInfo("UTC")
        self.stats: Counter[str] = Counter()
        self.daily: dict[tuple[str, date], tuple[bool, float]] = {}
        self.summed: dict[tuple[str, date], float] = {}
        self.cut_short = False

    def when(self, row: dict) -> tuple[date, int | None, int | None] | None:
        """(local day, UTC microseconds, offset) of the reading; a day-long figure has no clock time."""
        raw = str(row.get("time") or row.get("date") or "").strip()
        try:
            if len(raw) == 10:
                return date.fromisoformat(raw), None, None
            moment = datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=self.zone)
        except ValueError:
            return None
        tz = int(moment.utcoffset().total_seconds() // 60)
        t = to_us(moment)
        return local_day(t, tz), t, tz

    def value(self, row: dict, kind: str) -> float | None:
        """The row's value in the type's own unit: as shown, else Mirobody's canonical pair."""
        canonical = schema.registry().types[kind].unit
        for value, unit in ((row.get("value"), row.get("unit")), (row.get("value_canonical"), row.get("unit_canonical"))):
            number, unit = _number(value), str(unit or "").strip()
            if number is None:
                continue
            for name in (UNITS.get(unit, unit), unit):
                try:
                    scale, offset = converter(name, canonical)
                except ValueError:
                    continue
                return number * scale + offset
        return None

    def add(self, row: Any) -> None:
        if not isinstance(row, dict):
            return
        self.stats["rows"] += 1
        if is_genetic(row):
            self.stats["genetic"] += 1
            return
        if (row.get("kind") or MEASUREMENT) != MEASUREMENT:
            self.stats["journal"] += 1
            return
        at = self.when(row)
        if at is None or str(row.get("value") or "").strip() == "":
            self.stats["empty"] += 1
            return
        code = str(row.get("code") or "").strip()
        key = code if (row.get("system") or "") in (*LOINC, DEVICE) and code else str(row.get("name") or "").strip()
        if row.get("modality") == LAB_REPORT:
            return self.lab(row, at, code if (row.get("system") or "") in LOINC else None)
        if (kind := DAILY.get(key)) and (at[1] is None or kind in DAILY_AT_ANY_TIME):
            return self.day(row, kind, at[0])
        if kind := SUMMED.get(key):
            return self.window(row, kind, at)
        if kind := SAMPLES.get(key):
            return self.sample(row, kind, at)
        if (row.get("system") or "") in LOINC and lab.match(code=code):
            return self.lab(row, at, code)
        self.skip(key)

    def skip(self, key: str) -> None:
        if not self.out.reproductive and repro.is_text(_spoken(key)):
            self.out.withhold(1)
        else:
            self.stats["unread"] += 1

    def lab(self, row: dict, at: tuple[date, int | None, int | None], code: str | None) -> None:
        name = str(row.get("name") or row.get("indicator") or "").strip() or None
        reading = lab.reading(value=str(row.get("value")), unit=str(row.get("unit") or "") or None, code=code, name=name,
                              ref=str(row.get("ref") or "") or None)
        if reading.type in GENETIC_MARKERS:
            self.stats["genetic"] += 1
            return
        if self.out.withholds_lab(reading):
            return self.out.withhold(1)
        self.out.lab(*at, reading, SOURCE)
        self.stats["labs"] += 1

    def day(self, row: dict, kind: str, day: date) -> None:
        value = _flow(str(row.get("value") or "")) if kind == "menstrual.flow" else self.value(row, kind)
        if value is None:
            self.stats["unread"] += 1
            return
        # Two devices can report one day: the one Mirobody chose for the day wins, else the first the file lists.
        chosen = str(row.get("provenance") or "").startswith("elected")
        held = self.daily.get((kind, day))
        if held is None or (chosen and not held[0]):
            self.daily[(kind, day)] = (chosen, value)

    def window(self, row: dict, kind: str, at: tuple[date, int | None, int | None]) -> None:
        value = self.value(row, kind)
        if value is None:
            self.stats["unread"] += 1
            return
        day = at[0]
        if kind.startswith("sleep.") and at[1] is not None:
            local = datetime.fromtimestamp(at[1] / 1e6, timezone(timedelta(minutes=at[2] or 0)))
            day += timedelta(days=1) if local.time() >= NIGHT_STARTS else timedelta(0)
        self.summed[(kind, day)] = self.summed.get((kind, day), 0.0) + value

    def sample(self, row: dict, kind: str, at: tuple[date, int | None, int | None]) -> None:
        value = self.value(row, kind)
        if value is None:
            self.stats["unread"] += 1
            return
        day, t, tz = at
        if t is None:
            noon = datetime.combine(day, time(12), tzinfo=self.zone)
            t, tz = to_us(noon), int(noon.utcoffset().total_seconds() // 60)
        self.out.sample(t, tz, kind, value, schema.registry().types[kind].unit, SOURCE)
        self.stats["samples"] += self.out.reproductive or not repro.is_type(kind)

    def finish(self) -> None:
        """Day figures, then the summed windows on days no device gave a figure for."""
        days = {key: value for key, (_, value) in self.daily.items()}
        for key, value in self.summed.items():
            days.setdefault(key, value)
        for (kind, day), value in sorted(days.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            self.out.daily(day, kind, round(value, 6), schema.registry().types[kind].unit, SOURCE)
            self.stats["days"] += self.out.reproductive or not repro.is_type(kind)

    def warnings(self) -> list[str]:
        s, out = self.stats, []
        if n := s["unread"]:
            out.append(f"{n:,} {'reading' if n == 1 else 'readings'} we don’t read yet, like sleep apnea counts or stress levels")
        if n := s["journal"]:
            out.append(f"{n:,} journal {'entry' if n == 1 else 'entries'}, like symptoms and notes, that we don’t read yet")
        if n := s["empty"]:
            out.append(f"{n:,} {'reading' if n == 1 else 'readings'} with no date or no value, left out")
        if n := s["unreadable_files"]:
            out.append(f"{n:,} {'file' if n == 1 else 'files'} in the zip that couldn’t be read")
        if self.cut_short:
            out.append("Mirobody says this download stopped before the end, so some of your record may be missing. "
                       "Download it again and import that.")
        return out


def _csv_rows(raw: str) -> Iterator[dict]:
    reader = csv.DictReader(io.StringIO(raw))
    if not set(COLUMNS) <= set(reader.fieldnames or []):
        raise ValueError(NOTHING)
    yield from reader


def _vcf_records(raw: str) -> int:
    return sum(1 for line in raw.splitlines() if line.strip() and not line.startswith("#"))


def _genetic_observation(r: dict) -> bool:
    codes = {c.get("code") for c in (r.get("code") or {}).get("coding") or [] if isinstance(c, dict)}
    return bool(codes & GENETIC_CODES) or bool(GENETIC_WORDS.search(json.dumps(r.get("code") or {})))


def _bundle_genetic(bundle: dict) -> int:
    """A genetic export's Observations; any other FHIR file belongs to the Health records (FHIR) import."""
    entries = [e.get("resource") for e in bundle.get("entry") or [] if isinstance(e, dict)]
    observations = [r for r in entries if isinstance(r, dict) and r.get("resourceType") == "Observation"]
    genetic = [r for r in observations if _genetic_observation(r)]
    if len(genetic) < len(observations):
        raise ValueError("This is a FHIR health record, not a Mirobody export. Import it as Health records (FHIR) instead.")
    return len(genetic)


def _json_rows(reader: Reader, doc: Any) -> Iterable[Any]:
    """A JSON page of the data export, the indicator export's JSON, or a genetic FHIR export, each in Mirobody's envelope."""
    data = doc.get("data") if isinstance(doc, dict) and "data" in doc and "code" in doc else doc
    if not isinstance(data, dict):
        raise ValueError(NOTHING)
    if isinstance(data.get("bundle"), dict) or data.get("resourceType") == "Bundle":
        variants = _bundle_genetic(data.get("bundle") or data)
        reader.stats["genetic"] += variants
        return [None] * variants
    if isinstance(data.get("rows"), list):
        reader.cut_short |= bool(data.get("truncated"))
        columns = data.get("columns") or COLUMNS
        return [r if isinstance(r, dict) else dict(zip(columns, r)) for r in data["rows"]]
    records = (data.get("data") or {}).get("health_records")
    if isinstance(records, list):
        reader.cut_short |= any(m.get("truncated") for m in data.get("manifest") or [] if isinstance(m, dict))
        return records
    raise ValueError(NOTHING)


def _ndjson_rows(reader: Reader, raw: str) -> Iterator[Any]:
    """The streamed export: a header, a line per row, and a footer whose `complete` is the only proof it finished."""
    footer = None
    for line in raw.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            continue
        if item.get("type") == "row":
            yield item.get("data")
        elif item.get("type") == "footer":
            footer = item
    reader.cut_short |= footer is None or footer.get("complete") is not True


def read_file(reader: Reader, name: str, raw: str) -> int:
    """Feeds one file's records to `reader`; how many it held."""
    lower = name.lower()
    if raw.lstrip().startswith("##fileformat=VCF") or lower.endswith(".vcf"):
        variants = _vcf_records(raw)
        reader.stats["genetic"] += variants
        return variants
    if lower.endswith((".ndjson", ".jsonl")) or raw.lstrip().startswith('{"type":"header"'):
        rows: Iterable[Any] = _ndjson_rows(reader, raw)
    elif lower.endswith(".json") or raw.lstrip().startswith("{"):
        rows = _json_rows(reader, json.loads(raw))
    else:
        rows = _csv_rows(raw)
    found = 0
    for row in rows:
        if row is not None:
            reader.add(row)
        found += 1
    return found


def import_mirobody(path: Path | str, *, tz: str | None = None, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                    reproductive: bool = False) -> ImportResult:
    """A Mirobody export file, or a zip or folder of them; `tz` is the member's zone, for Mirobody's local times."""
    out = Collector(sink, batch_rows, reproductive)
    reader = Reader(out, ZoneInfo(tz) if tz else None)
    files = [(n, o) for n, o in members(Path(path)) if n.lower().endswith(MANY_FORMATS)] or list(members(Path(path)))
    found = 0
    for name, opener in files:
        try:
            with opener() as f:
                found += read_file(reader, name, f.read().decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as e:
            if len(files) == 1:
                raise ValueError(str(e) if str(e).startswith("This") else NOTHING) from None
            reader.stats["unreadable_files"] += 1
    if not found:
        raise ValueError(NOTHING)
    reader.finish()
    return out.result(SOURCE, reader.warnings(), genetic=reader.stats["genetic"], mirobody=dict(sorted(reader.stats.items())))
