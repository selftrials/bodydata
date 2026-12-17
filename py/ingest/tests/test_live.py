import copy
import json
from datetime import datetime, timezone

import pytest

from conftest import FIXTURES, daily, rows
from selftrials_core import schema
from selftrials_ingest import garmin, sync

LIVE = FIXTURES / "live"


def load(provider: str) -> dict:
    return json.loads((LIVE / f"{provider}.json").read_text())


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)


@pytest.fixture(scope="module")
def whoop():
    return sync.normalize("whoop", {k: v["records"] for k, v in load("whoop").items()})


def test_whoop_tables_are_valid(whoop):
    for shape, table in whoop.tables.items():
        schema.validate(shape, table)


def test_whoop_recovery_lands_on_the_wake_day(whoop):
    d = daily(whoop, "whoop")
    assert d[("recovery.whoop", "2026-01-05")] == 67
    assert d[("hr.resting", "2026-01-05")] == 52
    assert d[("hrv.rmssd.nightly", "2026-01-05")] == 61.6
    assert d[("spo2.nightly", "2026-01-05")] == 95.7
    assert d[("skin_temp.nightly", "2026-01-05")] == 33.7


def test_whoop_sleep_stages_convert_from_milliseconds(whoop):
    d = daily(whoop, "whoop")
    assert d[("sleep.duration", "2026-01-05")] == 420
    assert d[("sleep.stage.deep.duration", "2026-01-05")] == 100
    assert d[("sleep.stage.rem.duration", "2026-01-05")] == 110
    assert d[("sleep.stage.light.duration", "2026-01-05")] == 210
    assert d[("sleep.efficiency", "2026-01-05")] == 93.3
    assert d[("sleep_performance.whoop", "2026-01-05")] == 91
    assert d[("resp_rate.nightly", "2026-01-05")] == 15.2


def test_whoop_strain_and_steps_belong_to_the_cycle_day(whoop):
    d = daily(whoop, "whoop")
    assert d[("strain.whoop", "2026-01-05")] == 12.8
    assert d[("steps.total", "2026-01-05")] == 11204


def test_whoop_unscored_records_add_no_scores(whoop):
    d = daily(whoop, "whoop")
    assert not [k for k in d if k[1] == "2026-01-06"]
    pending = rows(whoop, "interval", type="sleep.session", start=utc("2026-01-06T03:55:00Z"))
    assert json.loads(pending[0]["attrs"])["pending"] is True


def test_whoop_naps_are_sessions_but_not_the_night(whoop):
    sessions = rows(whoop, "interval", type="sleep.session")
    naps = [s for s in sessions if json.loads(s["attrs"]).get("nap")]
    assert len(sessions) == 3 and len(naps) == 1
    assert all(s["tz_offset_min"] == -300 for s in sessions)


def test_whoop_workout_keeps_sport_energy_and_distance(whoop):
    [w] = rows(whoop, "interval", type="workout")
    assert w["value"] == 2700
    attrs = json.loads(w["attrs"])
    assert attrs["sport"] == "running"
    assert attrs["kcal"] == pytest.approx(353.73, abs=0.01)
    assert attrs["distance_m"] == 7240.5 and attrs["strain_whoop"] == 8.2 and attrs["hr_avg"] == 148


@pytest.fixture(scope="module")
def withings():
    return sync.normalize("withings", load("withings"))


def test_withings_measures_decode_value_times_ten_to_the_unit(withings):
    [w] = rows(withings, "sample", type="weight")
    assert w["value"] == pytest.approx(72.35)
    assert w["t"] == utc("2026-01-05T11:00:00Z") and w["tz_offset_min"] == -300 and w["device"] == "Withings Body+"
    [fat] = rows(withings, "sample", type="body_fat")
    assert fat["value"] == pytest.approx(18.32)


