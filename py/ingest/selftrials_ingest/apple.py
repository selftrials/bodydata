"""Apple Health `export.zip` / `export.xml`: one streaming pass, never the whole tree in memory."""

from __future__ import annotations

import io
import json
import posixpath
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from typing import IO

from lxml import etree

from selftrials_core import reproductive as repro
from selftrials_core import schema

from . import fhir
from .common import (
    EPOCH_ORDINAL, US, Collector, ImportResult, ParquetSink, converter, day_from_epoch, epoch_day, slug, to_us, top_counts,
)

HK = "HKQuantityTypeIdentifier"
QUANTITY = {
    f"{HK}HeartRate": "hr",
    f"{HK}HeartRateVariabilitySDNN": "hrv.sdnn",
    f"{HK}OxygenSaturation": "spo2",
    f"{HK}RespiratoryRate": "resp_rate",
    f"{HK}VO2Max": "vo2max",
    f"{HK}BodyMass": "weight",
    f"{HK}BodyFatPercentage": "body_fat",
    f"{HK}BloodPressureSystolic": "bp.systolic",
    f"{HK}BloodPressureDiastolic": "bp.diastolic",
    f"{HK}BodyTemperature": "body_temp",
    f"{HK}AppleSleepingWristTemperature": "skin_temp",
    f"{HK}BloodGlucose": "glucose",
    f"{HK}StepCount": "steps",
    f"{HK}ActiveEnergyBurned": "active_energy",
    f"{HK}DistanceWalkingRunning": "distance",
    f"{HK}RestingHeartRate": "hr.resting",
    f"{HK}LeanBodyMass": "lean_mass",
    f"{HK}DietaryEnergyConsumed": "nutrition.energy",
    f"{HK}DietaryProtein": "nutrition.protein",
    f"{HK}DietaryCarbohydrates": "nutrition.carbs",
    f"{HK}DietaryFatTotal": "nutrition.fat",
    f"{HK}DietaryFiber": "nutrition.fiber",
    f"{HK}DietarySugar": "nutrition.sugar",
    f"{HK}DietarySodium": "nutrition.sodium",
    f"{HK}DietaryCaffeine": "nutrition.caffeine",
    f"{HK}DietaryWater": "nutrition.water",
}
DAILY_TOTALS = {"steps": "steps.total", "active_energy": "active_energy.total"}
# Collected only when the member has turned it on; any identifier on the shared list without a registry type becomes a tag.
REPRODUCTIVE_TYPES = {"HKCategoryTypeIdentifierMenstrualFlow": "menstrual.flow", f"{HK}BasalBodyTemperature": "basal_body_temp"}
REPRODUCTIVE = {hk: REPRODUCTIVE_TYPES.get(hk) for hk in sorted(repro.apple())}
FLOW = {"None": 0.0, "Unspecified": 1.0, "Light": 1.0, "Medium": 2.0, "Heavy": 3.0}
SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
MINDFUL = "HKCategoryTypeIdentifierMindfulSession"
SLEEP_VALUES = {
    "HKCategoryValueSleepAnalysisInBed": "in_bed",
    "HKCategoryValueSleepAnalysisAsleep": "asleep",
    "HKCategoryValueSleepAnalysisAsleepUnspecified": "asleep",
    "HKCategoryValueSleepAnalysisAsleepCore": "light",
    "HKCategoryValueSleepAnalysisAsleepDeep": "deep",
    "HKCategoryValueSleepAnalysisAsleepREM": "rem",
    "HKCategoryValueSleepAnalysisAwake": "awake",
}
STAGED = ("light", "deep", "rem")
ASLEEP = ("asleep", *STAGED)
SESSION_GAP_US = 90 * 60 * US
TOP_LEVEL = ("Record", "Workout", "Correlation", "ActivitySummary", "ClinicalRecord")
LAB_RECORD = "lab_result"
# Only these header lines of an ECG file are read: the Name and Date of Birth lines above them are never parsed.
ECG_FIELDS = ("Recorded Date", "Classification", "Symptoms", "Device", "Sample Rate")
ECG_SAMPLE = re.compile(r"-?[0-9]+(?:[.,][0-9]+)?")
# A beat's time is a local clock reading on the record's date ("7:31:01.23 AM"); its words differ by locale, so the
# hour is placed by nearness to the record's start rather than by its AM/PM marker.
BEAT_CLOCK = re.compile(r"\s*([0-9]{1,2})[:.]([0-9]{2})[:.]([0-9]{2})(?:[.,]([0-9]{1,6}))?")
BEAT_REACH_US = 10 * 60 * US
DAY_US = 86_400 * US
# Times are written to a hundredth of a second, so an interval from two of them is off by up to 10 ms.
BEAT_TICK_MS = 10.0


