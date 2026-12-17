"""Activity files from any device or app: FIT, GPX and TCX, one at a time, gzipped, or zipped together, Strava's bulk
export among them (`activities.csv` beside `activities/*.fit.gz`). Wahoo, COROS, Suunto, Zwift and Polar Flow export these
files, and so do endurain, GoldenCheetah, FitTrackee and wanderer.

A file a Garmin, Polar or Suunto device recorded lands in that vendor's stream (`garmin.activity_files`), so the vendor's
rules and credit reach it and its direct connection outranks it, as Open Wearables' streams do; every other file is
`activity_files`. A workout's distance and energy stay on the workout: a file sees one workout, never a whole day, so it
writes no day's totals that a tracker's own would have to be weighed against."""

from __future__ import annotations

import bisect
import csv
import gzip
import io
import re
import warnings as pywarnings
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import fitdecode
import gpxpy
import gpxpy.gpx

from .common import US, Collector, ImportResult, ParquetSink, members, num, slug, spill, to_us

STREAM = "activity_files"
FORMATS = (".fit", ".tcx", ".gpx")
# FIT manufacturers whose files belong to a vendor selftrials holds rules, credit or a connection for.
VENDOR_MAKERS = {"garmin": "garmin", "garmin_fr405_antfs": "garmin", "dynastream": "garmin", "dynastream_oem": "garmin",
                 "polar_electro": "polar", "suunto": "suunto"}
MAKER_NAMES = {"garmin": "Garmin", "wahoo_fitness": "Wahoo", "coros": "COROS", "coros_byte": "COROS", "suunto": "Suunto",
               "polar_electro": "Polar", "zwift": "Zwift", "zwift_byte": "Zwift", "strava": "Strava", "hammerhead": "Hammerhead",
               "concept2": "Concept2", "stages_cycling": "Stages", "tacx": "Tacx", "bryton": "Bryton", "bryton_sensors": "Bryton",
               "lezyne": "Lezyne", "whoop": "WHOOP"}
# Strava's activity types and TCX's sports in FIT's own words, which Garmin's files already use.
SPORTS = {"run": "running", "trail_run": "running", "virtual_run": "running", "ride": "cycling", "virtual_ride": "cycling",
          "e_bike_ride": "cycling", "mountain_bike_ride": "cycling", "gravel_ride": "cycling", "biking": "cycling",
          "bike": "cycling", "walk": "walking", "hike": "hiking", "swim": "swimming", "rowing": "rowing", "row": "rowing",
          "weight_training": "training", "workout": "training", "other": "generic"}
# Two files whose workouts start this close together are one workout written twice (a ride's .fit beside its .gpx).
SAME_START_US = 60 * US
STRAVA_DATES = ("%b %d, %Y, %I:%M:%S %p", "%d %b %Y, %H:%M:%S", "%Y-%m-%d %H:%M:%S")
UNREADABLE = ("This file couldn’t be read as a FIT, GPX or TCX activity. It may be damaged or cut off: "
              "download it again from the app that made it and upload that copy.")


@dataclass
class FitActivity:
    """What one FIT file holds, as fitdecode reads it; `maker` and `product` as the file_id message names them."""
    kind: str | None = None
    maker: str | None = None
    product: Any = None
    product_name: str | None = None
    offset: int | None = None
    heart: list[tuple[int, float]] = field(default_factory=list)
    sessions: list[dict] = field(default_factory=list)
    gps: int = 0


