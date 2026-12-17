import json
import zipfile
from collections import Counter
from datetime import date, datetime

import pytest

from selftrials_ingest.fitbit import days_of, kind_of, moment


def sleep_log(day: str, asleep: int, main: bool = True, kind: str = "stages", efficiency: int = 93, **extra) -> dict:
    levels = {"deep": {"minutes": 60}, "light": {"minutes": 200}, "rem": {"minutes": 90}, "wake": {"minutes": 40}} if kind == "stages" else \
        {"asleep": {"minutes": asleep}, "restless": {"minutes": 10}, "awake": {"minutes": 2}}
    return {"logId": 1, "dateOfSleep": day, "startTime": f"{day} 00:10:00", "minutesAsleep": asleep, "minutesToFallAsleep": 0, "efficiency": efficiency,
            "mainSleep": main, "type": kind, "levels": {"summary": levels, "data": [{"dateTime": f"{day}T00:10:00.000", "level": "wake", "seconds": 30}]}, **extra}


STEPS = [{"dateTime": "2019-11-01 00:00:00", "value": "0"}, {"dateTime": "2019-11-01 08:01:00", "value": "40"},
         {"dateTime": "2019-11-01 23:59:00", "value": "2"}, {"dateTime": "2019-11-02 10:00:00", "value": "0"},
         {"dateTime": "2019-11-03 10:00:00", "value": "many"}]
RESTING = [{"dateTime": "2019-11-01 00:00:00", "value": {"date": "11/01/19", "value": 53.7, "error": 6.8}},
           {"dateTime": "2019-11-02 00:00:00", "value": {"date": "11/02/19", "value": 0.0, "error": 0.0}}]
SLEEP = [sleep_log("2019-11-02", 378), sleep_log("2019-11-02", 40, main=False), sleep_log("2019-11-03", 300, kind="classic", efficiency=88)]


def files(**kinds) -> list[tuple[str, bytes]]:
    return [(name, json.dumps(rows).encode()) for name, rows in kinds.items()]


def test_names_each_kind_of_file_in_either_layout_and_no_other():
    assert [kind_of(n) for n in ("p01/fitbit/steps.json", "Physical Activity/steps-2019-11-01.json", "Sleep/sleep-2019-11-01.json",
                                 "resting_heart_rate.json", "p01/fitbit/heart_rate.json", "calories.json", "sleep_score.csv", "steps.json.bak")] == \
        ["steps", "steps", "sleep", "resting_heart_rate", None, None, None, None]


def test_reads_a_moment_as_each_export_writes_it():
    assert moment("2019-11-01 08:01:00") == moment("2019-11-01T08:01:00.000") == moment("11/01/19 08:01:00") == datetime(2019, 11, 1, 8, 1)
    for bad in ("2019-13-01 00:00:00", "yesterday", ""):
        with pytest.raises(ValueError):
            moment(bad)


def test_sums_each_days_steps_and_keeps_resting_heart_rate_and_the_main_nights_sleep():
    counts: Counter[str] = Counter()
    days = days_of(files(**{"p01/fitbit/steps.json": STEPS, "p01/fitbit/resting_heart_rate.json": RESTING, "p01/fitbit/sleep.json": SLEEP}), counts)
    assert days[date(2019, 11, 1)] == {"steps.total": 42.0, "hr.resting": 53.7}
    assert days[date(2019, 11, 2)] == {
        "sleep.duration": 378.0, "sleep.efficiency": 93.0, "sleep.stage.deep.duration": 60.0, "sleep.stage.light.duration": 200.0, "sleep.stage.rem.duration": 90.0,
    }
    assert days[date(2019, 11, 3)] == {"sleep.duration": 300.0, "sleep.efficiency": 88.0}
    assert counts == Counter({"below_floor": 2, "bad_values": 1})


def test_a_longer_nap_never_stands_in_for_the_main_sleep_and_without_the_flag_the_longest_night_counts():
    counts: Counter[str] = Counter()
    naps = [sleep_log("2019-11-02", 500, main=False), sleep_log("2019-11-02", 380), sleep_log("2019-11-02", 390)]
    assert days_of(files(**{"sleep.json": naps}), counts)[date(2019, 11, 2)]["sleep.duration"] == 390.0
    unflagged = [{k: v for k, v in log.items() if k != "mainSleep"} for log in [sleep_log("2019-11-04", 300), sleep_log("2019-11-04", 420)]]
    assert days_of(files(**{"sleep-2019-11-01.json": unflagged}), counts)[date(2019, 11, 4)]["sleep.duration"] == 420.0


def test_never_opens_a_file_of_another_kind(tmp_path):
    class Untouchable(bytes):
        def decode(self, *a, **k):
            raise AssertionError("read a file it should never read")

    days = days_of([("p01/fitbit/heart_rate.json", Untouchable(b"[]")), ("p01/fitbit/steps.json", json.dumps(STEPS[:2]).encode())], Counter())
    assert days == {date(2019, 11, 1): {"steps.total": 40.0}}


def test_months_of_one_kind_add_up_and_a_file_that_is_not_a_list_is_refused():
    split = files(**{"steps-2019-11-01.json": STEPS[:2], "steps-2019-12-01.json": [{"dateTime": "11/01/19 09:00:00", "value": "8"}]})
    assert days_of(split, Counter())[date(2019, 11, 1)] == {"steps.total": 48.0}
    with pytest.raises(ValueError, match="steps.json isn't a list"):
        days_of([("steps.json", b'{"value": 1}')], Counter())