def import_apple(path: Path | str, *, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                 progress: Callable[[int, int], None] | None = None, reproductive: bool = False,
                 labs: bool = False) -> ImportResult:
    """`progress(read, total)` reports uncompressed export.xml bytes consumed, ending at (total, total). Lab results
    from Health Records are read only with `labs`; every other kind of clinical record is only counted."""
    out = Collector(sink, batch_rows, reproductive)
    parser = _AppleExport(out, labs)
    with ExitStack() as stack:
        export = stack.enter_context(_Export(Path(path)))
        raw, total = export.xml()
        stream = _Counting(stack.enter_context(raw), total, progress) if progress else stack.enter_context(raw)
        context = etree.iterparse(
            _SkipDoctype(stream), events=("end",), tag=TOP_LEVEL,
            recover=True, resolve_entities=False, no_network=True,
        )
        for _, elem in context:
            parent = elem.getparent()
            if parent is None or parent.tag != "HealthData":
                continue  # a Correlation's children also appear as top-level Records
            parser.handle(elem)
            elem.clear(keep_tail=False)
            while elem.getprevious() is not None:
                del parent[0]
        parser.parse_errors = len(context.error_log)
        for name in export.files("electrocardiograms"):
            if name.lower().endswith(".csv"):
                with export.open(name) as f:
                    parser.ecg(f)
        parser.read_labs(export)
    return parser.finish()


class _Export:
    """export.xml and the folders beside it (electrocardiograms/, clinical-records/), in the zip or next to the file."""

    def __init__(self, path: Path):
        self.path = path
        self.zip = zipfile.ZipFile(path) if zipfile.is_zipfile(path) else None
        self.info = None
        if self.zip is not None:
            infos = self.zip.infolist()
            xmls = [i for i in infos if i.filename.lower().endswith(".xml") and "cda" not in i.filename.lower()]
            named = [i for i in xmls if Path(i.filename).name.lower() == "export.xml"]
            if not (named or xmls):
                raise ValueError("The file has no export.xml: is it an Apple Health export?")
            self.info = (named or sorted(xmls, key=lambda i: -i.file_size))[0]
            self.root = posixpath.dirname(self.info.filename)
            self.names = {i.filename for i in infos if not i.is_dir()}

    def xml(self) -> tuple[IO[bytes], int]:
        """The export.xml stream and its uncompressed size."""
        if self.zip is None:
            return self.path.open("rb"), self.path.stat().st_size
        return self.zip.open(self.info), self.info.file_size

    def _member(self, relative: str) -> str | Path | None:
        """A path the export names, inside the export's own folder or nowhere."""
        rel = posixpath.normpath(relative.lstrip("/"))
        if rel.startswith("..") or rel == ".":
            return None
        if self.zip is not None:
            name = posixpath.join(self.root, rel) if self.root else rel
            return name if name in self.names else None
        base = self.path.parent.resolve()
        found = (base / rel).resolve()
        return found if found.is_relative_to(base) and found.is_file() else None

    def files(self, folder: str) -> list[str]:
        if self.zip is not None:
            prefix = posixpath.join(self.root, folder, "") if self.root else f"{folder}/"
            return sorted(n[len(self.root) + 1 if self.root else 0:] for n in self.names if n.startswith(prefix))
        found = self.path.parent / folder
        return sorted(f"{folder}/{f.name}" for f in found.iterdir() if f.is_file()) if found.is_dir() else []

    def open(self, relative: str) -> IO[bytes] | None:
        member = self._member(relative)
        if member is None:
            return None
        return self.zip.open(member) if isinstance(member, str) else member.open("rb")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.zip is not None:
            self.zip.close()