def test_withings_blood_pressure_and_pulse(withings):
    assert rows(withings, "sample", type="bp.systolic")[0]["value"] == 118
    assert rows(withings, "sample", type="bp.diastolic")[0]["value"] == 76
    assert rows(withings, "sample", type="hr")[0]["value"] == 61


def test_withings_goals_are_not_measurements(withings):
    assert len(rows(withings, "sample", type="weight")) == 1


def test_withings_sleep_summary_uses_the_main_sleep_of_each_date(withings):
    d = daily(withings, "withings")
    assert d[("sleep.duration", "2026-01-05")] == 420
    assert d[("sleep.stage.deep.duration", "2026-01-05")] == 90
    assert d[("sleep.latency", "2026-01-05")] == 12
    assert d[("sleep.efficiency", "2026-01-05")] == 86
    assert d[("hr.resting", "2026-01-05")] == 49
    assert d[("resp_rate.nightly", "2026-01-05")] == 14
    assert len(rows(withings, "interval", type="sleep.session")) == 2


def test_withings_activity(withings):
    d = daily(withings, "withings")
    assert d[("steps.total", "2026-01-05")] == 8412
    assert d[("active_energy.total", "2026-01-05")] == 412.6


@pytest.fixture(scope="module")
def strava():
    return sync.normalize("strava", load("strava"))


def test_strava_activities_become_workouts_in_local_time(strava):
    run, ride = sorted(rows(strava, "interval", type="workout"), key=lambda r: r["start"])
    assert run["start"] == utc("2026-01-05T17:15:00Z") and run["end"] == utc("2026-01-05T18:00:00Z")
    assert run["value"] == 2700 and run["tz_offset_min"] == -300 and run["device"] == "Garmin Forerunner 265"
    attrs = json.loads(run["attrs"])
    assert attrs == {"sport": "run", "distance_m": 8046.7, "moving_s": 2580, "hr_avg": 151.3, "hr_max": 178,
                     "ascent_m": 41.2, "strava_id": "900000000000001"}
    assert json.loads(ride["attrs"])["sport"] == "ride"
    assert ride["tz_offset_min"] == -300


def test_strava_keeps_names_and_routes_out_of_the_record(strava):
    text = json.dumps([r["attrs"] for r in rows(strava, "interval")])
    assert "Sam" not in text and "polyline" not in text
    assert not rows(strava, "interval", type="route")


@pytest.fixture(scope="module")
def polar():
    return sync.normalize("polar", load("polar"))


def test_polar_tables_are_valid(polar):
    for shape, table in polar.tables.items():
        schema.validate(shape, table)


def test_polar_sleep_is_time_asleep_on_polars_date(polar):
    d = daily(polar, "polar")
    assert d[("sleep.duration", "2026-01-05")] == 420
    assert d[("sleep.stage.deep.duration", "2026-01-05")] == 100
    assert d[("sleep.stage.rem.duration", "2026-01-05")] == 110
    assert d[("sleep.stage.light.duration", "2026-01-05")] == 210
    assert d[("sleep_score.polar", "2026-01-05")] == 81
    assert not [k for k in d if k[1] == "2026-01-04"]


def test_polar_hypnogram_becomes_stage_intervals_across_midnight(polar):
    night = [r for r in rows(polar, "interval") if r["type"].startswith("sleep.stage.") and r["start"] < utc("2026-01-05T12:00:00Z")]
    stages = sorted(((r["type"].removeprefix("sleep.stage."), r["start"], r["end"]) for r in night), key=lambda s: s[1])
    # 03:30-03:45 is code 5 (unknown) and leaves a gap rather than a stage.
    assert stages == [
        ("light", utc("2026-01-05T04:10:00Z"), utc("2026-01-05T04:40:00Z")),
        ("deep", utc("2026-01-05T04:40:00Z"), utc("2026-01-05T06:20:00Z")),
        ("light", utc("2026-01-05T06:20:00Z"), utc("2026-01-05T08:30:00Z")),
        ("rem", utc("2026-01-05T08:45:00Z"), utc("2026-01-05T10:35:00Z")),
        ("light", utc("2026-01-05T10:35:00Z"), utc("2026-01-05T11:20:00Z")),
        ("awake", utc("2026-01-05T11:20:00Z"), utc("2026-01-05T11:40:00Z")),
    ]
    assert {r["tz_offset_min"] for r in night} == {-300}


