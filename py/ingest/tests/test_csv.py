import json
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import FIXTURES, rows
from selftrials_core import schema
from selftrials_ingest.generic_csv import CsvMapping, import_csv

UTC = timezone.utc
LIBRE = CsvMapping(
    timestamp="Device Timestamp", format="%d-%m-%Y %H:%M", tz="Europe/London", skip_rows=1,
    value="Historic Glucose mmol/L", type="glucose", unit="mmol/L", source="libre", device_column="Device",
)
BODY_LOG = CsvMapping(
    timestamp="when", tz="America/New_York", value="reading", type_column="metric", unit_column="units",
    type_map={"Weight": "weight", "Body fat": "body_fat", "Systolic": "bp.systolic", "Resting HR": "hr.resting"},
    source="manual",
)


def test_glucose_export_converts_mmol_and_skips_blank_cells():
    result = import_csv(FIXTURES / "csv" / "libre_glucose.csv", LIBRE)
    for shape, table in result.tables.items():
        schema.validate(shape, table)
    glucose = rows(result, "sample", type="glucose")
    assert [r["value"] for r in glucose] == [pytest.approx(v * 18.0156) for v in (5.6, 6.1, 7.2)]
    assert glucose[0]["t"] == datetime(2026, 1, 5, 7, 15, tzinfo=UTC)
    assert glucose[0]["tz_offset_min"] == 0
    assert {r["device"] for r in glucose} == {"FreeStyle Libre 3"}
    assert {r["source"] for r in glucose} == {"libre"}
    assert result.stats["blank_values"] == 1


def test_long_format_sheet_maps_types_units_and_dst():
    result = import_csv(FIXTURES / "csv" / "body_log.csv", BODY_LOG)
    weights = rows(result, "sample", type="weight")
    assert [r["value"] for r in weights] == [pytest.approx(165.2 * 0.45359237), 75.1]
    assert [r["tz_offset_min"] for r in weights] == [-300, -240]
    assert weights[1]["t"] == datetime(2026, 3, 9, 11, 0, tzinfo=UTC)
    assert [r["value"] for r in rows(result, "sample", type="body_fat")] == [18.5]
    assert [r["value"] for r in rows(result, "sample", type="bp.systolic")] == [118.0]
    [rhr] = rows(result, "daily", type="hr.resting")
    assert rhr["date"] == date(2026, 3, 9) and rhr["value"] == 52
    assert result.stats["bad_values"] == 1
    assert result.stats["unknown_types"] == {"Steps": 1}
    assert len(result.warnings) == 2


def test_offsets_in_the_timestamp_win_over_the_mapping(tmp_path):
    f = tmp_path / "hr.csv"
    f.write_text("time,hr\n2026-01-05T07:30:00-05:00,61\n2026-01-05T12:31:00Z,63\n")
    result = import_csv(f, CsvMapping(timestamp="time", value="hr", type="hr", unit="bpm"))
    got = [(r["t"], r["tz_offset_min"], r["value"]) for r in rows(result, "sample")]
    assert got == [(datetime(2026, 1, 5, 12, 30, tzinfo=UTC), -300, 61.0),
                   (datetime(2026, 1, 5, 12, 31, tzinfo=UTC), 0, 63.0)]


def test_naive_timestamps_need_a_zone(tmp_path):
    f = tmp_path / "hr.csv"
    f.write_text("time,hr\n2026-01-05 07:30,61\n")
    with pytest.raises(ValueError, match="tz"):
        import_csv(f, CsvMapping(timestamp="time", value="hr", type="hr", unit="bpm"))


