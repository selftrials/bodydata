"""Normalizers for the live connectors' API payloads, each taking `{endpoint: [documents]}` as the worker fetched them
(or Garmin pushed them). Oura's lives in oura.py, because its account export uses the same API v2 model."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from selftrials_core import schema

from .common import US, Collector, ImportResult, local_day, num, offset_min, parse_iso, slug, to_us

KJ_PER_KCAL = 4.184


def _units() -> dict[str, str]:
    return {t.name: t.unit for t in schema.registry().types.values()}


class _Dailies:
    """Daily values keyed by (type, local day); a later put for the same key replaces the earlier one."""

    def __init__(self):
        self.values: dict[tuple[str, date], float] = {}

    def put(self, kind: str, day: date, value: float | None) -> None:
        if value is not None:
            self.values[(kind, day)] = float(value)

    def emit(self, out: Collector, source: str) -> None:
        units = _units()
        for (kind, day), value in sorted(self.values.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            out.daily(day, kind, value, units[kind], source)


def _whoop_span(doc: dict) -> tuple[int, int | None, int]:
    """(start µs, end µs or None, offset minutes) from WHOOP's UTC stamps plus its separate `timezone_offset`."""
    offset = parse_iso(f"2000-01-01T00:00:00{doc.get('timezone_offset') or '+00:00'}")[1]
    start = parse_iso(doc["start"].replace("Z", "+00:00"))[0]
    end = parse_iso(doc["end"].replace("Z", "+00:00"))[0] if doc.get("end") else None
    return start, end, offset


