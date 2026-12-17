import json
from datetime import datetime, timezone

import pytest

from conftest import FIXTURES, daily, rows
from selftrials_core import schema
from selftrials_ingest import garmin

UTC = timezone.utc


@pytest.fixture
def result(garmin_export):
    return garmin.import_garmin(garmin_export)


def test_every_shape_is_valid(result):
    assert set(result.tables) == set(schema.SHAPES)
    for shape, table in result.tables.items():
        schema.validate(shape, table)


def test_fit_records_become_heart_rate_samples(result):
    hr = rows(result, "sample", type="hr")
    assert [r["value"] for r in hr] == [120, 125, 130, 135, 140]
    assert hr[0]["t"] == datetime(2026, 1, 5, 17, 0, tzinfo=UTC)
    assert {r["tz_offset_min"] for r in hr} == {-300}
    assert {r["device"] for r in hr} == {"Garmin fr945"}
    assert {r["source"] for r in hr} == {"garmin"}


def test_fit_session_becomes_a_workout(result):
    [workout] = rows(result, "interval", type="workout")
    assert workout["start"] == datetime(2026, 1, 5, 17, 0, tzinfo=UTC)
    assert workout["end"] == datetime(2026, 1, 5, 17, 30, 0, 500000, tzinfo=UTC)
    assert workout["value"] == 1750.0
    assert json.loads(workout["attrs"]) == {
        "sport": "running", "sub_sport": "generic", "distance_m": 5012.34, "kcal": 410.0,
        "hr_avg": 148.0, "hr_max": 171.0, "ascent_m": 32.0,
    }


def test_gps_is_counted_never_imported(result):
    assert result.stats["gps_points_skipped"] == 3
    assert result.stats["route_files_skipped"] == 1
    assert rows(result, "interval", type="route") == []
    assert any("GPS" in w for w in result.warnings)


def test_mac_resource_forks_in_the_zip_are_ignored(result):
    assert result.stats["fit_errors"] == 0
    assert result.stats["fit_activities"] == 1


def test_wellness_summaries_become_dailies(result):
    d = daily(result, "garmin")
    assert d[("steps.total", "2026-01-05")] == 10234
    assert d[("steps.total", "2026-01-06")] == 8012
    assert d[("active_energy.total", "2026-01-06")] == 455
    assert d[("hr.resting", "2026-01-05")] == 49
    assert d[("body_battery.garmin", "2026-01-05")] == 86
    assert d[("body_battery.garmin", "2026-01-06")] == 72
    assert not any(day == "2026-01-07" for _, day in d)


def test_confirmed_sleep_becomes_dailies_and_a_session(result):
    d = daily(result, "garmin")
    assert d[("sleep.duration", "2026-01-05")] == pytest.approx(445)
    assert d[("sleep.stage.deep.duration", "2026-01-05")] == 90
    assert d[("sleep.stage.light.duration", "2026-01-05")] == 260
    assert d[("sleep.stage.rem.duration", "2026-01-05")] == 95
    assert d[("resp_rate.nightly", "2026-01-05")] == 14.0
    assert d[("sleep_score.garmin", "2026-01-05")] == 81
    [session] = rows(result, "interval", type="sleep.session")
    assert session["start"] == datetime(2026, 1, 5, 4, 12, tzinfo=UTC)
    assert session["end"] == datetime(2026, 1, 5, 11, 40, tzinfo=UTC)
    assert session["tz_offset_min"] == -300
    assert result.stats["sleep_unconfirmed_skipped"] == 1
    assert ("sleep.duration", "2026-01-06") not in d


def test_an_unzipped_export_folder_imports_too():
    result = garmin.import_garmin(FIXTURES / "garmin")
    assert daily(result, "garmin")[("steps.total", "2026-01-05")] == 10234
    assert result.tables["sample"].num_rows == 0
