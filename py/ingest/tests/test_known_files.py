"""Known files: each app's export read with no column choices. Fixtures copy headers from real exports (README, Format
sources) with made-up values."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import FIXTURES, rows
from selftrials_core import schema
from selftrials_ingest import IMPORTERS, KNOWN, import_apple
from selftrials_ingest.known_files import WrongFileError
from test_cli import run_cli
from test_xlsx import workbook_parts, write

KNOWN_DIR = FIXTURES / "known"
UTC = timezone.utc
NY = "America/New_York"
LB = 0.45359237


def _valid(result):
    for shape, table in result.tables.items():
        schema.validate(shape, table)
    return result


def _local(r, key="t"):
    return (r[key] + timedelta(minutes=r["tz_offset_min"])).replace(tzinfo=None)


def test_every_known_file_is_an_importer():
    assert set(KNOWN) <= set(IMPORTERS)
    assert set(KNOWN) <= set(schema._raw()["sources"])


def test_lingo_keeps_each_reading_s_own_offset_and_skips_out_of_range():
    result = _valid(KNOWN["lingo"](KNOWN_DIR / "lingo-glucose-data-2026-NOV-02.csv", tz="Europe/London"))
    glucose = rows(result, "sample", type="glucose")
    assert [(r["value"], r["tz_offset_min"]) for r in glucose] == [(112, -300), (108, -300), (96, -300), (101, -240)]
    assert glucose[0]["t"] == datetime(2026, 11, 2, 13, 10, tzinfo=UTC)
    assert {r["source"] for r in glucose} == {"lingo"}
    assert result.warnings == ["skipped 1 reading whose value is not a number"]


def test_libre_us_file_reads_title_lines_twelve_hour_times_scans_and_strips():
    result = _valid(KNOWN["libre"](KNOWN_DIR / "libre-mgdl-us.csv", tz=NY))
    glucose = rows(result, "sample", type="glucose")
    assert sorted((_local(r), r["value"]) for r in glucose) == [
        (datetime(2026, 11, 1, 23, 40), 91), (datetime(2026, 11, 1, 23, 55), 94),
        (datetime(2026, 11, 2, 0, 2), 99), (datetime(2026, 11, 2, 7, 20), 104),
    ]
    assert {r["device"] for r in glucose} == {"FreeStyle Libre 3"} and result.warnings == []


def test_libre_mmol_file_converts_and_reads_day_first():
    result = _valid(KNOWN["libre"](FIXTURES / "csv" / "libre_glucose.csv", tz="Europe/London"))
    glucose = rows(result, "sample", type="glucose")
    assert glucose[0]["t"] == datetime(2026, 1, 5, 7, 15, tzinfo=UTC)
    assert sorted(r["value"] for r in glucose) == pytest.approx(sorted(v * 18.0156 for v in (5.6, 6.1, 6.4, 7.2)))


def test_omron_joins_date_and_time_in_the_member_s_zone_and_skips_a_failed_reading():
    result = _valid(KNOWN["omron"](KNOWN_DIR / "omron-connect.csv", tz=NY))
    systolic = rows(result, "sample", type="bp.systolic")
    assert [(_local(r), r["value"]) for r in systolic] == [(datetime(2026, 11, 2, 7, 45), 118), (datetime(2026, 11, 1, 21, 10), 124)]
    assert [r["value"] for r in rows(result, "sample", type="bp.diastolic")] == [76, 80]
    assert [r["value"] for r in rows(result, "sample", type="hr")] == [61, 66]
    assert {r["device"] for r in systolic} == {"EVOLV"}


@pytest.mark.parametrize("name", ["openscale-v2.csv", "openscale-v3.csv"])
def test_openscale_reads_both_versions_and_turns_muscle_percent_into_kg(name):
    result = _valid(KNOWN["openscale"](KNOWN_DIR / name, tz=NY))
    got = {t: [r["value"] for r in rows(result, "sample", type=t)] for t in result.stats["types"]}
    assert got == {"weight": [78.2, 77.9], "body_fat": [21.5], "body_water": [55.1], "lean_mass": [61.4], "bone_mass": [3.1],
                   "muscle_mass": [pytest.approx(40.2 * 78.2 / 100)]}
    assert _local(rows(result, "sample", type="weight")[0]) == datetime(2026, 11, 1, 7, 12)
    assert bool(result.warnings) == ("v3" in name)


def test_cronometer_daily_summary_and_servings_give_the_local_day_s_totals():
    summary = _valid(KNOWN["cronometer"](KNOWN_DIR / "cronometer-dailysummary.csv", tz=NY))
    by = {(r["date"], r["type"]): r["value"] for r in rows(summary, "daily")}
    assert by[(date(2026, 11, 1), "nutrition.energy")] == 2104.5
    assert by[(date(2026, 11, 2), "nutrition.protein")] == 130.2 and not any(t == "nutrition.water" for _, t in by)
    assert not any(d == date(2026, 11, 3) for d, _ in by), "a day with nothing logged is no day of eating nothing"
    servings = _valid(KNOWN["cronometer"](KNOWN_DIR / "cronometer-servings.csv", tz=NY))
    by = {(r["date"], r["type"]): r["value"] for r in rows(servings, "daily")}
    assert by[(date(2026, 11, 1), "nutrition.energy")] == pytest.approx(152 + 2.4 + 125)
    assert by[(date(2026, 11, 1), "nutrition.caffeine")] == 95 and by[(date(2026, 11, 1), "nutrition.alcohol")] == 15.8


def _macrofactor(tmp_path, sheet="Quick Export", weight="Weight (lb)"):
    header = ["Date", "Expenditure", "Trend Weight (lb)", weight, "Calories (kcal)", "Protein (g)", "Carbs (g)", "Fat (g)",
              "Fiber (g)", "Alcohol (g)", "Sodium (mg)", "Caffeine (mg)", "Water (g)", "Sugars (g)", "Steps"]
    days = [["46327", "2400", "171.2", "172.4", "2210", "160", "230", "70", "30", "0", "2100", "190", "2500", "60", "8000"],
            ["2026-11-02", "2390", "171.0", "", "1980.5", "150", "200", "65", "25", "14", "1900", "95", "2100", "40", "9000"],
            ["46329", "2380", "170.9", "171.0", "0", "", "", "", "", "", "", "", "", "", ""]]
    inline = lambda ref, v: f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'  # noqa: E731
    col = lambda i: chr(65 + i)  # noqa: E731
    body = "".join(f'<row r="{n + 1}">' + "".join(inline(f"{col(i)}{n + 1}", v) if not v.replace(".", "").isdigit() else
                                                 f'<c r="{col(i)}{n + 1}"><v>{v}</v></c>' for i, v in enumerate(r) if v) + "</row>"
                   for n, r in enumerate([header, *days]))
    return write(tmp_path / "MacroFactor.xlsx", workbook_parts({"User Profile": "", sheet: body}))


def test_macrofactor_reads_the_quick_export_and_places_a_weigh_in_at_noon(tmp_path):
    result = _valid(KNOWN["macrofactor"](_macrofactor(tmp_path), tz=NY))
    by = {(r["date"], r["type"]): r["value"] for r in rows(result, "daily")}
    assert by[(date(2026, 11, 1), "nutrition.energy")] == 2210 and by[(date(2026, 11, 2), "nutrition.alcohol")] == 14
    assert not any(d == date(2026, 11, 3) for d, _ in by)
    weights = rows(result, "sample", type="weight")
    assert [(_local(r), r["value"]) for r in weights] == [(datetime(2026, 11, 1, 12), pytest.approx(172.4 * LB)),
                                                         (datetime(2026, 11, 3, 12), pytest.approx(171.0 * LB))]


def test_macrofactor_refuses_a_file_that_is_not_its_workbook(tmp_path):
    with pytest.raises(WrongFileError, match="isn’t an export from MacroFactor"):
        KNOWN["macrofactor"](KNOWN_DIR / "hevy-workouts.csv")
    with pytest.raises(WrongFileError, match="no Quick Export sheet"):
        KNOWN["macrofactor"](_macrofactor(tmp_path, sheet="Budget"))


def test_hevy_sums_sets_into_sessions_and_a_daily_volume(tmp_path):
    result = _valid(KNOWN["hevy"](KNOWN_DIR / "hevy-workouts.csv", tz=NY))
    workouts = rows(result, "interval", type="workout")
    assert [(_local(r, "start"), r["value"], json.loads(r["attrs"])) for r in workouts] == [
        (datetime(2026, 11, 1, 7, 30), 3660, {"sport": "strength", "sets": 4, "reps": 28, "volume_kg": 1350.0}),
        (datetime(2026, 11, 2, 18, 5), 3900, {"sport": "strength", "sets": 3, "reps": 9, "volume_kg": 900.0}),
    ]
    assert [(r["date"], r["value"]) for r in rows(result, "daily", type="strength.volume")] == [(date(2026, 11, 1), 1350), (date(2026, 11, 2), 900)]
    lbs = tmp_path / "workouts.csv"
    lbs.write_text("title,start_time,end_time,description,exercise_title,superset_id,reps,weight_lbs,set_index,set_type\n"
                   "Push,2026-11-03T07:00:00-05:00,2026-11-03T08:00:00-05:00,,Bench Press,,5,200,0,normal\n")
    [day] = rows(_valid(KNOWN["hevy"](lbs)), "daily", type="strength.volume")
    assert day["value"] == pytest.approx(round(1000 * LB, 1))


def test_peloton_reads_each_class_s_zone_and_files_meditation_as_mindful():
    result = _valid(KNOWN["peloton"](KNOWN_DIR / "peloton-workouts.csv", tz="Europe/London"))
    workouts = rows(result, "interval", type="workout")
    assert [(r["start"], r["tz_offset_min"], r["value"]) for r in workouts] == [
        (datetime(2026, 11, 1, 12, 36, tzinfo=UTC), -300, 1800), (datetime(2026, 11, 1, 13, 10, tzinfo=UTC), -300, 600),
        (datetime(2026, 11, 3, 0, 11, tzinfo=UTC), -300, 1200)]
    ride = json.loads(workouts[0]["attrs"])
    assert ride == {"sport": "cycling", "kcal": 430, "hr_avg": 148.34, "distance_m": pytest.approx(9.82 * 1609.344)}
    assert [json.loads(r["attrs"])["sport"] for r in workouts] == ["cycling", "stretching", "running"]
    [sit] = rows(result, "interval", type="mindful")
    assert sit["end"] - sit["start"] == timedelta(minutes=5)


def test_a_naive_time_needs_the_member_s_zone():
    with pytest.raises(ValueError, match="--tz"):
        KNOWN["omron"](KNOWN_DIR / "omron-connect.csv")


@pytest.mark.parametrize("source", sorted(set(KNOWN) - {"macrofactor"}))
def test_a_file_of_another_kind_is_refused_in_one_plain_sentence(source, tmp_path):
    other = KNOWN_DIR / ("peloton-workouts.csv" if source != "peloton" else "hevy-workouts.csv")
    with pytest.raises(WrongFileError) as wrong:
        KNOWN[source](other, tz=NY)
    assert str(wrong.value).startswith("This file isn’t an export from ") and "columns aren’t the ones" in str(wrong.value)
    binary = tmp_path / "export.zip"
    binary.write_bytes(b"PK\x03\x04" + bytes(range(256)) * 8)
    with pytest.raises(WrongFileError):
        KNOWN[source](binary, tz=NY)


def test_the_command_passes_the_member_s_zone(tmp_path):
    out = tmp_path / "out"
    run_cli(KNOWN_DIR / "omron-connect.csv", "--source", "omron", "--tz", NY, "--out", out)
    summary = json.loads((out / "summary.json").read_text())
    assert summary["source"] == "omron" and summary["types"] == {"bp.diastolic": 2, "bp.systolic": 2, "hr": 2}


STELO = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Record type="HKQuantityTypeIdentifierBloodGlucose" sourceName="Stelo" sourceVersion="1.2" unit="mg/dL" startDate="2026-11-02 07:15:00 -0500" endDate="2026-11-02 07:15:00 -0500" value="104"/>
 <Record type="HKQuantityTypeIdentifierBloodGlucose" sourceName="Stelo" sourceVersion="1.2" unit="mmol&lt;180.1558800000541&gt;/L" startDate="2026-11-02 07:30:00 -0500" endDate="2026-11-02 07:30:00 -0500" value="6.1"/>
</HealthData>
"""


