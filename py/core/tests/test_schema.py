from datetime import date, datetime, timezone

import pyarrow as pa
import pytest

from selftrials_core import schema
from selftrials_core.schema import SchemaError


def sample_rows(**overrides):
    row = {
        "t": datetime(2026, 1, 5, 7, 30, tzinfo=timezone.utc),
        "tz_offset_min": -300,
        "type": "hr",
        "value": 58.0,
        "unit": "bpm",
        "source": "oura",
        "device": "Oura Ring Gen3",
    }
    row.update(overrides)
    return [row]


def test_registry_types_use_known_shapes_and_units():
    reg = schema.registry()
    assert len(reg.types) > 30
    for name, t in reg.types.items():
        assert t.shape in schema.SHAPES, name
        assert t.unit in reg.units, name


def test_vendor_scores_are_namespaced_by_vendor():
    for name, t in schema.registry().types.items():
        if t.vendor:
            assert name.endswith("." + t.vendor), name


def test_sensitive_types_are_flagged():
    reg = schema.registry()
    assert reg.types["glucose"].sensitive
    assert reg.types["route"].sensitive
    assert not reg.types["hr"].sensitive


def test_rating_types_are_daily_answers_and_only_stress_and_symptoms_are_sensitive():
    reg = schema.registry()
    ratings = {name: t for name, t in reg.types.items() if name.startswith("rating.")}
    symptoms = {"rating.bloating", "rating.heartburn", "rating.aches", "rating.itch", "rating.headache_day"}
    assert set(ratings) == {"rating.energy", "rating.focus", "rating.soreness", "rating.stress",
                            "rating.sleep_quality", *symptoms}
    assert all(t.shape == "daily" for t in ratings.values())
    assert {name for name, t in ratings.items() if t.unit == "yes_no"} == {"rating.headache_day"}
    assert {name for name, t in ratings.items() if t.unit == "level"} == set(ratings) - {"rating.headache_day"}
    assert {name for name, t in ratings.items() if t.sensitive} == {"rating.stress", *symptoms}
    assert {name for name, t in ratings.items() if t.category == "symptoms"} == symptoms
    rows = [{"date": date(2026, 1, 5), "type": "rating.energy", "value": 4.0, "unit": "level", "source": "checkin"},
            {"date": date(2026, 1, 5), "type": "rating.headache_day", "value": 0.0, "unit": "yes_no", "source": "checkin"}]
    schema.validate("daily", schema.table("daily", rows))


def test_a_yes_no_answer_is_exactly_a_rating_whose_id_ends_in_day():
    """The browser can't read the registry, so web/lib tells a yes/no from a 1-to-5 rating by the id alone."""
    types = schema.registry().types
    yes_no = {name for name, t in types.items() if t.unit == "yes_no"}
    assert yes_no == {name for name in types if name.startswith("rating.") and name.endswith("_day")}
    assert yes_no


def test_valid_sample_table_passes():
    schema.validate("sample", schema.table("sample", sample_rows()))


def test_empty_table_has_shape_columns():
    t = schema.empty("daily")
    assert t.num_rows == 0
    assert t.schema.names == ["date", "type", "value", "unit", "source"]


def test_unknown_type_rejected():
    with pytest.raises(SchemaError, match="unknown type 'heartrate'"):
        schema.validate("sample", schema.table("sample", sample_rows(type="heartrate")))


def test_wrong_unit_rejected():
    with pytest.raises(SchemaError, match="'hr' must be in 'bpm'"):
        schema.validate("sample", schema.table("sample", sample_rows(unit="hz")))


def test_type_in_wrong_shape_rejected():
    rows = [{"date": date(2026, 1, 5), "type": "hr", "value": 55.0, "unit": "bpm", "source": "oura"}]
    with pytest.raises(SchemaError, match="'hr' is a sample type"):
        schema.validate("daily", schema.table("daily", rows))


def test_missing_column_rejected():
    bad = pa.table({"t": [1], "type": ["hr"]})
    with pytest.raises(SchemaError, match="columns"):
        schema.validate("sample", bad)


def test_naive_timestamps_rejected():
    naive = pa.table(
        {
            "t": pa.array([datetime(2026, 1, 5, 7, 30)], pa.timestamp("us")),
            "tz_offset_min": pa.array([0], pa.int16()),
            "type": ["hr"], "value": [58.0], "unit": ["bpm"], "source": ["oura"],
            "device": pa.array([None], pa.string()),
        }
    )
    with pytest.raises(SchemaError, match="column 't'"):
        schema.validate("sample", naive)


def test_null_in_required_column_rejected():
    with pytest.raises(SchemaError, match="nulls in 'value'"):
        schema.validate("sample", schema.table("sample", sample_rows(value=None)))


