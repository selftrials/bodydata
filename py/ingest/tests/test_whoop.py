import json
from datetime import date, datetime, timezone

import pytest

from conftest import FIXTURES, daily, rows, zip_dir
from selftrials_core import schema
from selftrials_ingest import whoop

EXPORT = FIXTURES / "whoop"
UTC = timezone.utc


@pytest.fixture(scope="module")
def result():
    return whoop.import_whoop(EXPORT)


def test_every_shape_is_valid(result):
    assert set(result.tables) == set(schema.SHAPES)
    for shape, table in result.tables.items():
        schema.validate(shape, table)


def test_cycle_metrics_land_on_the_wake_day(result):
    d = daily(result, "whoop")
    assert d[("recovery.whoop", "2026-01-07")] == 74
    assert d[("recovery.whoop", "2026-01-06")] == 45
    assert d[("recovery.whoop", "2026-01-05")] == 66
    assert d[("hr.resting", "2026-01-06")] == 58
    assert d[("hrv.rmssd.nightly", "2026-01-05")] == 51
    assert d[("skin_temp.nightly", "2026-01-07")] == 33.71
    assert d[("spo2.nightly", "2026-01-06")] == 95.10
    assert ("spo2.nightly", "2026-01-05") not in d


def test_strain_follows_its_cycle_and_skips_the_open_one(result):
    d = daily(result, "whoop")
    assert d[("strain.whoop", "2026-01-06")] == 14.2
    assert d[("strain.whoop", "2026-01-05")] == 9.8
    assert d[("strain.whoop", "2026-01-04")] == 6.1
    assert ("strain.whoop", "2026-01-07") not in d
    assert ("recovery.whoop", "2026-01-04") not in d


def test_sleep_dailies_ignore_naps(result):
    d = daily(result, "whoop")
    assert d[("sleep_performance.whoop", "2026-01-07")] == 91
    assert d[("sleep.duration", "2026-01-06")] == 402
    assert d[("sleep.stage.deep.duration", "2026-01-06")] == 70
    assert d[("sleep.stage.rem.duration", "2026-01-05")] == 131
    assert d[("sleep.stage.light.duration", "2026-01-07")] == 201
    assert d[("sleep.efficiency", "2026-01-05")] == 92
    assert d[("resp_rate.nightly", "2026-01-06")] == 15.1


def test_sleeps_become_sessions_with_local_offsets(result):
    sessions = sorted(rows(result, "interval", type="sleep.session"), key=lambda r: r["start"])
    assert len(sessions) == 4
    night = sessions[1]
    assert night["start"] == datetime(2026, 1, 6, 4, 58, 3, tzinfo=UTC)
    assert night["end"] == datetime(2026, 1, 6, 12, 31, 55, tzinfo=UTC)
    assert night["tz_offset_min"] == -300
    nap = json.loads(sessions[2]["attrs"])
    assert nap["nap"] is True and nap["asleep_s"] == 31 * 60


def test_workouts_keep_strain_as_a_namespaced_attr(result):
    workouts = {json.loads(r["attrs"])["sport"]: r for r in rows(result, "interval", type="workout")}
    assert set(workouts) == {"running", "weightlifting"}
    run = workouts["running"]
    assert run["value"] == 2700
    assert run["start"] == datetime(2026, 1, 6, 22, 30, tzinfo=UTC)
    assert json.loads(run["attrs"]) == {
        "sport": "running", "strain_whoop": 11.2, "kcal": 520.0,
        "hr_avg": 151.0, "hr_max": 178.0, "distance_m": 7420.5, "ascent_m": 45.2,
    }
    assert "distance_m" not in json.loads(workouts["weightlifting"]["attrs"])


def test_journal_answers_become_annotations_on_the_behaviour_day(result):
    got = sorted((r["date"], r["tag"], r["value"], r["note"]) for r in result.tables["annotation"].to_pylist())
    assert got == [
        (date(2026, 1, 4), "read_non_screen_device_while_in_bed", "yes", None),
        (date(2026, 1, 5), "have_any_alcoholic_drinks", "yes", None),
        (date(2026, 1, 6), "have_any_alcoholic_drinks", "no", None),
        (date(2026, 1, 6), "have_any_caffeine", "yes", "Two espressos before noon"),
    ]
    assert {r["tz_offset_min"] for r in result.tables["annotation"].to_pylist()} == {-300}


def test_zip_export_imports_the_same_rows(tmp_path, result):
    archive = zip_dir(EXPORT, tmp_path / "my_whoop_data.zip", prefix="my_whoop_data_2026_01_07/")
    from_zip = whoop.import_whoop(archive)
    for shape in schema.SHAPES:
        assert from_zip.tables[shape].equals(result.tables[shape]), shape


def test_older_journal_headers_still_parse(tmp_path):
    (tmp_path / "journal_entries.csv").write_text(
        "Cycle start time,Cycle timezone,Question text,Answered yes/no,Notes\n"
        "2026-01-05 23:58:03,UTC+01:00,Have any caffeine?,Yes,\n"
    )
    got = whoop.import_whoop(tmp_path).tables["annotation"].to_pylist()
    assert [(r["date"], r["tag"], r["value"], r["tz_offset_min"]) for r in got] == [
        (date(2026, 1, 5), "have_any_caffeine", "yes", 60)
    ]
