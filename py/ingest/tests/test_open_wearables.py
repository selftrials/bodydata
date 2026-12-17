import json
from datetime import datetime, timezone

import pytest

from conftest import FIXTURES, daily, rows
from selftrials_core import schema
from selftrials_ingest import open_wearables, sync

DOCS = json.loads((FIXTURES / "live" / "open_wearables.json").read_text())


@pytest.fixture(scope="module")
def result():
    return sync.normalize("open_wearables", DOCS)


def test_every_shape_is_valid(result):
    for shape, table in result.tables.items():
        schema.validate(shape, table)


def test_each_value_keeps_the_vendor_it_came_from(result):
    sources = {r["source"] for shape in ("sample", "interval", "daily") for r in rows(result, shape)}
    assert sources == {"oura.open_wearables", "withings.open_wearables", "garmin.open_wearables", "apple.open_wearables", "open_wearables"}
    assert {r["source"] for r in rows(result, "sample", type="weight")} == {"withings.open_wearables"}
    assert [r["device"] for r in rows(result, "interval", type="workout")] == ["Forerunner 265"]


def test_the_vendors_own_rules_and_names_reach_its_stream():
    assert schema.source_name("withings.open_wearables") == "Withings"
    assert not schema.may_leave(["withings.open_wearables"], ["publish"], env={})
    assert schema.may_leave(["oura.open_wearables"], ["publish"], env={})


def test_a_record_open_wearables_cannot_place_is_the_servers_own():
    assert open_wearables.stream({"source": {"provider": "unknown"}}) == "open_wearables"
    assert open_wearables.stream({"source": {"provider": "internal"}}) == "open_wearables"
    assert open_wearables.stream({}) == "open_wearables"
    assert open_wearables.stream({"source": {"provider": "Garmin "}}) == "garmin.open_wearables"


def test_a_night_lands_on_the_day_its_vendor_woke_up(result):
    oura = daily(result, "oura.open_wearables")
    assert oura[("sleep.duration", "2026-11-14")] == 430
    assert oura[("sleep.stage.deep.duration", "2026-11-14")] == 88
    assert oura[("sleep.efficiency", "2026-11-14")] == 91.1
    assert daily(result, "withings.open_wearables")[("sleep.duration", "2026-11-14")] == 400


def test_a_nap_is_a_session_but_not_the_nights_sleep(result):
    naps = [r for r in rows(result, "interval", type="sleep.session") if json.loads(r["attrs"])["nap"]]
    assert len(naps) == 1
    assert daily(result, "oura.open_wearables")[("sleep.duration", "2026-11-14")] == 430


def test_a_night_still_being_written_waits_for_a_later_sync(result):
    assert not rows(result, "interval", source="apple.open_wearables", type="sleep.session")
    assert result.stats["unfinished_nights"] == 1


def test_stages_become_intervals_and_unstaged_sleep_does_not(result):
    stages = {r["type"]: (r["end"] - r["start"]).total_seconds() for r in rows(result, "interval", source="oura.open_wearables") if r["type"].startswith("sleep.stage.")}
    assert stages == {"sleep.stage.light": 5400, "sleep.stage.deep": 5280, "sleep.stage.rem": 6720, "sleep.stage.awake": 2520}


def test_day_rollups_keep_each_source_and_skip_series_it_does_not_map(result):
    assert daily(result, "garmin.open_wearables")[("steps.total", "2026-11-14")] == 11234
    assert daily(result, "oura.open_wearables")[("steps.total", "2026-11-14")] == 10980
    assert daily(result, "oura.open_wearables")[("hr.resting", "2026-11-14")] == 52
    assert not [r for r in rows(result, "daily") if r["type"] == "distance"]


def test_readings_convert_into_canonical_units(result):
    one = lambda t: rows(result, "sample", type=t)[0]  # noqa: E731
    assert one("spo2")["value"] == pytest.approx(97)
    assert one("body_fat")["value"] == 18.2
    assert one("glucose")["unit"] == "mg_dL"
    assert one("body_temp")["unit"] == "degC"
    assert one("resp_rate")["unit"] == "breaths_min"
    assert one("weight")["t"] == datetime(2026, 11, 14, 12, 1, tzinfo=timezone.utc)
    assert one("weight")["tz_offset_min"] == -300
    assert not rows(result, "sample", type="hr")


def test_a_reading_in_a_unit_it_cannot_convert_is_counted_and_left_out():
    bad = {"samples": [{"timestamp": "2026-11-14T12:00:00Z", "type": "weight", "value": 3, "unit": "furlongs", "source": {"provider": "withings"}}]}
    r = sync.normalize("open_wearables", bad)
    assert not r.tables["sample"].num_rows
    assert r.stats["unknown_units"] == 1


def test_a_workout_carries_its_numbers(result):
    [w] = rows(result, "interval", type="workout")
    attrs = json.loads(w["attrs"])
    assert w["value"] == 2700
    assert attrs["sport"] == "running" and attrs["kcal"] == 512 and attrs["distance_m"] == 8200 and attrs["hr_max"] == 178
    assert "name" not in attrs