def test_polar_heart_rate_samples_land_at_their_utc_instants(polar):
    hr = rows(polar, "sample", type="hr")
    assert sorted((r["t"], r["value"]) for r in hr) == [
        (utc("2026-01-05T04:15:00Z"), 62), (utc("2026-01-05T05:15:00Z"), 55),
        (utc("2026-01-05T07:15:00Z"), 52), (utc("2026-01-05T19:05:00Z"), 61),
    ]
    assert {(r["tz_offset_min"], r["source"]) for r in hr} == {(-300, "polar")}


def test_polar_a_second_shorter_sleep_is_a_session_but_not_the_night(polar):
    sessions = sorted(rows(polar, "interval", type="sleep.session"), key=lambda r: r["start"])
    assert [(s["start"], s["end"]) for s in sessions] == [
        (utc("2026-01-05T04:10:00Z"), utc("2026-01-05T11:40:00Z")), (utc("2026-01-05T19:00:00Z"), utc("2026-01-05T19:40:00Z")),
    ]
    assert [json.loads(s["attrs"]) for s in sessions] == [
        {"asleep_s": 25200, "awake_s": 1800, "polar_date": "2026-01-05"}, {"asleep_s": 2100, "awake_s": 300, "polar_date": "2026-01-05"},
    ]
    assert daily(polar, "polar")[("sleep_score.polar", "2026-01-05")] == 81


def test_polar_nightly_recharge(polar):
    d = daily(polar, "polar")
    assert d[("hrv.rmssd.nightly", "2026-01-05")] == 61
    assert d[("resp_rate.nightly", "2026-01-05")] == 14.6
    assert d[("nightly_recharge.polar", "2026-01-05")] == 4
    assert d[("ans_charge.polar", "2026-01-05")] == 3.2


def test_polar_daily_activity_lands_on_its_start_day(polar):
    d = daily(polar, "polar")
    assert d[("steps.total", "2026-01-05")] == 9876
    assert d[("active_energy.total", "2026-01-05")] == 612


def test_polar_exercise_becomes_a_workout_in_local_time(polar):
    [w] = rows(polar, "interval", type="workout")
    assert w["start"] == utc("2026-01-05T17:15:00Z") and w["end"] == utc("2026-01-05T18:00:30Z")
    assert w["value"] == 2730 and w["tz_offset_min"] == -300 and w["device"] == "Polar Vantage V3"
    assert json.loads(w["attrs"]) == {"sport": "running", "polar_sport": "RUNNING", "kcal": 512, "distance_m": 8046.7, "hr_avg": 148,
                                      "hr_max": 176, "training_load_polar": 96.4, "polar_id": "aQlC83"}


@pytest.fixture(scope="module")
def garmin_push():
    return sync.normalize("garmin", load("garmin"))


def test_garmin_tables_are_valid(garmin_push):
    for shape, table in garmin_push.tables.items():
        schema.validate(shape, table)


def test_garmin_dailies(garmin_push):
    d = daily(garmin_push, "garmin")
    assert d[("steps.total", "2026-01-05")] == 10234 and d[("steps.total", "2026-01-06")] == 8012
    assert d[("active_energy.total", "2026-01-05")] == 512 and d[("active_energy.total", "2026-01-06")] == 455
    assert d[("hr.resting", "2026-01-05")] == 49 and d[("hr.resting", "2026-01-06")] == 51


def test_garmin_body_battery_is_the_days_peak_from_either_summary(garmin_push):
    d = daily(garmin_push, "garmin")
    # The daily summary says 83, its stress details reach 86; the next day has only stress details, dated by their offset.
    assert d[("body_battery.garmin", "2026-01-05")] == 86
    assert d[("body_battery.garmin", "2026-01-06")] == 72