def read_fit(stream: IO[bytes]) -> FitActivity:
    """Raises fitdecode.FitError, OSError or ValueError for a file that isn't FIT or is cut off."""
    fit = FitActivity()
    with pywarnings.catch_warnings():
        pywarnings.simplefilter("ignore")
        for frame in fitdecode.FitReader(stream, check_crc=fitdecode.CrcCheck.WARN):
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if frame.name == "record":
                ts, bpm = frame.get_value("timestamp", fallback=None), frame.get_value("heart_rate", fallback=None)
                if frame.get_value("position_lat", fallback=None) is not None:
                    fit.gps += 1
                if ts is not None and bpm is not None:
                    fit.heart.append((to_us(ts), float(bpm)))
            elif frame.name == "session":
                fit.sessions.append({f.name: f.value for f in frame.fields})
            elif frame.name == "file_id":
                fit.kind = frame.get_value("type", fallback=None)
                fit.maker = frame.get_value("manufacturer", fallback=None)
                fit.product = frame.get_value("garmin_product", fallback=None) or frame.get_value("product", fallback=None)
                fit.product_name = frame.get_value("product_name", fallback=None)
            elif frame.name == "activity":
                ts, local = frame.get_value("timestamp", fallback=None), frame.get_value("local_timestamp", fallback=None)
                if ts is not None and local is not None:
                    fit.offset = round((local - ts).total_seconds() / 900) * 15
    return fit


def fit_workout(out: Collector, s: dict, tz: int, source: str, device: str | None) -> None:
    """One FIT session as a workout: it ends after its elapsed time and counts its timer time."""
    if s.get("start_time") is None:
        return
    start = to_us(s["start_time"])
    elapsed, timer = s.get("total_elapsed_time"), s.get("total_timer_time")
    end = start + int(elapsed * US) if elapsed else to_us(s.get("timestamp") or s["start_time"])
    figure = lambda key: None if s.get(key) is None else float(s[key])
    attrs = {
        "sport": str(s.get("sport") or "unknown"), "sub_sport": str(s["sub_sport"]) if s.get("sub_sport") else None,
        "distance_m": figure("total_distance"), "kcal": figure("total_calories"),
        "hr_avg": figure("avg_heart_rate"), "hr_max": figure("max_heart_rate"), "ascent_m": figure("total_ascent"),
    }
    value = float(timer or elapsed or (end - start) / US)
    out.interval(start, end, tz, "workout", value, "s", source, device, attrs)


def import_activity_files(path: Path | str, *, tz: str | None = None, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                          reproductive: bool = False) -> ImportResult:
    """`tz` is the member's zone, for a file that writes only UTC times (GPX, TCX and most FIT files but Garmin's)."""
    files = _Files(Collector(sink, batch_rows, reproductive), _zone(tz))
    found: list[tuple[str, Callable[[], IO[bytes]]]] = []
    for name, opener in members(Path(path)):
        low = name.lower()
        if Path(low).name == "activities.csv":
            files.strava_csv(opener)
        elif low.endswith(".zip"):
            files.nested(opener, found)
        elif _format(low):
            found.append((name, opener))
    # The richest format of a workout written twice is read first, so it is the one kept.
    for name, opener in sorted(found, key=lambda f: FORMATS.index(_format(f[0].lower()))):
        files.read(name, opener)
    return files.finish()


def _format(low: str) -> str | None:
    bare = low[:-3] if low.endswith(".gz") else low
    return next((f for f in FORMATS if bare.endswith(f)), None)