def normalize_whoop(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    out, dailies = Collector(reproductive=reproductive), _Dailies()
    wake: dict[str, date] = {}
    main_sleep: dict[int, str] = {}
    longest: dict[date, float] = {}
    for s in docs.get("sleep", []):
        start, end, tz = _whoop_span(s)
        stages = (s.get("score") or {}).get("stage_summary") or {}
        asleep = sum(stages.get(f"total_{k}_sleep_time_milli") or 0 for k in ("light", "slow_wave", "rem")) / 1000
        scored = s.get("score_state") == "SCORED"
        attrs = {"nap": bool(s.get("nap")), "pending": None if scored else True, "whoop_id": s["id"],
                 "asleep_s": asleep if scored else None, "in_bed_s": _secs(stages.get("total_in_bed_time_milli")),
                 "awake_s": _secs(stages.get("total_awake_time_milli"))}
        out.interval(start, end, tz, "sleep.session", None, "s", "whoop", None, attrs)
        if s.get("nap") or not scored:
            continue
        day = local_day(end, tz)
        wake[s["id"]] = day
        main_sleep.setdefault(s.get("cycle_id"), s["id"])
        if asleep < longest.get(day, -1):
            continue
        longest[day] = asleep
        score = s["score"]
        dailies.put("sleep.duration", day, asleep / 60)
        dailies.put("sleep.stage.deep.duration", day, _mins(stages.get("total_slow_wave_sleep_time_milli")))
        dailies.put("sleep.stage.rem.duration", day, _mins(stages.get("total_rem_sleep_time_milli")))
        dailies.put("sleep.stage.light.duration", day, _mins(stages.get("total_light_sleep_time_milli")))
        dailies.put("sleep.efficiency", day, num(score.get("sleep_efficiency_percentage")))
        dailies.put("sleep_performance.whoop", day, num(score.get("sleep_performance_percentage")))
        dailies.put("resp_rate.nightly", day, num(score.get("respiratory_rate")))
    cycle_day: dict[int, date] = {}
    for c in docs.get("cycle", []):
        start, _, tz = _whoop_span(c)
        day = wake.get(main_sleep.get(c["id"], "")) or local_day(start + 12 * 3600 * US, tz)
        cycle_day[c["id"]] = day
        if c.get("score_state") == "SCORED":
            dailies.put("strain.whoop", day, num(c["score"].get("strain")))
        dailies.put("steps.total", day, num(c.get("step_count")))
    skipped = 0
    for r in docs.get("recovery", []):
        day = wake.get(r.get("sleep_id")) or cycle_day.get(r.get("cycle_id"))
        if r.get("score_state") != "SCORED" or day is None:
            skipped += 1
            continue
        score = r["score"]
        dailies.put("recovery.whoop", day, num(score.get("recovery_score")))
        dailies.put("hr.resting", day, num(score.get("resting_heart_rate")))
        dailies.put("hrv.rmssd.nightly", day, num(score.get("hrv_rmssd_milli")))
        dailies.put("spo2.nightly", day, num(score.get("spo2_percentage")))
        dailies.put("skin_temp.nightly", day, num(score.get("skin_temp_celsius")))
    for w in docs.get("workout", []):
        start, end, tz = _whoop_span(w)
        score = w.get("score") or {}
        kj = num(score.get("kilojoule"))
        attrs = {"sport": slug(w.get("sport_name") or "") or "unknown", "strain_whoop": num(score.get("strain")),
                 "kcal": None if kj is None else round(kj / KJ_PER_KCAL, 2), "hr_avg": num(score.get("average_heart_rate")),
                 "hr_max": num(score.get("max_heart_rate")), "distance_m": num(score.get("distance_meter")),
                 "ascent_m": num(score.get("altitude_gain_meter")), "whoop_id": w["id"]}
        out.interval(start, end, tz, "workout", (end - start) / US, "s", "whoop", None, attrs)
    dailies.emit(out, "whoop")
    warnings = [f"{skipped} recoveries had no score or no matching sleep yet"] if skipped else []
    return out.result("whoop", warnings, recoveries_skipped=skipped)


def _secs(milli) -> float | None:
    return None if milli is None else milli / 1000


def _mins(milli) -> float | None:
    return None if milli is None else milli / 60000


WITHINGS_MEASURES = {1: ("weight", "kg"), 6: ("body_fat", "pct"), 9: ("bp.diastolic", "mmHg"),
                     10: ("bp.systolic", "mmHg"), 11: ("hr", "bpm")}
WITHINGS_SLEEP = {"total_sleep_time": "sleep.duration", "deepsleepduration": "sleep.stage.deep.duration",
                  "lightsleepduration": "sleep.stage.light.duration", "remsleepduration": "sleep.stage.rem.duration",
                  "sleep_latency": "sleep.latency"}


def _zone_offset(epoch: float, tz: str | None) -> int:
    if not tz:
        return 0
    return offset_min(datetime.fromtimestamp(epoch, timezone.utc).astimezone(ZoneInfo(tz)))


def normalize_withings(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    out, dailies = Collector(reproductive=reproductive), _Dailies()
    goals = 0
    for g in docs.get("measuregrps", []):
        if g.get("category", 1) != 1:
            goals += 1
            continue
        tz = _zone_offset(g["date"], g.get("timezone"))
        device = f"Withings {g['model']}" if isinstance(g.get("model"), str) else None
        for m in g.get("measures", []):
            if m.get("type") in WITHINGS_MEASURES:
                kind, unit = WITHINGS_MEASURES[m["type"]]
                out.sample(g["date"] * US, tz, kind, m["value"] * 10 ** m["unit"], unit, "withings", device)
    longest: dict[date, float] = {}
    for s in docs.get("sleep", []):
        data = s.get("data") or {}
        tz = _zone_offset(s["startdate"], s.get("timezone"))
        asleep = num(data.get("total_sleep_time"))
        attrs = {"asleep_s": asleep, "in_bed_s": num(data.get("total_timeinbed")), "awake_s": num(data.get("wakeupduration")),
                 "withings_id": s.get("id")}
        out.interval(s["startdate"] * US, s["enddate"] * US, tz, "sleep.session", None, "s", "withings", None, attrs)
        day = date.fromisoformat(s["date"])
        if asleep is None or asleep < longest.get(day, -1):
            continue
        longest[day] = asleep
        for field, kind in WITHINGS_SLEEP.items():
            value = num(data.get(field))
            dailies.put(kind, day, None if value is None else value / 60)
        eff = num(data.get("sleep_efficiency"))
        dailies.put("sleep.efficiency", day, None if eff is None else round(eff * 100 if eff <= 1 else eff, 2))
        dailies.put("hr.resting", day, num(data.get("hr_min")))
        dailies.put("resp_rate.nightly", day, num(data.get("rr_average")))
    for a in docs.get("activity", []):
        day = date.fromisoformat(a["date"])
        dailies.put("steps.total", day, num(a.get("steps")))
        dailies.put("active_energy.total", day, num(a.get("calories")))
    dailies.emit(out, "withings")
    return out.result("withings", [], goals_skipped=goals)


def _strava_offset(a: dict) -> int:
    """Strava's `start_date_local` is wall-clock time wearing a fake Z, so its gap to `start_date` is the offset."""
    if a.get("utc_offset") is not None:
        return int(a["utc_offset"]) // 60
    local = datetime.fromisoformat(a["start_date_local"].replace("Z", "+00:00"))
    return int((local - datetime.fromisoformat(a["start_date"].replace("Z", "+00:00"))).total_seconds() // 60)


def normalize_strava(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """Activities become workouts. Names and GPS stay in the private raw payload, never in the record."""
    out = Collector(reproductive=reproductive)
    for a in docs.get("activities", []):
        start = parse_iso(a["start_date"].replace("Z", "+00:00"))[0]
        seconds = num(a.get("elapsed_time")) or 0
        attrs = {"sport": slug(a.get("sport_type") or a.get("type") or "") or "unknown", "distance_m": num(a.get("distance")),
                 "moving_s": num(a.get("moving_time")), "hr_avg": num(a.get("average_heartrate")),
                 "hr_max": num(a.get("max_heartrate")), "kcal": num(a.get("calories")),
                 "ascent_m": num(a.get("total_elevation_gain")), "strava_id": str(a["id"])}
        out.interval(start, start + int(seconds * US), _strava_offset(a), "workout", seconds, "s", "strava",
                     a.get("device_name"), attrs)
    return out.result("strava", [])


POLAR_STAGES = {0: "awake", 1: "rem", 2: "light", 3: "light", 4: "deep"}
POLAR_SLEEP = {"deep_sleep": "sleep.stage.deep.duration", "rem_sleep": "sleep.stage.rem.duration",
               "light_sleep": "sleep.stage.light.duration"}
POLAR_RECHARGE = {"heart_rate_variability_avg": "hrv.rmssd.nightly", "breathing_rate_avg": "resp_rate.nightly",
                  "nightly_recharge_status": "nightly_recharge.polar", "ans_charge": "ans_charge.polar"}
_ISO_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$")


def _iso_seconds(text: str | None) -> float | None:
    """'PT2H44M' or 'PT210.026S' as seconds."""
    m = _ISO_DURATION.match(text or "")
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (float(g or 0) for g in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def _clock_times(stamps: dict, start: int, tz: int) -> list[tuple[int, object]]:
    """Polar's {"HH:MM": value} inside a night that began at `start` (UTC µs) as (UTC µs, value) in time order. A night
    crosses midnight, so each clock time is the first one at or after the minute the night began."""
    first = start // US // 60 + tz
    out = []
    for stamp, value in stamps.items():
        h, m = (int(x) for x in stamp.split(":")[:2])
        out.append(((first + (h * 60 + m - first) % 1440 - tz) * 60 * US, value))
    return sorted(out, key=lambda x: x[0])


def normalize_polar(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """Sleep and Nightly Recharge are keyed by the date Polar gives them (the morning you wake), activity by its day."""
    out, dailies = Collector(reproductive=reproductive), _Dailies()
    longest: dict[date, float] = {}
    for s in docs.get("sleep", []):
        start, tz = parse_iso(s["sleep_start_time"])
        end = parse_iso(s["sleep_end_time"])[0]
        awake = num(s.get("total_interruption_duration")) or 0
        asleep = (end - start) / US - awake
        out.interval(start, end, tz, "sleep.session", None, "s", "polar", None,
                     {"asleep_s": asleep, "awake_s": awake, "polar_date": s.get("date")})
        steps = _clock_times(s.get("hypnogram") or {}, start, tz)
        for (lo, code), (hi, _) in zip(steps, steps[1:] + [(end, None)]):
            lo, hi = max(lo, start), min(hi, end)
            if code in POLAR_STAGES and hi > lo:
                out.interval(lo, hi, tz, f"sleep.stage.{POLAR_STAGES[code]}", None, "s", "polar")
        for at, bpm in _clock_times(s.get("heart_rate_samples") or {}, start, tz):
            out.sample(at, tz, "hr", float(bpm), "bpm", "polar")
        day = date.fromisoformat(s["date"])
        if asleep < longest.get(day, -1):
            continue
        longest[day] = asleep
        dailies.put("sleep.duration", day, asleep / 60)
        for field, kind in POLAR_SLEEP.items():
            value = num(s.get(field))
            dailies.put(kind, day, None if value is None else value / 60)
        dailies.put("sleep_score.polar", day, num(s.get("sleep_score")))
    for r in docs.get("nightly_recharge", []):
        for field, kind in POLAR_RECHARGE.items():
            dailies.put(kind, date.fromisoformat(r["date"]), num(r.get(field)))
    for a in docs.get("activities", []):
        day = date.fromisoformat(a["start_time"][:10])
        dailies.put("steps.total", day, num(a.get("steps")))
        dailies.put("active_energy.total", day, num(a.get("active_calories")))
    for x in docs.get("exercises", []):
        offset = int(x.get("start_time_utc_offset") or 0)
        start = to_us(datetime.fromisoformat(x["start_time"]).replace(tzinfo=timezone(timedelta(minutes=offset))))
        seconds = _iso_seconds(x.get("duration")) or 0
        hr = x.get("heart_rate") or {}
        attrs = {"sport": slug(x.get("sport") or "") or "unknown", "polar_sport": x.get("detailed_sport_info"),
                 "kcal": num(x.get("calories")), "distance_m": num(x.get("distance")), "hr_avg": num(hr.get("average")),
                 "hr_max": num(hr.get("maximum")), "training_load_polar": num(x.get("training_load")), "polar_id": x["id"]}
        out.interval(start, start + int(seconds * US), offset, "workout", seconds, "s", "polar", x.get("device"), attrs)
    dailies.emit(out, "polar")
    return out.result("polar", [])


GARMIN_STAGES = {"deepSleepDurationInSeconds": "deep", "lightSleepDurationInSeconds": "light", "remSleepInSeconds": "rem"}


def _garmin_offset(item: dict) -> int:
    return round((item.get("startTimeOffsetInSeconds") or 0) / 60)


def _garmin_day(item: dict) -> date:
    if item.get("calendarDate"):
        return date.fromisoformat(item["calendarDate"])
    return local_day(item["startTimeInSeconds"] * US, _garmin_offset(item))


def _first(item: dict, *keys: str) -> float | None:
    """The first of several spellings Garmin may use for one field."""
    return next((num(item[k]) for k in keys if item.get(k) is not None), None)


def _garmin_respiration(sleep: dict) -> float | None:
    values = [num(v) for v in (sleep.get("timeOffsetSleepRespiration") or {}).values() if num(v) is not None and num(v) > 0]
    return sum(values) / len(values) if values else num(sleep.get("respirationAvg"))


def normalize_garmin(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """Garmin's pushed summaries, written as the types garmin.py writes from an export, so imported and live days are one stream."""
    out, dailies = Collector(reproductive=reproductive), _Dailies()
    battery: dict[date, list[float]] = {}
    for x in docs.get("dailies", []):
        day = _garmin_day(x)
        dailies.put("steps.total", day, num(x.get("steps")))
        dailies.put("active_energy.total", day, num(x.get("activeKilocalories")))
        dailies.put("hr.resting", day, num(x.get("restingHeartRateInBeatsPerMinute")))
        if x.get("bodyBatteryHighestValue") is not None:
            battery.setdefault(day, []).append(num(x["bodyBatteryHighestValue"]))
    for x in docs.get("stressDetails", []):
        # Negative Body Battery values mark moments it could not measure.
        values = [num(v) for v in (x.get("timeOffsetBodyBatteryValues") or {}).values() if v is not None and num(v) >= 0]
        if values:
            battery.setdefault(_garmin_day(x), []).append(max(values))
    for day, peaks in battery.items():
        dailies.put("body_battery.garmin", day, max(peaks))
    longest: dict[date, float] = {}
    unmeasured = 0
    for s in docs.get("sleeps", []):
        stages = {stage: num(s.get(key)) for key, stage in GARMIN_STAGES.items()}
        if all(v is None for v in stages.values()):
            unmeasured += 1
            continue
        levels = [lvl for lvls in (s.get("sleepLevelsMap") or {}).values() for lvl in lvls or []]
        end_s = max([s["startTimeInSeconds"] + (s.get("durationInSeconds") or 0)] + [lvl["endTimeInSeconds"] for lvl in levels if lvl.get("endTimeInSeconds")])
        asleep = sum(v or 0 for v in stages.values())
        out.interval(s["startTimeInSeconds"] * US, end_s * US, _garmin_offset(s), "sleep.session", None, "s", "garmin", None,
                     {"asleep_s": float(asleep), "awake_s": s.get("awakeDurationInSeconds")})
        day = _garmin_day(s)
        if asleep < longest.get(day, -1):
            continue
        longest[day] = asleep
        dailies.put("sleep.duration", day, asleep / 60)
        for stage, seconds in stages.items():
            dailies.put(f"sleep.stage.{stage}.duration", day, None if seconds is None else seconds / 60)
        dailies.put("resp_rate.nightly", day, _garmin_respiration(s))
        dailies.put("sleep_score.garmin", day, num((s.get("overallSleepScore") or {}).get("value")))
    for a in docs.get("activities", []):
        start = a["startTimeInSeconds"] * US
        seconds = num(a.get("durationInSeconds")) or 0
        attrs = {"sport": slug(a.get("activityType") or "") or "unknown", "distance_m": num(a.get("distanceInMeters")),
                 "kcal": num(a.get("activeKilocalories")), "hr_avg": num(a.get("averageHeartRateInBeatsPerMinute")),
                 "hr_max": num(a.get("maxHeartRateInBeatsPerMinute")),
                 "ascent_m": _first(a, "totalElevationGainInMeters", "elevationGainInMeters")}
        device = f"Garmin {a['deviceName']}" if a.get("deviceName") else "Garmin"
        out.interval(start, start + int(seconds * US), _garmin_offset(a), "workout", seconds, "s", "garmin", device, attrs)
    dailies.emit(out, "garmin")
    warnings = [f"skipped {unmeasured} sleeps Garmin recorded no stages for"] if unmeasured else []
    return out.result("garmin", warnings, sleep_unmeasured_skipped=unmeasured)


BODYSPEC_TOTAL = {"lean_mass_kg": "lean_mass", "fat_mass_kg": "fat_mass", "bone_mass_kg": "bone_mass", "total_mass_kg": "weight"}
BODYSPEC_WHOLE = ("head", "trunk", "left_arm", "right_arm", "left_leg", "right_leg")


def _bodyspec_time(stamp: str, zone: str | None) -> tuple[int, int]:
    """BodySpec stamps a scan in its location's time, with or without the offset; the location's zone fills a missing one."""
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(zone) if zone else timezone.utc)
        except (ZoneInfoNotFoundError, ValueError):
            dt = dt.replace(tzinfo=timezone.utc)
    return to_us(dt), offset_min(dt)


def _bodyspec_total(composition: dict) -> dict:
    """The whole-body row, or the sum of the six regions that make up the whole body when BodySpec gave no total."""
    total = composition.get("total") or {}
    regions = composition.get("regions") or {}
    if total or not all(regions.get(r) for r in BODYSPEC_WHOLE):
        return total
    # A field any region lacks stays unknown rather than summing to a false total.
    parts = {k: [num(regions[r].get(k)) for r in BODYSPEC_WHOLE] for k in BODYSPEC_TOTAL}
    summed = {k: None if None in v else sum(v) for k, v in parts.items()}
    if summed["total_mass_kg"] and summed["fat_mass_kg"] is not None:
        summed["region_fat_pct"] = round(summed["fat_mass_kg"] / summed["total_mass_kg"] * 100, 2)
    return summed


def normalize_bodyspec(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """One DEXA scan per result: whole-body composition, bone density and visceral fat, all at the scan's own time."""
    out = Collector(reproductive=reproductive)
    for r in docs.get("results", []):
        info = r.get("scan_info") or {}
        stamp = info.get("acquire_time") or r.get("start_time")
        if not stamp:
            continue
        t, tz = _bodyspec_time(stamp, (r.get("location") or {}).get("timezone"))
        device = f"BodySpec {info['scanner_model']}" if info.get("scanner_model") else None
        values: dict[str, float | None] = {}
        total = _bodyspec_total(r.get("composition") or {})
        for field, kind in BODYSPEC_TOTAL.items():
            values[kind] = num(total.get(field))
        values["body_fat"] = num(total.get("region_fat_pct"))
        if values["weight"] is None:
            values["weight"] = num((info.get("patient_intake") or {}).get("weight_kg"))
        bone = (r.get("bone_density") or {}).get("total") or {}
        values["bone_density"] = num(bone.get("bone_mineral_density"))
        if values["bone_mass"] is None and num(bone.get("bone_mineral_content_g")) is not None:
            values["bone_mass"] = num(bone["bone_mineral_content_g"]) / 1000
        values["visceral_fat.mass"] = num((r.get("visceral_fat") or {}).get("vat_mass_kg"))
        units = _units()
        for kind, value in values.items():
            if value is not None:
                out.sample(t, tz, kind, value, units[kind], "bodyspec", device)
    return out.result("bodyspec", [])


# Dexcom and Nightscout's own client read an `sgv` below 39 as a sensor state code (no signal, warming up), not a reading.
NIGHTSCOUT_LOWEST = 39


def _ns_offset(doc: dict, fallback: int) -> int:
    """A document's minutes from UTC: Nightscout's `utcOffset`, else its `dateString`'s offset, else the fetch's own. A
    `Z` stamp is only UTC formatting, so it says nothing about where the person was."""
    if isinstance(doc.get("utcOffset"), (int, float)):
        return int(doc["utcOffset"])
    stamp = str(doc.get("dateString") or "")
    if not re.search(r"[+-]\d\d:?\d\d$", stamp):
        return fallback
    try:
        return parse_iso(stamp)[1]
    except ValueError:
        return fallback


def _ns_device(doc: dict) -> str | None:
    """The uploader's kind ("x_drip_dexcom_g6", "loop"); an uploader URL like `loop://Ana's iPhone` keeps only its scheme."""
    raw = str(doc.get("device") or "").split("://")[0]
    return slug(raw) or None


def normalize_nightscout(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    """CGM (`sgv`) and meter (`mbg`) entries as glucose readings; carbs from treatments as each local day's total, for
    the days in `days` only, since a day at a fetch's edge may be missing meals. Insulin has no type in the record yet."""
    out = Collector(reproductive=reproductive)
    known = sorted((int(d["date"]), int(d["utcOffset"])) for d in docs.get("entries", [])
                   if isinstance(d.get("date"), (int, float)) and isinstance(d.get("utcOffset"), (int, float)))
    fallback = known[-1][1] if known else 0
    seen: set[tuple[int, str | None]] = set()
    for e in docs.get("entries", []):
        kind, value = e.get("type"), num(e.get("sgv") if e.get("type") == "sgv" else e.get("mbg"))
        if kind not in ("sgv", "mbg") or value is None or value < NIGHTSCOUT_LOWEST or not isinstance(e.get("date"), (int, float)):
            continue
        t = int(e["date"]) * 1000
        device = "meter" if kind == "mbg" else _ns_device(e)
        if (t, device) in seen:
            continue
        seen.add((t, device))
        out.sample(t, _ns_offset(e, fallback), "glucose", value, "mg_dL", "nightscout", device)
    days = [(date.fromisoformat(w["start"]), date.fromisoformat(w["end"])) for w in docs.get("days", [])]
    carbs: dict[date, float] = {}
    insulin = 0
    ids: set[str] = set()
    for tr in docs.get("treatments", []):
        key = tr.get("_id")
        if (key and key in ids) or not tr.get("created_at"):
            continue
        ids.add(key)
        if (num(tr.get("insulin")) or 0) > 0:
            insulin += 1
        grams = num(tr.get("carbs"))
        if not grams or grams <= 0:
            continue
        t = parse_iso(str(tr["created_at"]).replace("Z", "+00:00"))[0]
        offset = _ns_offset(tr, fallback)
        if not offset and known:
            # Nightscout sets a treatment's utcOffset from its created_at, which Loop and AAPS send in UTC: 0 says nothing.
            i = bisect.bisect_left(known, (t // 1000,))
            offset = min(known[max(i - 1, 0):i + 1], key=lambda k: abs(k[0] - t // 1000))[1]
        day = local_day(t, offset)
        if any(a <= day <= b for a, b in days):
            carbs[day] = carbs.get(day, 0.0) + grams
    for day, grams in sorted(carbs.items()):
        out.daily(day, "nutrition.carbs", round(grams, 1), "g", "nightscout")
    warnings = [f"{insulin} insulin doses not kept: the record has no insulin type yet"] if insulin else []
    return out.result("nightscout", warnings, insulin_skipped=insulin)


NORMALIZERS: dict[str, Callable[[dict[str, list[dict]]], ImportResult]] = {
    "whoop": normalize_whoop,
    "withings": normalize_withings,
    "strava": normalize_strava,
    "polar": normalize_polar,
    "garmin": normalize_garmin,
    "bodyspec": normalize_bodyspec,
    "nightscout": normalize_nightscout,
}