def test_garmin_sleep_becomes_the_nights_dailies(garmin_push):
    d = daily(garmin_push, "garmin")
    assert d[("sleep.duration", "2026-01-05")] == 445
    assert d[("sleep.stage.deep.duration", "2026-01-05")] == 90
    assert d[("sleep.stage.light.duration", "2026-01-05")] == 260
    assert d[("sleep.stage.rem.duration", "2026-01-05")] == 95
    assert d[("sleep_score.garmin", "2026-01-05")] == 81
    assert d[("sleep.duration", "2026-01-06")] == 450 and d[("sleep_score.garmin", "2026-01-06")] == 77


def test_garmin_nightly_respiration_reads_either_field(garmin_push):
    d = daily(garmin_push, "garmin")
    assert d[("resp_rate.nightly", "2026-01-05")] == pytest.approx(14.0)
    assert d[("resp_rate.nightly", "2026-01-06")] == 15.2


def test_garmin_sleep_with_no_stages_is_skipped(garmin_push):
    assert garmin_push.stats["sleep_unmeasured_skipped"] == 1
    assert not [k for k in daily(garmin_push, "garmin") if k[1] == "2026-01-07"]
    assert len(rows(garmin_push, "interval", type="sleep.session")) == 2


def test_garmin_session_ends_at_the_last_stage_and_matches_the_exports(garmin_push, garmin_export):
    first, second = sorted(rows(garmin_push, "interval", type="sleep.session"), key=lambda r: r["start"])
    assert first["start"] == utc("2026-01-05T04:12:00Z") and first["end"] == utc("2026-01-05T11:40:00Z")
    assert second["end"] == utc("2026-01-06T12:15:00Z")
    assert json.loads(first["attrs"]) == {"asleep_s": 26700, "awake_s": 2160}
    [exported] = rows(garmin.import_garmin(garmin_export), "interval", type="sleep.session")
    key = ("start", "end", "tz_offset_min", "type", "source", "device", "attrs")
    assert {k: first[k] for k in key} == {k: exported[k] for k in key}


def test_garmin_activities_become_workouts_without_their_names(garmin_push):
    run, ride = sorted(rows(garmin_push, "interval", type="workout"), key=lambda r: r["start"])
    assert run["start"] == utc("2026-01-05T17:00:00Z") and run["end"] == utc("2026-01-05T17:30:00Z")
    assert run["value"] == 1800 and run["tz_offset_min"] == -300 and run["device"] == "Garmin Forerunner 965"
    assert json.loads(run["attrs"]) == {"sport": "running", "distance_m": 5012.34, "kcal": 410, "hr_avg": 148, "hr_max": 171, "ascent_m": 32.0}
    assert ride["device"] == "Garmin"
    assert json.loads(ride["attrs"])["sport"] == "road_biking" and json.loads(ride["attrs"])["ascent_m"] == 210.0
    text = json.dumps([r["attrs"] for r in rows(garmin_push, "interval")])
    assert "Sam" not in text and "Evening ride" not in text


def test_garmin_writes_only_types_the_export_importer_writes(garmin_push, garmin_export):
    assert set(garmin_push.stats["types"]) <= set(garmin.import_garmin(garmin_export).stats["types"])


@pytest.fixture(scope="module")
def bodyspec():
    return sync.normalize("bodyspec", load("bodyspec"))


def scan(result, at: str) -> dict[str, float]:
    return {r["type"]: r["value"] for r in rows(result, "sample", source="bodyspec") if r["t"] == utc(at)}


def test_bodyspec_tables_are_valid(bodyspec):
    for shape, table in bodyspec.tables.items():
        schema.validate(shape, table)