def _zone(name: str | None) -> ZoneInfo | None:
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _local(el: ET.Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    """The first descendant along `names`, each matched by its name without the namespace."""
    for name in names:
        el = next((c for c in el if _local(c) == name), None)
        if el is None:
            return None
    return el


def _text_num(el: ET.Element, *names: str) -> float | None:
    found = _child(el, *names)
    try:
        return num((found.text or "").strip()) if found is not None else None
    except ValueError:
        return None


def _iso(text: str) -> int:
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return to_us(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def _sport(raw: Any) -> str | None:
    name = slug(str(raw or ""))
    return SPORTS.get(name, name) or None


@dataclass
class _Workout:
    start: int
    end: int
    seconds: float | None
    sport: str | None
    heart: list[tuple[int, float]]
    device: str | None = None
    attrs: dict = field(default_factory=dict)
    session: dict | None = None
    source: str = STREAM
    offset: int | None = None


class _Files:
    def __init__(self, out: Collector, zone: ZoneInfo | None):
        self.out = out
        self.zone = zone
        self.strava: dict[str, dict] = {}
        self.strava_used: set[str] = set()
        self.starts: list[int] = []
        self.read_ok = 0
        self.unreadable = 0
        self.not_activities: Counter[str] = Counter()
        self.duplicates = 0
        self.no_times = 0
        self.gps_points = 0
        self.from_csv = 0
        self.written = 0

    def nested(self, opener: Callable[[], IO[bytes]], found: list) -> None:
        """A zip inside the upload, as a folder of exports zipped together holds them; read one level down."""
        tmp = spill(opener)
        try:
            inner = zipfile.ZipFile(tmp)
        except zipfile.BadZipFile:
            self.unreadable += 1
            return
        for info in inner.infolist():
            low = info.filename.lower()
            if Path(low).name == "activities.csv":
                self.strava_csv(lambda info=info: inner.open(info))
            elif _format(low) and not info.is_dir():
                found.append((info.filename, lambda info=info: inner.open(info)))

    def strava_csv(self, opener: Callable[[], IO[bytes]]) -> None:
        """Strava's activity list; it names each activity's file, and holds the only copy of one entered by hand. Some
        names appear twice (Distance in km, then in metres): the first is read, but the metres from the last."""
        with io.TextIOWrapper(opener(), encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        if not rows:
            return
        header = rows[0]
        first = {name: header.index(name) for name in header}
        last = {name: i for i, name in enumerate(header)}
        two_distances = header.count("Distance") > 1
        for i, row in enumerate(rows[1:]):
            cell = lambda name, at=first: row[at[name]].strip() if name in at and at[name] < len(row) else ""
            entry = {
                "date": cell("Activity Date"), "type": cell("Activity Type"),
                "elapsed": _num(cell("Elapsed Time")), "moving": _num(cell("Moving Time", last)),
                "distance_m": (_num(cell("Distance", last)) or None) if two_distances else None,
                "kcal": _num(cell("Calories")), "hr_avg": _num(cell("Average Heart Rate")),
                "hr_max": _num(cell("Max Heart Rate")), "ascent_m": _num(cell("Elevation Gain")) or None,
            }
            key = cell("Filename").lower() or f"#row{i}"
            self.strava[key] = entry

    def read(self, name: str, opener: Callable[[], IO[bytes]]) -> None:
        low = name.lower()
        kind = _format(low)
        try:
            with opener() as raw:
                data = gzip.GzipFile(fileobj=raw).read() if low.endswith(".gz") else raw.read()
            workouts = {".fit": self._fit, ".tcx": self._tcx, ".gpx": self._gpx}[kind](data)
        except (fitdecode.FitError, OSError, ValueError, EOFError, ET.ParseError, gpxpy.gpx.GPXException):
            self.unreadable += 1
            return
        self.read_ok += 1
        listed = self._strava_entry(low)
        for w in workouts:
            self._put(w, listed)

    def _strava_entry(self, low: str) -> dict | None:
        """The listed activity whose file this is: Strava names it from the export's top ("activities/1.fit.gz"), which
        may itself sit in a folder."""
        parts = low.split("/")
        for i in range(len(parts)):
            key = "/".join(parts[i:])
            if key in self.strava:
                self.strava_used.add(key)
                return self.strava[key]
        return None

    def _fit(self, data: bytes) -> list[_Workout]:
        fit = read_fit(io.BytesIO(data))
        if fit.kind != "activity":
            self.not_activities[str(fit.kind)] += 1
            return []
        self.gps_points += fit.gps
        maker = str(fit.maker) if fit.maker is not None else None
        vendor = VENDOR_MAKERS.get(maker or "")
        source = f"{vendor}.{STREAM}" if vendor else STREAM
        device = self._fit_device(fit, maker)
        workouts = [_Workout(to_us(s["start_time"]), 0, None, None, [], device, session=s, source=source, offset=fit.offset)
                    for s in fit.sessions if s.get("start_time") is not None]
        if workouts:
            workouts[0].heart = fit.heart
        elif fit.heart:
            tz = fit.offset if fit.offset is not None else self._offset(fit.heart[0][0])
            for us, bpm in fit.heart:
                self.out.sample(us, tz, "hr", bpm, "bpm", source, device)
            self.written += len(fit.heart)
        return workouts

    @staticmethod
    def _fit_device(fit: FitActivity, maker: str | None) -> str | None:
        """Garmin's as its own export names them ("Garmin fr945"); another maker by its name and its product's, when known."""
        if maker in ("garmin", None) and fit.product is not None:
            return f"Garmin {fit.product}"
        name = MAKER_NAMES.get(maker or "", (maker or "").replace("_", " ").title() or None)
        product = fit.product_name or (fit.product if isinstance(fit.product, str) else None)
        if maker == "development" or name is None:
            return product
        return f"{name} {product}" if product else name

    def _tcx(self, data: bytes) -> list[_Workout]:
        # Strava's TCX files open with whitespace before the XML declaration, which no parser accepts.
        root = ET.fromstring(data.lstrip())
        if _local(root) != "TrainingCenterDatabase":
            raise ValueError("not a TCX file")
        workouts = []
        for activities in (c for c in root if _local(c) == "Activities"):
            for act in (c for c in activities if _local(c) == "Activity"):
                workouts += self._tcx_activity(act)
        return workouts

    def _tcx_activity(self, act: ET.Element) -> list[_Workout]:
        laps = [c for c in act if _local(c) == "Lap"]
        heart, times = [], []
        seconds = metres = kcal = 0.0
        hr_max = None
        for lap in laps:
            seconds += _text_num(lap, "TotalTimeSeconds") or 0
            metres += _text_num(lap, "DistanceMeters") or 0
            kcal += _text_num(lap, "Calories") or 0
            top = _text_num(lap, "MaximumHeartRateBpm", "Value")
            hr_max = top if hr_max is None or (top or 0) > hr_max else hr_max
            for track in (c for c in lap if _local(c) == "Track"):
                for point in (c for c in track if _local(c) == "Trackpoint"):
                    when = _child(point, "Time")
                    if when is None or not when.text:
                        continue
                    t = _iso(when.text)
                    times.append(t)
                    if _child(point, "Position") is not None:
                        self.gps_points += 1
                    if (bpm := _text_num(point, "HeartRateBpm", "Value")) is not None:
                        heart.append((t, bpm))
        first_lap = laps[0].get("StartTime") if laps else None
        began = first_lap or (_child(act, "Id").text if _child(act, "Id") is not None else None)
        if not began:
            self.no_times += 1
            return []
        start = _iso(began)
        end = max([start + int(seconds * US), *times])
        creator = _child(act, "Creator", "Name")
        attrs = {"distance_m": metres or None, "kcal": kcal or None, "hr_max": hr_max,
                 "hr_avg": round(sum(b for _, b in heart) / len(heart), 1) if heart else None}
        return [_Workout(start, end, seconds or None, _sport(act.get("Sport")), heart,
                         (creator.text or "").strip() or None if creator is not None else None, attrs)]

    def _gpx(self, data: bytes) -> list[_Workout]:
        doc = gpxpy.parse(data.lstrip().decode("utf-8-sig"))
        workouts = []
        for track in doc.tracks:
            points = [p for seg in track.segments for p in seg.points if p.time is not None]
            if not points:
                self.no_times += 1
                continue
            self.gps_points += len(points)
            heart = []
            for p in points:
                bpm = next((_num(el.text) for ext in p.extensions for el in ext.iter() if _local(el) == "hr"), None)
                if bpm is not None:
                    heart.append((_aware_us(p.time), bpm))
            start, end = _aware_us(points[0].time), _aware_us(points[-1].time)
            climb = track.get_uphill_downhill().uphill
            attrs = {"distance_m": round(track.length_2d(), 1) or None, "ascent_m": round(climb, 1) if climb else None,
                     "hr_avg": round(sum(b for _, b in heart) / len(heart), 1) if heart else None,
                     "hr_max": max((b for _, b in heart), default=None)}
            workouts.append(_Workout(start, end, (end - start) / US, _sport(track.type), heart, None, attrs))
        return workouts

    def _offset(self, us: int) -> int:
        if self.zone is None:
            return 0
        when = datetime.fromtimestamp(us / US, tz=timezone.utc).astimezone(self.zone)
        return int(when.utcoffset().total_seconds() // 60)

    def _seen(self, start: int) -> bool:
        i = bisect.bisect_left(self.starts, start - SAME_START_US)
        if i < len(self.starts) and self.starts[i] <= start + SAME_START_US:
            return True
        bisect.insort(self.starts, start)
        return False

    def _put(self, w: _Workout, listed: dict | None) -> None:
        if self._seen(w.start):
            self.duplicates += 1
            return
        tz = w.offset if w.offset is not None else self._offset(w.start)
        if w.session is not None:
            s = w.session if w.session.get("sport") or not listed else {**w.session, "sport": _sport(listed["type"])}
            fit_workout(self.out, s, tz, w.source, w.device)
        else:
            attrs = {"sport": w.sport or (_sport(listed["type"]) if listed else None) or "unknown", **w.attrs}
            for key in ("distance_m", "kcal", "hr_avg", "hr_max", "ascent_m"):
                if attrs.get(key) is None and listed:
                    attrs[key] = listed.get(key)
            self.out.interval(w.start, w.end, tz, "workout", w.seconds, "s", w.source, w.device, attrs)
        for us, bpm in w.heart:
            self.out.sample(us, tz, "hr", bpm, "bpm", w.source, w.device)
        self.written += 1 + len(w.heart)

    def _strava_only(self) -> None:
        """Activities Strava lists with no file it could hand back (entered by hand, or a file unread here)."""
        for key, entry in self.strava.items():
            if key in self.strava_used:
                continue
            start = _strava_date(entry["date"])
            seconds = entry["elapsed"]
            if start is None or not seconds or self._seen(start):
                continue
            attrs = {"sport": _sport(entry["type"]) or "unknown", "distance_m": entry["distance_m"], "kcal": entry["kcal"],
                     "hr_avg": entry["hr_avg"], "hr_max": entry["hr_max"], "ascent_m": entry["ascent_m"]}
            self.out.interval(start, start + int(seconds * US), self._offset(start), "workout", entry["moving"] or seconds, "s",
                              STREAM, None, attrs)
            self.from_csv += 1
            self.written += 1

    def finish(self) -> ImportResult:
        self._strava_only()
        if not self.written:
            if self.unreadable:
                raise ValueError(UNREADABLE)
            if self.not_activities:
                raise ValueError("This FIT file holds no recorded activity (it looks like a course, settings or a day’s "
                                 "summary). Upload the file of a workout you did.")
            if self.no_times:
                raise ValueError("This file is a planned route with no times in it, not a recorded activity.")
            raise ValueError("Found no FIT, GPX or TCX activity files in this upload.")
        warnings = []
        if self.unreadable:
            warnings.append(f"skipped {_plural(self.unreadable, 'file')} that couldn’t be read")
        if self.duplicates:
            warnings.append(f"kept one copy of {_plural(self.duplicates, 'workout')} written in more than one file")
        if self.gps_points:
            warnings.append("left out the GPS tracks: where you went stays out of your record")
        return self.out.result(
            STREAM, warnings, files_read=self.read_ok, files_unreadable=self.unreadable, not_activities=dict(self.not_activities),
            duplicates=self.duplicates, routes_without_times=self.no_times, gps_points_skipped=self.gps_points,
            strava_listed=len(self.strava), strava_without_file=self.from_csv,
        )


def _num(text: str | None) -> float | None:
    try:
        return num((text or "").replace(",", "").strip() or None)
    except ValueError:
        return None


def _aware_us(dt: datetime) -> int:
    return to_us(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def _strava_date(text: str) -> int | None:
    """Strava writes the activity's start in UTC, in the member's own date style."""
    for fmt in STRAVA_DATES:
        try:
            return to_us(datetime.strptime(re.sub(r"\s+", " ", text.strip()), fmt).replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    return None


def _plural(n: int, one: str) -> str:
    return f"{n:,} {one}" if n == 1 else f"{n:,} {one}s"