def test_stelo_glucose_reaches_the_record_through_apple_health_as_its_own_stream(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(STELO)
    glucose = rows(_valid(import_apple(path)), "sample", type="glucose")
    assert {r["source"] for r in glucose} == {"apple.stelo"}
    assert [r["value"] for r in glucose] == [104, pytest.approx(6.1 * 18.0156, rel=1e-3)]


OMRON_HEAD = "Date,Time,Systolic (mmHg),Diastolic (mmHg),Pulse (bpm),Device\n"


def _omron(tmp_path, days: list[str]):
    f = tmp_path / "omron.csv"
    f.write_text(OMRON_HEAD + "".join(f"{d},07:00,120,80,60,M7\n" for d in days))
    return f


def test_omron_reads_day_first_outside_the_americas_and_month_first_inside(tmp_path):
    f = _omron(tmp_path, ["05/11/2026", "06/11/2026"])
    uk = {r["t"].date() for r in rows(KNOWN["omron"](f, tz="Europe/London"), "sample")}
    us = {r["t"].date() for r in rows(KNOWN["omron"](f, tz=NY), "sample")}
    assert uk == {date(2026, 11, 5), date(2026, 11, 6)} and us == {date(2026, 5, 11), date(2026, 6, 11)}


def test_omron_reads_a_long_file_whose_first_unambiguous_day_comes_late(tmp_path):
    days = [f"{d:02d}/{m:02d}/2026" for m in range(1, 13) for d in range(1, 13)] * 2 + ["13/01/2026", "garbled"]
    result = _valid(KNOWN["omron"](_omron(tmp_path, days), tz="Europe/London"))
    assert date(2026, 1, 13) in {r["t"].date() for r in rows(result, "sample")}
    assert result.warnings == ["skipped 1 row with an unreadable time"]


def test_openscale_v3_reads_day_first_dates(tmp_path):
    f = tmp_path / "openscale.csv"
    f.write_text("DATE,TIME,SOURCE,BMI,BODY_FAT,BONE,LBM,MUSCLE,VISCERAL_FAT,WATER,WEIGHT\n"
                 "01.11.2026,07:12,MANUAL,24.1,21.5,3.1,61.4,40.2,9.0,55.1,78.2\n")
    [w] = rows(_valid(KNOWN["openscale"](f, tz="Europe/Berlin")), "sample", type="weight")
    assert w["t"].date() == date(2026, 11, 1)