def test_bodyspec_scan_lands_at_its_acquire_time_in_the_locations_zone(bodyspec):
    values = scan(bodyspec, "2026-06-02T08:41:00-07:00")
    assert values == {"weight": 79.9, "body_fat": 20.28, "lean_mass": 60.4, "fat_mass": 16.2, "bone_mass": 3.3,
                      "bone_density": 1.287, "visceral_fat.mass": 0.48}
    [r] = rows(bodyspec, "sample", type="weight", t=utc("2026-06-02T08:41:00-07:00"))
    assert r["tz_offset_min"] == -420 and r["device"] == "BodySpec GE Lunar iDXA" and r["unit"] == "kg"
    [b] = rows(bodyspec, "sample", type="bone_density")
    assert b["unit"] == "g_cm2"


def test_bodyspec_regions_stand_in_only_for_a_missing_whole_body_total(bodyspec):
    values = scan(bodyspec, "2025-11-20T17:05:00-05:00")
    assert values["weight"] == pytest.approx(80.6) and values["fat_mass"] == pytest.approx(17.8)
    assert values["lean_mass"] == pytest.approx(59.7) and values["bone_mass"] == pytest.approx(3.1)
    assert values["body_fat"] == pytest.approx(22.08)
    assert "bone_density" not in values and "visceral_fat.mass" not in values
    # Regional figures never become samples of their own: one value per type per scan.
    assert len(rows(bodyspec, "sample", type="lean_mass")) == 2


def test_bodyspec_region_sum_leaves_out_a_field_any_region_lacks_and_survives_an_unknown_zone():
    docs = copy.deepcopy(load("bodyspec"))
    [r] = [x for x in docs["results"] if x["result_id"] == "r-2025-11-20"]
    del r["composition"]["regions"]["head"]["bone_mass_kg"]
    r["start_time"], r["location"]["timezone"] = "2025-11-20T17:05:00", "Mars/Olympus"
    values = {x["type"]: x["value"] for x in rows(sync.normalize("bodyspec", docs), "sample") if x["t"] == utc("2025-11-20T17:05:00Z")}
    assert "bone_mass" not in values and values["lean_mass"] == pytest.approx(59.7) and values["weight"] == pytest.approx(80.6)


@pytest.fixture(scope="module")
def nightscout():
    return sync.normalize("nightscout", load("nightscout"))


def test_nightscout_tables_are_valid(nightscout):
    for shape, table in nightscout.tables.items():
        schema.validate(shape, table)


def test_nightscout_readings_become_glucose_once_each(nightscout):
    got = {(r["t"], r["device"]): r["value"] for r in rows(nightscout, "sample", type="glucose")}
    assert got == {
        (utc("2026-12-09T08:05:00-05:00"), "x_drip_dexcom_g6"): 131,
        (utc("2026-12-09T08:00:00-05:00"), "x_drip_dexcom_g6"): 124,
        (utc("2026-12-08T23:30:00-05:00"), "loop"): 98,
        (utc("2026-12-08T12:10:00-05:00"), "meter"): 140,
        (utc("2026-12-08T06:00:00-05:00"), "share2"): 88,
    }
    assert {r["unit"] for r in rows(nightscout, "sample")} == {"mg_dL"}


def test_nightscout_keeps_each_readings_offset_and_borrows_one_for_a_utc_stamp(nightscout):
    offsets = {r["device"]: r["tz_offset_min"] for r in rows(nightscout, "sample", type="glucose")}
    assert offsets["share2"] == -300 and offsets["x_drip_dexcom_g6"] == -300


def test_nightscout_carbs_total_each_local_day_inside_the_window_only(nightscout):
    d = daily(nightscout, "nightscout")
    assert d[("nutrition.carbs", "2026-12-08")] == 35
    assert d[("nutrition.carbs", "2026-12-09")] == 45
    assert ("nutrition.carbs", "2026-12-10") not in d


def test_nightscout_counts_the_insulin_it_cannot_keep(nightscout):
    assert nightscout.stats["insulin_skipped"] == 4
    assert not rows(nightscout, "interval")
