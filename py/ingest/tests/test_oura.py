import json
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import FIXTURES, daily, rows, zip_dir
from selftrials_core import schema
from selftrials_ingest import oura

EXPORT = FIXTURES / "oura"
UTC = timezone.utc


@pytest.fixture(scope="module")
def result():
    return oura.import_oura(EXPORT)


def test_every_shape_is_valid(result):
    assert set(result.tables) == set(schema.SHAPES)
    for shape, table in result.tables.items():
        schema.validate(shape, table)


def test_vendor_scores_stay_namespaced(result):
    d = daily(result, "oura")
    assert d[("readiness.oura", "2026-01-05")] == 81
    assert d[("readiness.oura", "2026-01-06")] == 70
    assert d[("sleep_score.oura", "2026-01-05")] == 84
    assert d[("activity_score.oura", "2026-01-06")] == 75
    vendors = {schema.registry().types[t].vendor for t, _ in d}
    assert vendors == {None, "oura"}


def test_daily_activity_readiness_and_spo2(result):
    d = daily(result, "oura")
    assert d[("steps.total", "2026-01-05")] == 9412
    assert d[("active_energy.total", "2026-01-06")] == 300
    assert d[("skin_temp.deviation", "2026-01-05")] == -0.12
    assert d[("skin_temp.deviation", "2026-01-06")] == 0.31
    assert d[("spo2.nightly", "2026-01-05")] == 96.205
    assert ("spo2.nightly", "2026-01-06") not in d


def test_sleep_dailies_come_from_the_main_sleep_only(result):
    d = daily(result, "oura")
    expected = {
        "2026-01-05": {"sleep.duration": 430, "sleep.stage.deep.duration": 80, "sleep.stage.rem.duration": 100,
                       "sleep.stage.light.duration": 250, "sleep.latency": 10, "sleep.efficiency": 96,
                       "hrv.rmssd.nightly": 48, "hr.resting": 51, "resp_rate.nightly": 14.875},
        "2026-01-06": {"sleep.duration": 430, "sleep.latency": 15, "sleep.efficiency": 95,
                       "hrv.rmssd.nightly": 41, "hr.resting": 55, "resp_rate.nightly": 15.25},
    }
    for day, metrics in expected.items():
        for kind, value in metrics.items():
            assert d[(kind, day)] == value, (kind, day)
    assert not any(day == "2026-01-07" for _, day in d)


def test_hypnogram_becomes_stage_intervals(result):
    sessions = rows(result, "interval", type="sleep.session")
    assert len(sessions) == 3
    assert sorted(json.loads(s["attrs"])["oura_type"] for s in sessions) == ["long_sleep", "long_sleep", "sleep"]
    night_start = datetime(2026, 1, 5, 4, 0, tzinfo=UTC)
    night_end = night_start + timedelta(minutes=450)
    stages = [r for r in result.tables["interval"].to_pylist()
              if r["type"].startswith("sleep.stage.") and night_start <= r["start"] < night_end]
    assert len(stages) == 9
    assert stages[0]["type"] == "sleep.stage.awake" and stages[0]["tz_offset_min"] == -300
    deep = [s for s in stages if s["type"] == "sleep.stage.deep"]
    assert deep[0]["start"] == datetime(2026, 1, 5, 5, 0, tzinfo=UTC)
    assert deep[0]["end"] == datetime(2026, 1, 5, 6, 0, tzinfo=UTC)
    assert sum((s["end"] - s["start"]).total_seconds() for s in deep) == 4800
    assert stages[-1]["end"] == night_end
    travel = [r for r in result.tables["interval"].to_pylist() if r["start"] >= datetime(2026, 1, 6, 7, 30, tzinfo=UTC)]
    assert {r["tz_offset_min"] for r in travel if r["type"].startswith("sleep.")} == {-480}


def test_heart_rate_and_hrv_samples(result):
    hr = {r["t"]: r for r in rows(result, "sample", type="hr")}
    assert len(hr) == 7
    daytime = hr[datetime(2026, 1, 5, 17, 0, tzinfo=UTC)]
    assert daytime["value"] == 72 and daytime["tz_offset_min"] == -300 and daytime["device"] == "Oura Ring Gen3"
    travel = hr[datetime(2026, 1, 6, 20, 0, tzinfo=UTC)]
    assert travel["tz_offset_min"] == -480 and travel["device"] == "Oura Ring Gen4"
    assert hr[datetime(2026, 1, 5, 4, 5, tzinfo=UTC)]["value"] == 60
    hrv = rows(result, "sample", type="hrv.rmssd")
    assert sorted(r["value"] for r in hrv) == [39.0, 45.0, 52.0]
    temps = rows(result, "sample", type="skin_temp")
    assert [r["value"] for r in temps] == [34.81, 34.9] and temps[0]["tz_offset_min"] == -300


def test_workouts_and_tags(result):
    workouts = {json.loads(r["attrs"])["sport"]: r for r in rows(result, "interval", type="workout")}
    assert set(workouts) == {"running", "strength_training"}
    run = workouts["running"]
    assert run["value"] == pytest.approx(2112.5)
    attrs = json.loads(run["attrs"])
    assert attrs["kcal"] == 412.5 and attrs["distance_m"] == 5230.7
    tags = {r["tag"]: r for r in result.tables["annotation"].to_pylist()}
    assert set(tags) == {"alcohol", "magnesium_glycinate", "caffeine"}
    assert tags["alcohol"]["date"] == date(2026, 1, 4)
    assert tags["alcohol"]["t"] == datetime(2026, 1, 5, 1, 0, tzinfo=UTC)
    assert tags["alcohol"]["tz_offset_min"] == -300
    assert tags["magnesium_glycinate"]["note"] == "400mg"
    assert {r["source"] for r in tags.values()} == {"oura"}


def test_unmapped_files_are_reported(result):
    assert "dailystress" in result.stats["skipped_files"]
    assert result.stats["sleep_periods_skipped"] == {"rest": 1}


def test_zip_export_imports_the_same_rows(tmp_path, result):
    archive = zip_dir(EXPORT / "App Data", tmp_path / "oura.zip", prefix="App Data/")
    from_zip = oura.import_oura(archive)
    for shape in schema.SHAPES:
        assert from_zip.tables[shape].equals(result.tables[shape]), shape


def test_api_v2_json_maps_like_the_csv_export(result):
    api = oura.import_oura(EXPORT / "api_v2.json")
    from_api, from_csv = daily(api, "oura"), daily(result, "oura")
    for key, value in from_api.items():
        assert from_csv[key] == value, key
    assert from_api[("readiness.oura", "2026-01-05")] == 81
    assert from_api[("sleep.duration", "2026-01-06")] == 430
    assert len(rows(api, "sample", type="hr")) == 7
    assert len(rows(api, "interval", type="workout")) == 2