def test_interval_end_before_start_rejected():
    start = datetime(2026, 1, 5, 3, 0, tzinfo=timezone.utc)
    rows = [{
        "start": start, "end": start.replace(hour=2), "tz_offset_min": 0,
        "type": "sleep.stage.deep", "value": None, "unit": "s", "source": "oura",
        "device": None, "attrs": None,
    }]
    with pytest.raises(SchemaError, match="ends before it starts"):
        schema.validate("interval", schema.table("interval", rows))


def test_annotations_take_free_form_tags():
    rows = [{"date": date(2026, 1, 5), "t": None, "tz_offset_min": None,
             "tag": "caffeine_after_2pm", "value": "yes", "note": None, "source": "manual"}]
    schema.validate("annotation", schema.table("annotation", rows))


def test_the_vendor_rules_close_only_what_they_name_and_the_switch_closes_more():
    rules = schema.source_rules()
    assert rules["withings"] == {e: False for e in schema.EXITS}
    assert "publish" not in rules["garmin"] and "model" not in rules["garmin"] and rules["polar"] == {"credit": "Polar"}
    assert schema.blocked([], env={}) == set()
    assert schema.blocked(["publish"], env={}) == {"withings"}
    assert schema.blocked(["model"], env={}) == {"withings"}
    assert schema.blocked(["download"], env={}) == {"withings", "garmin"}
    assert schema.blocked(["publish"], env={"SELFTRIALS_SOURCES_OFF": " Oura:Publish , whoop:pool,,x"}) == {"withings", "oura"}
    assert schema.may_leave(["oura", "polar.h10", "apple.watch"], ["publish", "download", "pool", "api", "model"], env={})
    assert not schema.may_leave(["oura", " Withings.body"], ["publish"], env={})
    assert schema.may_leave(["garmin"], ["publish", "model"], env={}) and not schema.may_leave(["garmin"], ["api"], env={})
    assert schema.may_leave([], ["pool"], env={}) and schema.may_leave(None, ["pool"], env={})


def test_fitbit_is_a_named_source_in_the_order_and_open_through_every_way_out():
    raw = schema._raw()
    assert raw["sources"].index("fitbit") < raw["sources"].index("apple")
    assert schema.source_name("fitbit") == "Fitbit" and schema.source_name("fitbit.versa") == "Fitbit"
    assert schema.may_leave(["fitbit"], schema.EXITS, env={})
    assert "fitbit" not in (raw.get("supplies") or {})


def test_readings_of_a_closed_vendor_leave_the_table_and_lineage_reads_the_counts():
    day = date(2026, 1, 1)
    rows = [{"date": day, "type": "spo2.nightly", "value": v, "unit": "pct", "source": s}
            for s, v in [("withings", 91.0), ("oura", 96.0), ("garmin.fr", 95.0)]]
    t = schema.table("daily", rows)
    assert schema.leaving(t, ["publish"], env={})["source"].to_pylist() == ["oura", "garmin.fr"]
    assert schema.leaving(t, ["pool"], env={})["source"].to_pylist() == ["oura"]
    assert schema.leaving(t, [], env={}).num_rows == 3
    counts = {"withings/sample/2026-01": {"weight": 3}, "oura/daily/2026-01": {"sleep.duration": 2, "weight": 0},
              "garmin.fr/interval/2026-01": {"workout": 1, "weight": 1}}
    assert schema.fed_by(counts, ["weight"]) == ["garmin", "withings"]
    assert schema.fed_by(counts, ["sleep.duration"]) == ["oura"] and schema.fed_by(counts, []) == []


def test_a_trial_s_lineage_counts_only_the_months_it_read():
    from datetime import date

    counts = {"garmin/daily/2025-03": {"sleep.duration": 30}, "oura/daily/2025-03": {"sleep.duration": 31},
              "oura/daily/2026-10": {"sleep.duration": 31}, "oura/daily/2026-11": {"sleep.duration": 30}}
    assert schema.lineage(["sleep.duration"], counts, ["garmin", "oura"]) == ["garmin", "oura"]
    window = (date(2026, 10, 18), date(2026, 11, 20))
    assert schema.lineage(["sleep.duration"], counts, ["garmin", "oura"], window) == ["oura"]
    assert schema.may_leave(schema.lineage(["sleep.duration"], counts, ["garmin", "oura"], window), ["pool"])
    assert schema.lineage([None], counts, ["garmin", "oura"], window) == ["garmin", "oura"]
    assert schema.lineage([None], counts, ["garmin", "oura"]) == ["garmin", "oura"]
    assert schema.lineage([None], {}, ["Garmin.fr", "oura"], window) == ["garmin", "oura"]