def test_mapping_errors_fail_before_reading_rows(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("time,v\n2026-01-05T07:30:00Z,1\n")
    with pytest.raises(ValueError, match="unknown type"):
        import_csv(f, CsvMapping(timestamp="time", value="v", type="heartrate", unit="bpm"))
    with pytest.raises(ValueError, match="convert"):
        import_csv(f, CsvMapping(timestamp="time", value="v", type="weight", unit="bpm"))
    with pytest.raises(ValueError, match="column"):
        import_csv(f, CsvMapping(timestamp="when", value="v", type="hr", unit="bpm"))


def test_mapping_loads_from_json():
    mapping = CsvMapping.from_json('{"timestamp": "t", "value": "v", "type": "hr", "unit": "bpm", "tz": "UTC"}')
    assert mapping.tz == "UTC" and mapping.type == "hr"


SCALE_COLUMNS = ["Time of Measurement", "Weight(lb)", "BMI", "Body Fat(%)", "Fat-free Body Weight(lb)", "Subcutaneous Fat(%)",
                 "Visceral Fat", "Body Water(%)", "Skeletal Muscle(%)", "Muscle Mass(lb)", "Bone Mass(lb)", "Protein(%)",
                 "BMR(kcal)", "Metabolic Age", "Remarks"]
SCALE = CsvMapping(
    timestamp="Time of Measurement", tz="Europe/London", columns=SCALE_COLUMNS,
    measures=[{"value": "Weight(lb)", "type": "weight", "unit": "lb"}, {"value": "Body Fat(%)", "type": "body_fat", "unit": "%"}],
)


def test_wide_export_reads_one_column_per_measure():
    result = import_csv(FIXTURES / "csv" / "scale_wide.csv", SCALE)
    for shape, table in result.tables.items():
        schema.validate(shape, table)
    weights = rows(result, "sample", type="weight")
    assert len(weights) == 8
    assert weights[0]["value"] == pytest.approx(183.4 * 0.45359237)
    assert weights[0]["t"] == datetime(2026, 1, 5, 7, 12, 44, tzinfo=UTC)
    fat = rows(result, "sample", type="body_fat")
    assert [r["value"] for r in fat][:2] == [24.1, 24.0] and len(fat) == 7
    assert result.stats["blank_values"] == 1
    assert {r["type"] for t in result.tables.values() for r in t.to_pylist()} == {"weight", "body_fat"}


def test_a_measure_without_a_unit_is_in_its_type_s_own_unit(tmp_path):
    f = tmp_path / "wide.csv"
    f.write_text("when,pulse,sys\n2026-01-05T07:30:00Z,61,118\n")
    m = CsvMapping(timestamp="when", measures=[{"value": "pulse", "type": "hr"}, {"value": "sys", "type": "bp.systolic", "unit": "kPa"}])
    got = {r["type"]: r["value"] for r in rows(import_csv(f, m), "sample")}
    assert got == {"hr": 61.0, "bp.systolic": pytest.approx(118 * 7.50061683)}


def test_an_unreadable_time_counts_once_per_row_and_cells_count_as_readings(tmp_path):
    f = tmp_path / "wide.csv"
    f.write_text("when,pulse,sys,dia\nlater,61,118,79\nsoon,62,,80\n2026-01-05T07:30:00Z,63,high,\n,,,\n")
    m = CsvMapping(timestamp="when", measures=[{"value": "pulse", "type": "hr"}, {"value": "sys", "type": "bp.systolic"},
                                               {"value": "dia", "type": "bp.diastolic"}])
    result = import_csv(f, m)
    assert len(rows(result, "sample")) == 1
    assert (result.stats["bad_times"], result.stats["blank_values"], result.stats["bad_values"]) == (2, 5, 1)
    assert result.warnings == ["skipped 5 readings with an empty value cell", "skipped 1 reading whose value is not a number",
                               "skipped 2 rows with an unreadable timestamp"]


def test_measures_are_checked_before_any_row_is_read(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("time,v,w\n2026-01-05T07:30:00Z,1,2\n")
    one = {"value": "v", "type": "hr"}
    with pytest.raises(ValueError, match="value or measures"):
        import_csv(f, CsvMapping(timestamp="time", value="v", type="hr", measures=[one]))
    with pytest.raises(ValueError, match="value or measures"):
        import_csv(f, CsvMapping(timestamp="time"))
    with pytest.raises(ValueError, match="type"):
        import_csv(f, CsvMapping(timestamp="time", type="hr", measures=[one]))
    with pytest.raises(ValueError, match="unknown type"):
        import_csv(f, CsvMapping(timestamp="time", measures=[{"value": "v", "type": "heartrate"}]))
    with pytest.raises(ValueError, match="convert"):
        import_csv(f, CsvMapping(timestamp="time", measures=[{"value": "v", "type": "weight", "unit": "bpm"}]))
    with pytest.raises(ValueError, match="column"):
        import_csv(f, CsvMapping(timestamp="time", measures=[{"value": "z", "type": "hr"}]))
    with pytest.raises(ValueError, match="measure"):
        import_csv(f, CsvMapping(timestamp="time", measures=[{"value": "v", "type": "hr", "colour": "red"}]))


def test_columns_name_the_header_a_mapping_was_made_for_and_change_nothing():
    plain = CsvMapping.from_json(json.dumps({**{k: v for k, v in vars(SCALE).items() if k != "columns"}}))
    assert plain.columns is None and SCALE.columns == SCALE_COLUMNS
    a = import_csv(FIXTURES / "csv" / "scale_wide.csv", SCALE)
    b = import_csv(FIXTURES / "csv" / "scale_wide.csv", plain)
    assert a.tables["sample"].to_pylist() == b.tables["sample"].to_pylist()


PREVIEW = json.loads((FIXTURES / "csv" / "preview_golden.json").read_text())


@pytest.mark.parametrize("case", PREVIEW["files"], ids=lambda c: c["file"])
def test_the_import_screen_s_preview_matches_what_the_importer_saves(case):
    """web/test/import-mapping.test.ts writes the file from the screen's own preview of each fixture and mapping."""
    result = import_csv(FIXTURES / "csv" / case["file"], CsvMapping(**case["mapping"]))
    saved = []
    for shape in ("sample", "interval", "daily"):
        for r in result.tables[shape].to_pylist() if shape in result.tables else []:
            if shape == "daily":
                saved.append((r["type"], r["date"].isoformat(), r["value"]))
            else:
                t = r["t"] if shape == "sample" else r["start"]
                local = (t + timedelta(minutes=r["tz_offset_min"])).replace(tzinfo=None)
                saved.append((r["type"], local.isoformat(), r["value"]))
    for row in case["rows"]:
        when = row["local"][:10] if row["shape"] == "daily" else row["local"]
        assert any(t == row["type"] and w == when and v == pytest.approx(row["value"]) for t, w, v in saved), row
    assert len(case["rows"]) >= 3


# The import screen's pyFloat (web/lib/import-preview.ts) reads only plain decimal numbers that come out finite.
UNREADABLE = ["nan", "NaN", "inf", "-Infinity", "1_000", "1e999", "０.５", "١٢"]
READABLE = {"61": 61.0, "+.5": 0.5, "1.": 1.0, "6.1E1": 61.0, "-2e-1": -0.2}


def test_cells_the_import_screen_cannot_read_are_bad_values_not_saved(tmp_path):
    f = tmp_path / "hr.csv"
    cells = [*UNREADABLE, *READABLE]
    f.write_text("time,v\n" + "".join(f"2026-01-05T07:{i:02d}:00Z,{c}\n" for i, c in enumerate(cells)), encoding="utf-8")
    result = import_csv(f, CsvMapping(timestamp="time", value="v", type="body_temp", unit="degC"))
    assert [r["value"] for r in rows(result, "sample")] == pytest.approx(list(READABLE.values()))
    assert result.stats["bad_values"] == len(UNREADABLE)


def test_the_import_screen_reads_units_with_the_importer_s_own_table():
    """web/test/import-mapping.test.ts writes the screen's copy of the table; a unit added on one side only fails here."""
    from selftrials_ingest.common import _UNITS

    screen = json.loads((FIXTURES / "csv" / "import_units.json").read_text())
    ours = {canon: {raw: list(r) if isinstance(r, tuple) else r for raw, r in table.items()} for canon, table in _UNITS.items()}
    assert screen == ours


def test_with_reproductive_collection_off_no_message_names_a_column_or_label_of_it(tmp_path):
    f = tmp_path / "cycle.csv"
    f.write_text("time,Period flow,rhr\n2026-01-05T07:00:00+00:00,3,55\n")
    with pytest.raises(ValueError) as missing:
        import_csv(f, CsvMapping(timestamp="when", measures=[{"value": "rhr", "type": "hr.resting"}]))
    assert "Period" not in str(missing.value) and "rhr" in str(missing.value)
    long = tmp_path / "long.csv"
    long.write_text("time,kind,value,unit\n2026-01-05T07:00:00+00:00,Basal body temperature,36.5,furlongs\n")
    result = import_csv(long, CsvMapping(timestamp="time", value="value", type_column="kind", unit_column="unit",
                                         type_map={"Basal body temperature": "basal_body_temp"}))
    assert "Basal" not in json.dumps(result.summary(), default=str)
    assert result.summary()["reproductive"]["skipped"] == 1


def test_with_reproductive_collection_off_a_column_headed_for_it_is_left_out_whatever_type_it_is_mapped_to(tmp_path):
    wide = tmp_path / "wide.csv"
    wide.write_text("time,Period pain (1-5),Sex drive,rhr\n2026-01-05T07:00:00+00:00,4,2,55\n2026-01-06T07:00:00+00:00,1,5,56\n")
    mapping = CsvMapping(timestamp="time", measures=[{"value": "Period pain (1-5)", "type": "rating.soreness"},
                                                     {"value": "Sex drive", "type": "rating.energy"}, {"value": "rhr", "type": "hr.resting"}])
    off = import_csv(wide, mapping)
    assert {r["type"] for r in rows(off, "daily")} == {"hr.resting"}
    assert off.summary()["reproductive"] == {"collected": False, "skipped": 4, "files": 0}
    assert {r["type"] for r in rows(import_csv(wide, mapping, reproductive=True), "daily")} == {"hr.resting", "rating.soreness", "rating.energy"}
    single = tmp_path / "single.csv"
    single.write_text("time,Menstrual flow\n2026-01-05T07:00:00+00:00,3\n")
    off = import_csv(single, CsvMapping(timestamp="time", value="Menstrual flow", type="mood"))
    assert off.stats["types"] == {} and off.summary()["reproductive"]["skipped"] == 1


def test_with_reproductive_collection_off_a_cycle_tracker_s_period_start_column_keeps_none_of_its_rows(tmp_path):
    f = tmp_path / "cycle-tracker-export.csv"
    f.write_text("period_start,period_end,waking_temp,period_start_flag\n2026-10-01T07:00:00-05:00,2026-10-05T07:00:00-05:00,36.42,1\n"
                 "2026-10-02T07:00:00-05:00,,36.40,0\n")
    mapping = CsvMapping(timestamp="period_start", measures=[{"value": "waking_temp", "type": "body_temp"}, {"value": "period_start_flag", "type": "mood"}])
    off = import_csv(f, mapping)
    assert off.stats["types"] == {} and off.summary()["reproductive"]["skipped"] == 4
    assert import_csv(f, mapping, reproductive=True).stats["types"] == {"body_temp": 2, "mood": 2}
