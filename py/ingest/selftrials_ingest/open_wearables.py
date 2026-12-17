"""Open Wearables' unified API as web/lib/sync/providers/open-wearables.ts fetches it: `sleep` and `workouts` sessions, `daily`
roll-ups per source and `samples` as taken, each record naming the vendor it came from. Every row keeps that vendor as its
stream (`withings.open_wearables`), so the vendor's rules, credit and deletion reach it and a direct connection outranks it."""

from __future__ import annotations

import re
from datetime import date

from .common import US, Collector, ImportResult, converter, local_day, num, parse_iso, slug
from .live import _Dailies

STREAM = "open_wearables"

DAILY = {"steps": "steps.total", "active_energy": "active_energy.total", "resting_heart_rate": "hr.resting"}
SAMPLES = {
    "weight": "weight", "body_fat_percentage": "body_fat", "lean_body_mass": "lean_mass", "blood_pressure_systolic": "bp.systolic",
    "blood_pressure_diastolic": "bp.diastolic", "heart_rate_variability_rmssd": "hrv.rmssd", "heart_rate_variability_sdnn": "hrv.sdnn",
    "oxygen_saturation": "spo2", "respiratory_rate": "resp_rate", "vo2_max": "vo2max", "body_temperature": "body_temp",
    "blood_glucose": "glucose",
}
STAGES = {"awake": "sleep.stage.awake", "light": "sleep.stage.light", "deep": "sleep.stage.deep", "rem": "sleep.stage.rem"}
# Open Wearables' unit names where they differ from the ones common.converter reads.
UNIT_NAMES = {"percent": "pct", "mg_dl": "mg_dL", "celsius": "degC", "brpm": "breaths_min", "ml_kg_min": "ml_kg_min"}
CANON = {"steps.total": "count", "active_energy.total": "kcal", "hr.resting": "bpm", "weight": "kg", "body_fat": "pct", "lean_mass": "kg",
         "bp.systolic": "mmHg", "bp.diastolic": "mmHg", "hrv.rmssd": "ms", "hrv.sdnn": "ms", "spo2": "pct", "resp_rate": "breaths_min",
         "vo2max": "ml_kg_min", "body_temp": "degC", "glucose": "mg_dL"}


def stream(doc: dict) -> str:
    """`<vendor>.open_wearables`; a record Open Wearables can't place, or worked out itself, is the server's own stream."""
    vendor = re.sub(r"[^a-z0-9_]", "", str((doc.get("source") or {}).get("provider") or "").strip().lower())
    return STREAM if vendor in ("", "unknown", "internal") else f"{vendor}.{STREAM}"


def _device(doc: dict) -> str | None:
    src = doc.get("source") or {}
    return src.get("device_name") or src.get("device") or None


def _at(stamp: str, zone: str | None) -> tuple[int, int]:
    """(UTC µs, offset minutes): the stamp's instant, on the clock `zone_offset` names when the server knows it."""
    us, tz = parse_iso(stamp.replace("Z", "+00:00"))
    return us, parse_iso(f"2000-01-01T00:00:00{zone}")[1] if zone else tz


def _value(kind: str, raw_unit: str, value) -> float | None:
    v = num(value)
    if v is None:
        return None
    unit = UNIT_NAMES.get(raw_unit, raw_unit)
    # A percentage some providers keep as a fraction: no one's blood oxygen or body fat is 1% or less.
    if unit == "pct" and 0 < v <= 1:
        v *= 100
    scale, offset = converter(unit, CANON[kind])
    return v * scale + offset


def normalize(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    out = Collector(reproductive=reproductive)
    dailies: dict[str, _Dailies] = {}
    skipped = {"unfinished nights": 0, "unknown units": 0}

    def put(src: str, kind: str, day: date, value: float | None) -> None:
        dailies.setdefault(src, _Dailies()).put(kind, day, value)

    longest: dict[tuple[str, date], float] = {}
    for s in docs.get("sleep", []):
        if not s.get("is_final", True):
            skipped["unfinished nights"] += 1
            continue
        src, dev = stream(s), _device(s)
        start, tz = _at(s["start_time"], s.get("zone_offset"))
        end, _ = _at(s["end_time"], s.get("zone_offset"))
        asleep = num(s.get("sleep_duration_seconds"))
        stages = s.get("stages") or {}
        attrs = {"nap": bool(s.get("is_nap")), "asleep_s": asleep, "in_bed_s": num(s.get("time_in_bed_seconds")),
                 "awake_s": None if stages.get("awake_minutes") is None else stages["awake_minutes"] * 60, "ow_id": s.get("id")}
        out.interval(start, end, tz, "sleep.session", None, "s", src, dev, attrs)
        for st in s.get("sleep_stage_intervals") or []:
            kind = STAGES.get(st.get("stage"))
            if kind:
                a, _ = _at(st["start_time"], s.get("zone_offset"))
                b, _ = _at(st["end_time"], s.get("zone_offset"))
                out.interval(a, b, tz, kind, (b - a) / US, "s", src, dev)
        if s.get("is_nap") or asleep is None:
            continue
        day = local_day(end, tz)
        if asleep < longest.get((src, day), -1):
            continue
        longest[(src, day)] = asleep
        put(src, "sleep.duration", day, asleep / 60)
        put(src, "sleep.stage.deep.duration", day, num(stages.get("deep_minutes")))
        put(src, "sleep.stage.rem.duration", day, num(stages.get("rem_minutes")))
        put(src, "sleep.stage.light.duration", day, num(stages.get("light_minutes")))
        put(src, "sleep.efficiency", day, num(s.get("efficiency_percent")))

    for w in docs.get("workouts", []):
        start, tz = _at(w["start_time"], w.get("zone_offset"))
        end, _ = _at(w["end_time"], w.get("zone_offset"))
        attrs = {"sport": slug(w.get("type") or "") or "unknown", "kcal": num(w.get("calories_kcal")),
                 "distance_m": num(w.get("distance_meters")), "hr_avg": num(w.get("avg_heart_rate_bpm")),
                 "hr_max": num(w.get("max_heart_rate_bpm")), "ascent_m": num(w.get("elevation_gain_meters")),
                 "steps": num(w.get("steps_count")), "ow_id": w.get("id")}
        out.interval(start, end, tz, "workout", (end - start) / US, "s", stream(w), _device(w), attrs)

    for r in docs.get("daily", []):
        kind = DAILY.get(r.get("type"))
        if not kind:
            continue
        try:
            value = _value(kind, r.get("unit") or "", r.get("value"))
        except ValueError:
            skipped["unknown units"] += 1
            continue
        t, tz = _at(r["timestamp"], r.get("zone_offset"))
        put(stream(r), kind, local_day(t, tz), value)

    for r in docs.get("samples", []):
        kind = SAMPLES.get(r.get("type"))
        if not kind:
            continue
        try:
            value = _value(kind, r.get("unit") or "", r.get("value"))
        except ValueError:
            skipped["unknown units"] += 1
            continue
        if value is not None:
            t, tz = _at(r["timestamp"], r.get("zone_offset"))
            out.sample(t, tz, kind, value, CANON[kind], stream(r), _device(r))

    for src, d in sorted(dailies.items()):
        d.emit(out, src)
    warnings = [f"{n} {what} left for a later sync" if what.startswith("unfinished") else f"{n} readings in {what} left out"
                for what, n in skipped.items() if n]
    return out.result(STREAM, warnings, **{k.replace(" ", "_"): v for k, v in skipped.items()})