class _Counting:
    """Reports bytes read every 8 MB and once more at the end of the stream."""

    STEP = 8 << 20

    def __init__(self, raw: IO[bytes], total: int, report: Callable[[int, int], None]):
        self.raw, self.total, self.report = raw, total, report
        self.done = self.next = 0
        self.finished = False

    def read(self, n: int = -1) -> bytes:
        data = self.raw.read(n)
        self.done += len(data)
        if not data and not self.finished:
            self.finished = True
            self.report(self.done, max(self.total, self.done))
        elif self.done >= self.next:
            self.next = self.done + self.STEP
            self.report(self.done, max(self.total, self.done))
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.raw.close()


class _SkipDoctype:
    """Drops the internal DTD before parsing: iOS 16 exports ship a malformed one, and nothing in it is used."""

    def __init__(self, raw: IO[bytes]):
        self.raw = raw
        head = b""
        while b"<HealthData" not in head and len(head) < (1 << 22):
            chunk = raw.read(1 << 16)
            if not chunk:
                break
            head += chunk
        root = head.find(b"<HealthData")
        start = head.find(b"<!DOCTYPE", 0, root if root >= 0 else len(head))
        end = head.rfind(b"]>", start, root) if start >= 0 and root >= 0 else -1
        self.pending = head[:start] + head[end + 2:] if end >= 0 else head

    def read(self, n: int = -1) -> bytes:
        if self.pending:
            if n is None or n < 0 or n >= len(self.pending):
                out, self.pending = self.pending, b""
            else:
                out, self.pending = self.pending[:n], self.pending[n:]
            return out
        return self.raw.read(n)


