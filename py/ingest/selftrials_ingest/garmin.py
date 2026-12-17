"""Garmin Connect bulk export ("Export Your Data"): FIT activities plus the DI_CONNECT wellness and sleep JSON.

FIT files sit inside nested zips under DI-Connect-Uploaded-Files (the folder name varies between exports).
"""

from __future__ import annotations

import json
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import IO, Any

import fitdecode

from .activity_files import fit_workout, read_fit
from .common import Collector, ImportResult, OffsetTimeline, ParquetSink, members, spill, to_us

ROUTE_FILES = (".gpx", ".tcx", ".kml")
UNSCORED_SLEEP = {None, "UNCONFIRMED", "OFF_WRIST"}
SLEEP_STAGES = {"deepSleepSeconds": "deep", "lightSleepSeconds": "light", "remSleepSeconds": "rem"}


def import_garmin(path: Path | str, *, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                  reproductive: bool = False) -> ImportResult:
    fits, archives, uds, sleeps = [], [], [], []
    routes = 0
    for name, opener in members(Path(path)):
        low = name.lower()
        base = Path(low).name
        if low.endswith(".fit"):
            fits.append(opener)
        elif low.endswith(".zip"):
            archives.append(opener)
        elif base.startswith("udsfile") and low.endswith(".json"):
            uds.append(opener)
        elif low.endswith("sleepdata.json"):
            sleeps.append(opener)
        elif low.endswith(ROUTE_FILES):
            routes += 1
    g = _GarminExport(Collector(sink, batch_rows, reproductive))
    g.route_files = routes
    for opener in uds:
        g.wellness(_json(opener))
    for opener in sleeps:
        g.sleep(_json(opener))
    for opener in fits:
        g.fit(opener)
    for opener in archives:
        with spill(opener) as tmp, zipfile.ZipFile(tmp) as inner:
            for info in inner.infolist():
                low = info.filename.lower()
                if low.endswith(".fit"):
                    g.fit(lambda info=info: inner.open(info))
                elif low.endswith(ROUTE_FILES):
                    g.route_files += 1
    return g.finish()


def _json(opener: Callable[[], IO[bytes]]) -> list[dict]:
    with opener() as f:
        data = json.load(f)
    return data if isinstance(data, list) else [data]


def _when(value: Any) -> datetime | None:
    """Garmin's '2026-01-05T05:00:00.0' (older exports wrap it as {"date": ...}), naive."""
    if isinstance(value, dict):
        value = value.get("date")
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, "%b %d, %Y %I:%M:%S %p")


class _GarminExport:
    def __init__(self, out: Collector):
        self.out = out
        self.timeline = OffsetTimeline()
        self.day_offset: dict[date, int] = {}
        self.dailies: dict[tuple[str, date], tuple[float, str]] = {}
        self.route_files = 0
        self.gps_points = 0
        self.fit_files = 0
        self.fit_errors = 0
        self.fit_skipped: Counter[str] = Counter()
        self.sleep_skipped = 0

    def wellness(self, entries: list[dict]) -> None:
        for entry in entries:
            day = _when(entry.get("calendarDate")).date()
            gmt, local = _when(entry.get("wellnessStartTimeGmt")), _when(entry.get("wellnessStartTimeLocal"))
            if gmt and local:
                offset = round((local - gmt).total_seconds() / 60)
                self.day_offset[day] = offset
                self.timeline.add(to_us(gmt.replace(tzinfo=timezone.utc)), offset)
            self._daily("steps.total", day, entry.get("totalSteps"), "count")
            self._daily("active_energy.total", day, entry.get("activeKilocalories"), "kcal")
            self._daily("hr.resting", day, entry.get("restingHeartRate"), "bpm")
            stats = (entry.get("bodyBattery") or {}).get("bodyBatteryStatList") or []
            highest = [s.get("statsValue") for s in stats if s.get("bodyBatteryStatType") == "HIGHEST"]
            self._daily("body_battery.garmin", day, highest[0] if highest else None, "score")

    def sleep(self, entries: list[dict]) -> None:
        for entry in entries:
            stages = {stage: entry.get(key) for key, stage in SLEEP_STAGES.items()}
            if entry.get("sleepWindowConfirmationType") in UNSCORED_SLEEP or all(v is None for v in stages.values()):
                self.sleep_skipped += 1
                continue
            day = _when(entry.get("calendarDate")).date()
            start = to_us(_when(entry["sleepStartTimestampGMT"]).replace(tzinfo=timezone.utc))
            end = to_us(_when(entry["sleepEndTimestampGMT"]).replace(tzinfo=timezone.utc))
            tz = self.day_offset.get(day, self.timeline.at(start))
            asleep = sum(v or 0 for v in stages.values())
            attrs = {"asleep_s": float(asleep), "awake_s": entry.get("awakeSleepSeconds")}
            self.out.interval(start, end, tz, "sleep.session", None, "s", "garmin", None, attrs)
            self._daily("sleep.duration", day, asleep / 60, "min")
            for stage, seconds in stages.items():
                self._daily(f"sleep.stage.{stage}.duration", day, None if seconds is None else seconds / 60, "min")
            self._daily("resp_rate.nightly", day, entry.get("averageRespiration"), "breaths_min")
            self._daily("sleep_score.garmin", day, (entry.get("sleepScores") or {}).get("overallScore"), "score")

    def fit(self, opener: Callable[[], IO[bytes]]) -> None:
        try:
            with opener() as stream:
                fit = read_fit(stream)
        except (fitdecode.FitError, OSError, ValueError):
            self.fit_errors += 1
            return
        if fit.kind != "activity":
            self.fit_skipped[str(fit.kind)] += 1
            return
        self.fit_files += 1
        self.gps_points += fit.gps
        maker = str(fit.maker or "garmin").capitalize()
        device = f"{maker} {fit.product}" if fit.product is not None else maker
        offset = fit.offset
        if offset is None:
            first = fit.sessions[0].get("start_time") if fit.sessions else None
            offset = self.timeline.at(to_us(first) if first else fit.heart[0][0] if fit.heart else 0)
        for us, bpm in fit.heart:
            self.out.sample(us, offset, "hr", bpm, "bpm", "garmin", device)
        for s in fit.sessions:
            fit_workout(self.out, s, offset, "garmin", device)

    def _daily(self, kind: str, day: date, value: Any, unit: str) -> None:
        if value is not None:
            self.dailies[(kind, day)] = (float(value), unit)

    def finish(self) -> ImportResult:
        for (kind, day), (value, unit) in sorted(self.dailies.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            self.out.daily(day, kind, value, unit, "garmin")
        warnings = []
        if self.gps_points or self.route_files:
            warnings.append(f"did not import {self.gps_points:,} GPS points or {self.route_files:,} GPX/TCX route "
                            "files: GPS stays out of the record for now")
        if self.fit_errors:
            warnings.append(f"skipped {self.fit_errors:,} unreadable FIT files")
        return self.out.result(
            "garmin", warnings, fit_activities=self.fit_files, fit_skipped=dict(self.fit_skipped),
            fit_errors=self.fit_errors, gps_points_skipped=self.gps_points, route_files_skipped=self.route_files,
            sleep_unconfirmed_skipped=self.sleep_skipped,
        )
