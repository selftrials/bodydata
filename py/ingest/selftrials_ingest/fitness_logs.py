"""Self-hosted fitness logs read from a member's own server (wger, SparkyFitness), written through the same helpers as
Hevy's sessions, Cronometer's food days and openScale's body measures. Only what the member logged by hand comes in: data
these apps copy from watches and phones stays with that maker's own connection and its data rules, and never doubles."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from selftrials_core import schema

from .common import Collector, ImportResult, converter, local_day, num, parse_iso, slug, to_us
from .known_files import Lifts, body_samples, food_day, strength_sessions

KG_PER_LB = converter("lb", "kg")[0]


def _num(value) -> float | None:
    """A JSON number or a decimal written as a string ("80.00"); anything else is None."""
    try:
        return num(value)
    except (TypeError, ValueError):
        return None


def _canonical(kind: str, value: float | None, unit: str | None) -> float | None:
    """`value` in `kind`'s registry unit, read from `unit` (the type's own unit when none is given); None if unreadable."""
    if value is None:
        return None
    target = schema.registry().types[kind].unit
    try:
        scale, offset = converter((unit or target).strip(), target)
    except ValueError:
        return None
    return value * scale + offset


def _skipped(n: int, one: str, many: str) -> list[str]:
    what = f"{n} {one}" if n == 1 else f"{n} {many}"
    return [f"left out {what} that came from a watch or phone app: connect that app itself to bring them in"] if n else []


# --- wger ----------------------------------------------------------------------------------------------------------

# wger's metric types; resting heart rate is a day's value, the rest readings at their own time.
WGER_SAMPLES = {"body_weight": "weight", "body_fat": "body_fat", "lean_body_mass": "lean_mass", "heart_rate": "hr",
                "blood_pressure_systolic": "bp.systolic", "blood_pressure_diastolic": "bp.diastolic", "blood_oxygen": "spo2"}
WGER_HAND = {"user", None, ""}
# Nutrients per 100 g as wger keeps them: energy in kcal, every other one in grams.
WGER_FOOD = {"energy": ("nutrition.energy", 1.0), "protein": ("nutrition.protein", 1.0), "carbohydrates": ("nutrition.carbs", 1.0),
             "carbohydrates_sugar": ("nutrition.sugar", 1.0), "fat": ("nutrition.fat", 1.0), "fiber": ("nutrition.fiber", 1.0),
             "sodium": ("nutrition.sodium", 1000.0)}


def _wger_measures(out: Collector, docs: dict) -> int:
    categories = {c["id"]: c for c in docs.get("measurement_category", [])}
    resting: dict[date, float] = {}
    others = 0
    for m in sorted(docs.get("measurement", []), key=lambda m: m.get("date") or ""):
        category = categories.get(m.get("category")) or {}
        metric = category.get("metric_type")
        if metric not in WGER_SAMPLES and metric != "resting_heart_rate":
            continue
        if m.get("source") not in WGER_HAND:
            others += 1
            continue
        t, off = parse_iso(m["date"])
        unit = (m.get("extra_data") or {}).get("unit") or category.get("unit")
        if metric == "resting_heart_rate":
            if (value := _canonical("hr.resting", _num(m.get("value")), unit)) is not None:
                resting[local_day(t, off)] = value
            continue
        kind = WGER_SAMPLES[metric]
        body_samples(out, t, off, {kind: _canonical(kind, _num(m.get("value")), unit)}, "wger")
    for day, bpm in sorted(resting.items()):
        out.daily(day, "hr.resting", bpm, "bpm", "wger")
    return others


def _wger_workouts(out: Collector, docs: dict) -> None:
    """Logged sets summed per training session; sets logged outside a session make one session for their day, with no
    length since wger records none for them."""
    weight_units = {u["id"]: (u.get("name") or "").strip().lower() for u in docs.get("weight_unit", [])}
    rep_units = {u["id"]: u.get("unit_type") for u in docs.get("repetition_unit", [])}
    sessions = {s["id"]: s for s in docs.get("workoutsession", [])}
    groups: dict[object, list[tuple[int, int, dict]]] = defaultdict(list)
    for log in docs.get("workoutlog", []):
        t, off = parse_iso(log["date"])
        key = log.get("session") if log.get("session") in sessions else ("day", local_day(t, off))
        groups[key].append((t, off, log))
    timed = []
    for key, logs in groups.items():
        lifts = Lifts()
        for _, _, log in logs:
            reps = _num(log.get("repetitions")) if rep_units.get(log.get("repetitions_unit"), "REPETITIONS") == "REPETITIONS" else None
            weight = _num(log.get("weight"))
            unit = weight_units.get(log.get("weight_unit"), "kg")
            kg = weight if unit == "kg" else weight * KG_PER_LB if unit == "lb" and weight is not None else None
            lifts.add(reps, kg)
        session = sessions.get(key) if not isinstance(key, tuple) else None
        first = min(logs, key=lambda x: x[0])
        if session and session.get("datetime_start"):
            t0, off = parse_iso(session["datetime_start"])
            t1 = parse_iso(session["datetime_end"])[0] if session.get("datetime_end") else max(x[0] for x in logs)
        else:
            t0, off, t1 = first[0], first[1], None
        timed.append((t0, t1, off, lifts))
    strength_sessions(out, timed, "wger")


def _wger_food(out: Collector, docs: dict) -> None:
    ingredients = {i["id"]: i for i in docs.get("ingredient", [])}
    grams = {u["id"]: _num(u.get("gram")) for u in docs.get("ingredientweightunit", [])}
    days: dict[date, dict[str, float]] = defaultdict(dict)
    for entry in docs.get("nutritiondiary", []):
        food = ingredients.get(entry.get("ingredient"))
        amount = _num(entry.get("amount"))
        per = grams.get(entry.get("weight_unit"), None) if entry.get("weight_unit") else 1.0
        if not food or amount is None or per is None:
            continue
        t, off = parse_iso(entry["datetime"])
        eaten = amount * per
        totals = days[local_day(t, off)]
        for field, (kind, scale) in WGER_FOOD.items():
            if (per100 := _num(food.get(field))) is not None:
                totals[kind] = totals.get(kind, 0.0) + per100 * eaten / 100 * scale
    for day in sorted(days):
        food_day(out, day, days[day], "wger")


def normalize_wger(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    out = Collector(reproductive=reproductive)
    others = _wger_measures(out, docs)
    _wger_workouts(out, docs)
    _wger_food(out, docs)
    return out.result("wger", _skipped(others, "body reading", "body readings"))


# --- SparkyFitness -------------------------------------------------------------------------------------------------

# What SparkyFitness itself counts as made by the member (its USER_ORIGINATED_SOURCES), tags compared in lower case.
SPARKY_HAND = {"manual", "sparky", "workout preset", "workout plan", ""}
# A daily calorie row Apple Health or a watch keeps beside the workouts, never a workout itself.
SPARKY_DAY_CALORIES = "Active Calories"
# Row sources that mean the row was logged as part of a workout session, for builds whose rows don't carry the session.
SPARKY_SESSION = {"workout preset", "workout plan"}
# Nutrients as a food entry snapshots them for one serving, in SparkyFitness's own units.
SPARKY_FOOD = {"calories": "nutrition.energy", "protein": "nutrition.protein", "carbs": "nutrition.carbs", "fat": "nutrition.fat",
               "dietary_fiber": "nutrition.fiber", "sugars": "nutrition.sugar", "sodium": "nutrition.sodium",
               "caffeine_mg": "nutrition.caffeine", "alcohol_g": "nutrition.alcohol"}


def _zone(name: str | None) -> ZoneInfo | None:
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _sparky_time(day: str, clock: str | None, zone: ZoneInfo | None) -> tuple[int, int]:
    """An entry's local date and wall-clock time in its zone; noon when it has no time, UTC when no zone is known."""
    at = time.fromisoformat(clock[:8]) if clock else time(12)
    dt = datetime.combine(date.fromisoformat(day[:10]), at).replace(tzinfo=zone or timezone.utc)
    return to_us(dt), int(dt.utcoffset().total_seconds() // 60)


def _sparky_food(out: Collector, docs: dict) -> None:
    days: dict[date, dict[str, float]] = defaultdict(dict)
    for e in docs.get("food_entries", []):
        quantity, serving = _num(e.get("quantity")), _num(e.get("serving_size"))
        if quantity is None or not serving or not e.get("entry_date"):
            continue
        totals = days[date.fromisoformat(e["entry_date"][:10])]
        for field, kind in SPARKY_FOOD.items():
            if (value := _num(e.get(field))) is not None:
                totals[kind] = totals.get(kind, 0.0) + value * quantity / serving
    for day in sorted(days):
        food_day(out, day, days[day], "sparkyfitness")
    for w in docs.get("water_intake", []):
        if (ml := _num(w.get("water_ml"))) and w.get("entry_date"):
            out.daily(date.fromisoformat(w["entry_date"][:10]), "nutrition.water", ml, "ml", "sparkyfitness")


def _sparky_body(out: Collector, docs: dict, zone: ZoneInfo | None) -> None:
    """A check-in is one day's measures, stamped at noon since SparkyFitness keeps no time for it; all of them metric. Its
    steps and resting heart rate are left out: watch syncs write them into the same row, which records no source."""
    for c in docs.get("check_in", []):
        if not c.get("entry_date"):
            continue
        t, off = _sparky_time(c["entry_date"], None, zone)
        body_samples(out, t, off, {
            "weight": _num(c.get("weight")), "body_fat": _num(c.get("body_fat_percentage")), "muscle_mass": _num(c.get("muscle_mass_kg")),
            "bone_mass": _num(c.get("bone_mass_kg")), "body_water": _num(c.get("body_water_percentage")),
        }, "sparkyfitness")


def _by_hand(*sources) -> bool:
    return all((s or "").strip().lower() in SPARKY_HAND for s in sources)


def _sparky_planned(e: dict) -> bool:
    """A workout-plan row nobody has started yet, by SparkyFitness's own isPlannedEntryRow."""
    session = e.get("session")
    if isinstance(session, dict):
        sets = session.get("sets") or []
        if session.get("edited") or any(s.get("started_at") for s in sets):
            return False
        planned = (session.get("source") or "").strip().lower() == "workout plan" or session.get("has_plan_assignment")
        return bool(planned) and not session.get("finished_at") and not any(s.get("completed_at") for s in sets)
    began = any(s.get("completed_at") or s.get("started_at") for s in e.get("sets") or [])
    return (e.get("exercise_source") or "").strip().lower() == "workout plan" and not e.get("edited") and not began


def _sparky_workouts(out: Collector, docs: dict, zone: ZoneInfo | None) -> int:
    """A day's entries from workout sessions make one session, since a row doesn't name its session; any other entry is a
    workout of its own. Sets with reps count as lifts, warm-ups left out as Hevy's are."""
    others = 0
    groups: dict[str, list[dict]] = defaultdict(list)
    for e in docs.get("exercise_entries", []):
        session = e.get("session") if isinstance(e.get("session"), dict) else None
        if e.get("exercise_name") == SPARKY_DAY_CALORIES or _sparky_planned(e) or not e.get("entry_date"):
            continue
        if not _by_hand(e.get("exercise_source"), *([session.get("source")] if session else [])):
            others += 1
            continue
        in_session = session or (e.get("exercise_source") or "").strip().lower() in SPARKY_SESSION
        groups[f"s:{e['entry_date']}" if in_session else f"e:{e.get('id')}"].append(e)
    strength = []
    for entries in groups.values():
        first = min(entries, key=lambda e: (e.get("entry_time") or "", str(e.get("id") or "")))
        t0, off = _sparky_time(first["entry_date"], first.get("entry_time"), zone)
        seconds = sum((_num(e.get("duration_minutes")) or 0) * 60 for e in entries)
        sets = [s for e in entries for s in (e.get("sets") or []) if _num(s.get("reps"))]
        if sets:
            lifts = Lifts()
            for s in sets:
                if not (s.get("set_type") or "").strip().lower().startswith("warm"):
                    lifts.add(_num(s.get("reps")), _num(s.get("weight")))
            strength.append((t0, t0 + int(seconds * 1e6) if seconds else None, off, lifts))
            continue
        kcal = sum(_num(e.get("calories_applied")) or _num(e.get("calories_burned")) or 0 for e in entries)
        km = sum(_num(e.get("distance")) or 0 for e in entries)
        attrs = {"sport": slug(first.get("exercise_category") or first.get("exercise_name") or "") or "workout",
                 "kcal": kcal or None, "distance_m": km * 1000 or None, "hr_avg": _num(first.get("avg_heart_rate"))}
        out.interval(t0, t0 + int(seconds * 1e6), off, "workout", seconds or None, "s", "sparkyfitness", None, attrs)
    strength_sessions(out, strength, "sparkyfitness")
    return others


def _sparky_sleep(out: Collector, docs: dict) -> int:
    others = 0
    for s in docs.get("sleep_entries", []):
        if not _by_hand(s.get("source")):
            others += 1
            continue
        if not s.get("bedtime") or not s.get("wake_time"):
            continue
        start, _ = parse_iso(s["bedtime"].replace("Z", "+00:00"))
        end, _ = parse_iso(s["wake_time"].replace("Z", "+00:00"))
        off = int(_num(s.get("record_utc_offset_minutes")) or 0)
        asleep = _num(s.get("duration_in_seconds"))
        out.interval(start, max(start, end), off, "sleep.session", None, "s", "sparkyfitness", None, {"asleep_s": asleep})
        if asleep:
            out.daily(local_day(end, off), "sleep.duration", asleep / 60, "min", "sparkyfitness")
    return others


def normalize_sparkyfitness(docs: dict[str, list[dict]], reproductive: bool = False) -> ImportResult:
    out = Collector(reproductive=reproductive)
    zone = _zone(next((p.get("timezone") for p in docs.get("preferences", []) if p.get("timezone")), None))
    _sparky_food(out, docs)
    _sparky_body(out, docs, zone)
    workouts = _sparky_workouts(out, docs, zone)
    nights = _sparky_sleep(out, docs)
    return out.result("sparkyfitness", _skipped(workouts, "workout", "workouts") + _skipped(nights, "night", "nights"))


NORMALIZERS: dict[str, Callable[[dict[str, list[dict]], bool], ImportResult]] = {
    "wger": normalize_wger,
    "sparkyfitness": normalize_sparkyfitness,
}