class _AppleExport:
    def __init__(self, out: Collector, labs: bool = False):
        self.out = out
        self.labs = labs
        self.clinical: Counter[str] = Counter()
        self.lab_files: list[tuple[str | None, str | None, str | None]] = []
        self.lab_stats: Counter[str] = Counter()
        self.ecgs: Counter[str] = Counter()
        self.beats: Counter[str] = Counter()
        self.types = schema.registry().types
        self._days: dict[str, int] = {}
        self._sources: dict[str, str] = {}
        self._devices: dict[tuple[str | None, str | None], str | None] = {}
        self._units: dict[tuple[str, str], tuple[float, float]] = {}
        self.totals: dict[tuple[str, str, int], float] = defaultdict(float)
        self.resting: dict[tuple[str, int], list[float]] = defaultdict(list)
        self.sleep: dict[str, list[tuple[int, int, int, str, str | None]]] = defaultdict(list)
        self.flow: dict[tuple[str, int], float] = {}
        self.skipped: Counter[str] = Counter()
        self.ignored: Counter[str] = Counter()
        self.routes = 0
        self.bad = 0
        self.in_bed_only = 0
        self.parse_errors = 0

    def handle(self, elem) -> None:
        try:
            if elem.tag == "Record":
                self.record(elem)
            elif elem.tag == "Workout":
                self.workout(elem)
            elif elem.tag == "ClinicalRecord":
                self.clinical_record(elem)
            else:
                self.ignored[elem.tag] += 1
        except (ValueError, TypeError, KeyError):
            self.bad += 1

    def record(self, elem) -> None:
        hk = elem.get("type")
        if hk in REPRODUCTIVE:
            return self.reproductive(elem, hk) if self.out.reproductive else self.out.withhold(1)
        kind = QUANTITY.get(hk)
        start_s = elem.get("startDate")
        end_s = elem.get("endDate") or start_s
        start, tz = self.ts(start_s)
        end = start if end_s == start_s else self.ts(end_s)[0]
        source = self.source(elem.get("sourceName"))
        if kind is not None:
            unit = self.types[kind].unit
            scale, offset = self.unit(hk, elem.get("unit") or unit, unit)
            value = float(elem.get("value")) * scale + offset
            shape = self.types[kind].shape
            if shape == "sample":
                device = self.device(elem.get("device"), elem.get("sourceVersion"))
                self.out.sample(start, tz, kind, value, unit, source, device)
                if kind == "hrv.sdnn":
                    self.beat_intervals(elem, start, tz, source, device)
            elif shape == "interval":
                self.out.interval(start, end, tz, kind, value, unit, source, self.device(elem.get("device"), elem.get("sourceVersion")))
                if kind in DAILY_TOTALS:
                    self.totals[(source, DAILY_TOTALS[kind], epoch_day(start, tz))] += value
            elif kind == "hr.resting":
                self.resting[(source, epoch_day(start, tz))].append(value)
            else:
                self.totals[(source, kind, epoch_day(start, tz))] += value
        elif hk == SLEEP:
            stage = SLEEP_VALUES[elem.get("value")]
            device = self.device(elem.get("device"), elem.get("sourceVersion"))
            self.sleep[source].append((start, end, tz, stage, device))
            if stage not in ("asleep", "in_bed"):
                self.out.interval(start, end, tz, f"sleep.stage.{stage}", None, "s", source, device)
        elif hk == MINDFUL:
            self.out.interval(start, end, tz, "mindful", None, "s", source, self.device(elem.get("device"), elem.get("sourceVersion")))
        else:
            self.skipped[hk] += 1

    def beat_intervals(self, elem, start: int, tz: int, source: str, device: str | None) -> None:
        """One `hr.beat_interval` per pair of successive beats in a reading, from the beats' times, kept only where it
        agrees with the whole-number rate Apple wrote for the later beat: a pair that disagrees has a beat missing."""
        prev = None
        local_start = start + tz * 60 * US
        for beat in elem.iterfind("HeartRateVariabilityMetadataList/InstantaneousBeatsPerMinute"):
            t = _beat_time(beat.get("time") or "", local_start)
            try:
                bpm = float(beat.get("bpm") or "nan")
            except ValueError:
                bpm = float("nan")
            if t is None or not bpm > 0:
                self.beats["unreadable"] += 1
                prev = None
                continue
            t -= tz * 60 * US
            if prev is not None:
                ms = (t - prev) / 1000
                if ms > BEAT_TICK_MS and 60_000 / (ms + BEAT_TICK_MS) - 0.5 <= bpm <= 60_000 / (ms - BEAT_TICK_MS) + 0.5:
                    self.out.sample(t, tz, "hr.beat_interval", ms, "ms", source, device)
                    self.beats["intervals"] += 1
                else:
                    self.beats["disagree"] += 1
            prev = t

    def reproductive(self, elem, hk: str) -> None:
        start, tz = self.ts(elem.get("startDate"))
        source = self.source(elem.get("sourceName"))
        kind = REPRODUCTIVE[hk]
        if kind == "menstrual.flow":
            key = (source, epoch_day(start, tz))
            # iOS 18 deprecated HKCategoryValueMenstrualFlow for HKCategoryValueVaginalBleeding, with the same cases.
            value = (elem.get("value") or "").removeprefix("HKCategoryValueMenstrualFlow").removeprefix("HKCategoryValueVaginalBleeding")
            self.flow[key] = max(self.flow.get(key, 0.0), FLOW[value])
        elif kind:
            unit = self.types[kind].unit
            scale, offset = self.unit(hk, elem.get("unit") or unit, unit)
            value = float(elem.get("value")) * scale + offset
            self.out.sample(start, tz, kind, value, unit, source, self.device(elem.get("device"), elem.get("sourceVersion")))
        else:
            tag = repro.apple_tag(hk)
            self.out.annotation(day_from_epoch(epoch_day(start, tz)), start, tz, tag, _reading(elem, tag), None, source)

    def workout(self, elem) -> None:
        start, tz = self.ts(elem.get("startDate"))
        end = self.ts(elem.get("endDate"))[0]
        attrs: dict = {"sport": slug(elem.get("workoutActivityType").removeprefix("HKWorkoutActivityType"))}
        if elem.get("totalDistance"):
            attrs["distance_m"] = self.amount(elem.get("totalDistance"), elem.get("totalDistanceUnit"), "m")
        if elem.get("totalEnergyBurned"):
            attrs["kcal"] = self.amount(elem.get("totalEnergyBurned"), elem.get("totalEnergyBurnedUnit"), "kcal")
        for child in elem:
            if child.tag == "WorkoutStatistics":
                stat = child.get("type", "")
                if stat == f"{HK}ActiveEnergyBurned":
                    attrs["kcal"] = self.amount(child.get("sum"), child.get("unit"), "kcal")
                elif stat.startswith(f"{HK}Distance"):
                    attrs["distance_m"] = self.amount(child.get("sum"), child.get("unit"), "m")
                elif stat == f"{HK}HeartRate":
                    attrs["hr_avg"] = float(child.get("average")) if child.get("average") else None
                    attrs["hr_max"] = float(child.get("maximum")) if child.get("maximum") else None
            elif child.tag == "MetadataEntry":
                key, value = child.get("key"), child.get("value", "")
                if key == "HKIndoorWorkout":
                    attrs["indoor"] = value == "1"
                elif key == "HKElevationAscended" and " " in value:
                    amount, unit = value.split(" ", 1)
                    attrs["ascent_m"] = self.amount(amount, unit, "m")
            elif child.tag == "WorkoutRoute":
                self.routes += 1
        duration = elem.get("duration")
        value = self.amount(duration, elem.get("durationUnit") or "min", "s") if duration else (end - start) / US
        source = self.source(elem.get("sourceName"))
        self.out.interval(start, end, tz, "workout", value, "s", source, self.device(elem.get("device"), elem.get("sourceVersion")), attrs)

    def clinical_record(self, elem) -> None:
        kind = slug(elem.get("type", "").removeprefix("HKClinicalTypeIdentifier").removesuffix("Record")) or "unknown"
        self.clinical[kind] += 1
        if kind == LAB_RECORD and self.labs:
            self.lab_files.append((elem.get("resourceFilePath"), elem.get("sourceName"), elem.get("receivedDate")))

    def read_labs(self, export: _Export) -> None:
        """Each lab result's FHIR file (DSTU2 or R4), named by its ClinicalRecord; the institution is the stream."""
        for path, institution, received in self.lab_files:
            raw = export.open(path) if path else None
            if raw is None:
                self.lab_stats["missing_files"] += 1
                continue
            try:
                with raw:
                    resource = json.load(raw)
            except ValueError:
                self.lab_stats["unreadable_files"] += 1
                continue
            source = self.source(institution, institution=True)
            try:
                received_tz = self.ts(received)[1] if received else 0
            except ValueError:
                received_tz = 0
            for obs in self._observations(resource):
                self.lab_observation(obs, source, received_tz)

    def _observations(self, resource) -> Iterator[dict]:
        kind = resource.get("resourceType") if isinstance(resource, dict) else None
        if kind == "Observation":
            yield resource
        elif kind == "DiagnosticReport":
            contained = [c for c in resource.get("contained") or [] if c.get("resourceType") == "Observation"]
            if not contained:
                self.lab_stats["reports_skipped"] += 1
            yield from contained
        else:
            self.lab_stats["other_resources"] += 1

    def lab_observation(self, obs: dict, source: str, received_tz: int) -> None:
        if obs.get("status") in fhir.SKIPPED_STATUS:
            self.lab_stats["withdrawn"] += 1
            return
        when = fhir.when(obs, received_tz)
        if when is None:
            self.lab_stats["undated"] += 1
            return
        performer = next((p.get("display") for p in obs.get("performer") or [] if isinstance(p, dict) and p.get("display")), None)
        parts = [obs] if fhir.has_value(obs) else [c for c in obs.get("component") or [] if fhir.has_value(c)]
        if not parts:
            self.lab_stats["grouping" if obs.get("hasMember") or obs.get("related") else "no_value"] += 1
            return
        for part in parts:
            reading = fhir.lab_reading(part, performer)
            self.out.lab(when[0], when[1], when[2], reading, source)
            self.lab_stats["read"] += 1

    def ecg(self, raw: IO[bytes]) -> None:
        """One `ecg.recording` per file: its length from the sample count, never the waveform itself."""
        fields: dict[str, str] = {}
        samples = 0
        for line in io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace"):
            line = line.strip()
            key = line.split(",", 1)[0]
            if key in ECG_FIELDS:
                value = line.split(",", 1)[1] if "," in line else ""
                fields[key] = value.strip().strip('"').strip()
            elif ECG_SAMPLE.fullmatch(line):
                samples += 1
        try:
            start, tz = self.ts(fields["Recorded Date"])
            rate = float(fields["Sample Rate"].split()[0])
        except (KeyError, ValueError, IndexError):
            self.ecgs["unreadable"] += 1
            return
        if rate <= 0 or not samples:
            self.ecgs["unreadable"] += 1
            return
        seconds = samples / rate
        attrs = {"classification": slug(fields.get("Classification") or "") or None, "sample_rate": rate,
                 "symptoms": fields.get("Symptoms") or None, "device": fields.get("Device") or None}
        self.out.interval(start, start + round(seconds * US), tz, "ecg.recording", seconds, "s", "apple.apple_watch", None, attrs)
        self.ecgs["read"] += 1

    def finish(self) -> ImportResult:
        for (source, kind, day), total in sorted(self.totals.items()):
            self.out.daily(day_from_epoch(day), kind, total, self.types[kind].unit, source)
        for (source, day), level in sorted(self.flow.items()):
            self.out.daily(day_from_epoch(day), "menstrual.flow", level, "level", source)
        for (source, day), values in sorted(self.resting.items()):
            self.out.daily(day_from_epoch(day), "hr.resting", sum(values) / len(values), "bpm", source)
        for source, records in sorted(self.sleep.items()):
            self._sleep_sessions(source, sorted(records))
        warnings = []
        if self.skipped:
            warnings.append(f"skipped {sum(self.skipped.values()):,} records of {len(self.skipped)} unmapped types "
                            f"({top_counts(self.skipped)})")
        if self.routes:
            warnings.append(f"did not import {self.routes:,} workout routes: GPS stays out of "
                            "the record for now")
        if self.bad:
            warnings.append(f"skipped {self.bad:,} records with unreadable dates, values or units")
        if self.parse_errors:
            warnings.append(f"the XML parser recovered from {self.parse_errors:,} malformed spots")
        if self.lab_stats["missing_files"]:
            warnings.append(f"found {self.lab_stats['missing_files']:,} lab results listed without their files: "
                            "import the whole export.zip to read them")
        if self.ecgs["unreadable"]:
            warnings.append(f"skipped {self.ecgs['unreadable']:,} ECG files that could not be read")
        if self.beats["disagree"] > 0.2 * (self.beats["intervals"] + self.beats["disagree"]):
            warnings.append(f"left out {self.beats['disagree']:,} of {self.beats['intervals'] + self.beats['disagree']:,} beat "
                            "intervals whose times disagree with the rate Apple wrote beside them")
        if self.beats["unreadable"]:
            warnings.append(f"skipped {self.beats['unreadable']:,} heartbeats with unreadable times or rates")
        return self.out.result(
            "apple", warnings, skipped_types=dict(self.skipped), workout_routes_skipped=self.routes,
            bad_records=self.bad, parse_errors=self.parse_errors, sleep_in_bed_only_sessions=self.in_bed_only,
            ignored_elements=dict(self.ignored), clinical_records=dict(sorted(self.clinical.items())),
            labs={"collected": self.labs, **dict(sorted(self.lab_stats.items()))}, ecg=dict(self.ecgs),
            beats=dict(self.beats),
        )

    def _sleep_sessions(self, source: str, records: list[tuple[int, int, int, str, str | None]]) -> None:
        sessions: list[list] = []
        for rec in records:
            if sessions and rec[0] - sessions[-1][-1] <= SESSION_GAP_US:
                sessions[-1][0].append(rec)
                sessions[-1][-1] = max(sessions[-1][-1], rec[1])
            else:
                sessions.append([[rec], rec[1]])
        nights: dict[int, list[tuple[float, dict[str, float]]]] = defaultdict(list)
        for recs, end in sessions:
            seconds = {stage: _union_s([(r[0], r[1]) for r in recs if r[3] == stage]) for stage in SLEEP_VALUES.values()}
            asleep = _union_s([(r[0], r[1]) for r in recs if r[3] in ASLEEP])
            if asleep == 0:
                self.in_bed_only += 1
                continue
            last = max(recs, key=lambda r: r[1])
            attrs = {"asleep_s": asleep, "awake_s": seconds["awake"] or None, "in_bed_s": seconds["in_bed"] or None}
            self.out.interval(recs[0][0], end, last[2], "sleep.session", None, "s", source, last[4], attrs)
            staged = any(seconds[s] for s in STAGED)
            nights[epoch_day(end, last[2])].append((asleep, seconds if staged else {}))
        for day, candidates in sorted(nights.items()):
            asleep, seconds = max(candidates, key=lambda c: c[0])
            self.out.daily(day_from_epoch(day), "sleep.duration", asleep / 60, "min", source)
            for stage, secs in seconds.items():
                if stage in STAGED:
                    self.out.daily(day_from_epoch(day), f"sleep.stage.{stage}.duration", secs / 60, "min", source)

    def ts(self, text: str) -> tuple[int, int]:
        """'2026-01-05 07:30:00 -0500' as (UTC microseconds, offset minutes), sliced rather than strptime'd."""
        if len(text) != 25:
            dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
            return to_us(dt), int(dt.utcoffset().total_seconds() // 60)
        base = self._days.get(text[:10])
        if base is None:
            day = date(int(text[:4]), int(text[5:7]), int(text[8:10]))
            base = self._days[text[:10]] = (day.toordinal() - EPOCH_ORDINAL) * 86400
        off = int(text[21:23]) * 60 + int(text[23:25])
        if text[20] == "-":
            off = -off
        return (base + int(text[11:13]) * 3600 + int(text[14:16]) * 60 + int(text[17:19]) - off * 60) * US, off

    def source(self, name: str | None, *, institution: bool = False) -> str:
        """'Avery’s Apple Watch' -> 'apple.apple_watch': the owner's name never reaches a public stream. An institution's
        name is a business's, so 'St. Mary’s Hospital' keeps its possessive."""
        name = name or "unknown"
        if name not in self._sources:
            base = name if institution else _strip_owner(name)
            low = base.lower()
            key = "apple_watch" if "apple watch" in low else "iphone" if "iphone" in low else slug(base) or "unknown"
            self._sources[name] = f"apple.{key}"
        return self._sources[name]

    def device(self, raw: str | None, version: str | None = None) -> str | None:
        """'Apple Watch (Watch6,2), software 10.2': the device, and its own software, else the version of the app that
        wrote the record, so a person's own updates show in their data. Either part may be missing."""
        key = (raw, version)
        if key not in self._devices:
            fields = {}
            if raw:
                body = raw.split(">, ", 1)[-1].rstrip(">")
                fields = dict(p.split(":", 1) for p in body.split(", ") if ":" in p)
            name = _strip_owner(fields.get("name", "").strip()) or None
            hardware = fields.get("hardware", "").strip()
            base = f"{name} ({hardware})" if name and hardware else name
            software = fields.get("software", "").strip() or (version or "").strip()
            self._devices[key] = f"{base}, software {software}" if base and software else (f"software {software}" if software else base)
        return self._devices[key]

    def unit(self, hk: str, raw: str, canonical: str) -> tuple[float, float]:
        key = (hk, raw)
        if key not in self._units:
            if raw == "%" and canonical == "pct":
                raw = "fraction"
            molar = re.fullmatch(r"mmol<([\d.]+)>/L", raw)
            self._units[key] = (float(molar.group(1)) / 10, 0.0) if molar else converter(raw, canonical)
        return self._units[key]

    def amount(self, value: str, unit: str | None, canonical: str) -> float:
        scale, offset = converter(unit or canonical, canonical)
        return float(value) * scale + offset


def _beat_time(text: str, local_start: int) -> int | None:
    """A beat's clock time as local microseconds: the reading of it nearest the record's local start, within reach."""
    m = BEAT_CLOCK.match(text)
    if m is None:
        return None
    h, minute, sec = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if h > 23 or minute > 59 or sec > 59:
        return None
    within = (minute * 60 + sec) * US + int((m.group(4) or "0").ljust(6, "0"))
    hours = (h,) if h > 12 else (h % 12, h % 12 + 12)
    midnight = local_start - local_start % DAY_US
    t = min((midnight + day * DAY_US + hour * 3600 * US + within for hour in hours for day in (-1, 0, 1)),
            key=lambda c: abs(c - local_start))
    return t if abs(t - local_start) <= BEAT_REACH_US else None


def _reading(elem, tag: str) -> str | None:
    """'HKCategoryValueCervicalMucusQualityEggWhite' -> 'egg_white'; sexual activity says only whether protection was used."""
    if tag == "sexual_activity":
        used = next((c.get("value") for c in elem if c.get("key") == "HKSexualActivityProtectionUsed"), None)
        return {"1": "protected", "0": "unprotected"}.get(used)
    value = slug(elem.get("value", "").removeprefix("HKCategoryValue")).removeprefix(f"{tag}_")
    return None if value in ("", "not_applicable") else value


def _strip_owner(name: str) -> str:
    return re.sub(r"^.*?['’]s\s+", "", name)


def _union_s(spans: list[tuple[int, int]]) -> float:
    total, cur_start, cur_end = 0, None, None
    for start, end in sorted(spans):
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += cur_end - cur_start
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_end is not None:
        total += cur_end - cur_start
    return total / US