def test_never_keeps_a_value_that_is_not_finite_or_is_below_zero():
    counts: Counter[str] = Counter()
    night = sleep_log("2019-11-02", 0, minutesAsleep="NaN", efficiency="Infinity")
    night["levels"]["summary"] = {"deep": {"minutes": "nan"}, "light": {"minutes": -5}, "rem": {"minutes": 0}}
    steps = [{"dateTime": "2019-11-01 08:00:00", "value": "1e400"}, {"dateTime": "2019-11-03 08:00:00", "value": "-inf"}]
    resting = [{"dateTime": "2019-11-04 00:00:00", "value": {"value": "inf"}}]
    days = days_of(files(**{"sleep.json": [night], "steps.json": steps, "resting_heart_rate.json": resting}), counts)
    assert days == {date(2019, 11, 2): {"sleep.stage.rem.duration": 0.0}}
    assert counts == Counter({"bad_values": 6, "below_floor": 1})


def test_a_whole_number_too_large_for_a_float_is_skipped_like_any_other_bad_value():
    counts: Counter[str] = Counter()
    huge = 10**400
    night = sleep_log("2019-11-02", 400)
    night["minutesAsleep"] = huge
    steps = [{"dateTime": "2019-11-01 08:00:00", "value": huge}, {"dateTime": "2019-11-01 09:00:00", "value": 40}]
    days = days_of(files(**{"sleep.json": [night], "steps.json": steps}), counts)
    assert days[date(2019, 11, 1)] == {"steps.total": 40.0}
    assert "sleep.duration" not in days[date(2019, 11, 2)]
    assert counts["bad_values"] == 2


def test_reads_a_zip_of_people_through_the_population_reader(tmp_path):
    from selftrials_ingest.population import import_population

    archive = tmp_path / "pmdata.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for person, n in (("p01", 1), ("p02", 2)):
            z.writestr(f"{person}/fitbit/steps.json", json.dumps([{"dateTime": "2019-11-01 08:00:00", "value": str(1000 * n)}]))
            z.writestr(f"{person}/fitbit/sleep.json", json.dumps([sleep_log("2019-11-02", 400 + n)]))
            z.writestr(f"{person}/fitbit/heart_rate.json", "not even json")
            z.writestr(f"{person}/pmsys/wellness.csv", "mood,stress\n3,2\n")
            z.writestr(f"{person}/googledocs/reporting.csv", "meals,weight\nDinner,80\n")
            z.writestr(f"{person}/food-images/IMG_1.jpg", b"\xff\xd8")
        z.writestr("p03/pmsys/wellness.csv", "mood\n3\n")
        z.writestr("participant-overview.xlsx", b"PK")
    summary = import_population(archive, "pmdata", tmp_path / "store", "_outside/simula-pmdata", datetime(2026, 12, 2, 12))
    assert [(p["key"], p["n"], p["days"], p["types"]) for p in summary["people"]] == [
        ("p01", 1, 2, ["sleep.duration", "sleep.efficiency", "sleep.stage.deep.duration", "sleep.stage.light.duration", "sleep.stage.rem.duration", "steps.total"]),
        ("p02", 2, 2, ["sleep.duration", "sleep.efficiency", "sleep.stage.deep.duration", "sleep.stage.light.duration", "sleep.stage.rem.duration", "steps.total"]),
    ]
    assert [m["type"] for m in summary["measures"]] == [
        "steps.total", "sleep.duration", "sleep.efficiency", "sleep.stage.deep.duration", "sleep.stage.light.duration", "sleep.stage.rem.duration",
    ]
    assert {m["type"]: m["mid"] for m in summary["measures"]}["sleep.duration"] == 401.5


def test_two_people_whose_folders_share_a_name_in_different_places_stay_two_people(tmp_path):
    from selftrials_ingest.population import import_population

    archive = tmp_path / "two-sites.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for site, steps in (("oslo", 1000), ("tromso", 3000)):
            z.writestr(f"{site}/p01/fitbit/steps.json", json.dumps([{"dateTime": "2019-11-01 08:00:00", "value": str(steps)}]))
    summary = import_population(archive, "pmdata", tmp_path / "store", "_outside/simula-pmdata", datetime(2026, 12, 2, 12))
    assert [(p["key"], p["n"]) for p in summary["people"]] == [("oslo/p01", 1), ("tromso/p01", 2)]
    assert {m["type"]: (m["people"], m["mid"]) for m in summary["measures"]} == {"steps.total": (2, 2000.0)}


@pytest.mark.parametrize("top", ["", "pmdata/", "downloads/pmdata/"])
def test_people_keep_their_keys_however_deep_the_archive_puts_the_folder_they_share(tmp_path, top):
    from selftrials_ingest.population import import_population

    archive = tmp_path / "pmdata.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for person in ("p01", "p02"):
            z.writestr(f"{top}{person}/fitbit/steps.json", json.dumps([{"dateTime": "2019-11-01 08:00:00", "value": "100"}]))
        z.writestr(f"{top}participant-overview.xlsx", b"PK")
    summary = import_population(archive, "pmdata", tmp_path / "store", "_outside/simula-pmdata", datetime(2026, 12, 2, 12))
    assert [p["key"] for p in summary["people"]] == ["p01", "p02"]
    one = tmp_path / "one.zip"
    with zipfile.ZipFile(one, "w") as z:
        z.writestr(f"{top}p07/fitbit/steps.json", json.dumps([{"dateTime": "2019-11-01 08:00:00", "value": "100"}]))
    assert [p["key"] for p in import_population(one, "pmdata", tmp_path / "s1", "_outside/simula-pmdata", datetime(2026, 12, 2, 12))["people"]] == ["p07"]
