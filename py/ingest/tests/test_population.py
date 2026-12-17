import hashlib
import json
import shutil
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import FIXTURES
from selftrials_core import schema
from selftrials_core.store import Store
from selftrials_ingest.population import READERS, Column, Reader, Table, hour_of, import_population, main, number

DAILY = FIXTURES / "population" / "daily.csv"
HOURLY = FIXTURES / "population" / "hourly.csv"
PREFIX = "_outside/10.1234-study.1"
AT = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
UTC = timezone.utc
# LifeSnaps' daily table alone, so one plain file of it can be read.
DAILY_ONLY = replace(READERS["lifesnaps"], tables=READERS["lifesnaps"].tables[:1])


def run(store: Path, path: Path = DAILY, numbers: dict[str, int] | None = None, at: datetime = AT, retired: list[int] = (),
        reader: Reader = DAILY_ONLY) -> dict:
    return import_population(path, "lifesnaps-daily", store, PREFIX, at, numbers, retired, reader)


def person(summary: dict, key: str) -> dict:
    return next(p for p in summary["people"] if p["key"] == key)


def kept(store: Path, head: str) -> dict[tuple[str, date], float]:
    s = Store(store)
    out = {(r["type"], r["date"]): r["value"] for r in s.read(head, "daily").to_pylist()}
    out |= {(r["type"], r["t"].date()): r["value"] for r in s.read(head, "sample").to_pylist()}
    return out


def test_every_kept_value_is_a_canonical_row_in_its_types_unit(tmp_path):
    summary = run(tmp_path)
    types = schema.registry().types
    for p in summary["people"]:
        s = Store(tmp_path)
        for shape in ("daily", "sample"):
            t = s.read(p["head"], shape)
            schema.validate(shape, t)
            for r in t.to_pylist():
                assert r["unit"] == types[r["type"]].unit
                assert r["source"] == "fitbit"
    [vo2] = [r for r in Store(tmp_path).read(person(summary, "b2")["head"], "sample").to_pylist() if r["t"].date() == date(2021, 6, 1)]
    assert vo2["type"] == "vo2max" and vo2["t"] == datetime(2021, 6, 1, 12, 0, tzinfo=timezone.utc) and vo2["tz_offset_min"] == 0
    assert vo2["value"] == 45.0


def test_floors_drop_values_and_nothing_else_in_the_file_is_read(tmp_path):
    summary = run(tmp_path)
    a1 = kept(tmp_path, person(summary, "a1")["head"])
    day = date(2021, 5, 26)
    assert a1[("hr.resting", day)] == 62.0
    for dropped in ("hrv.rmssd.nightly", "spo2.nightly", "sleep.duration", "sleep.efficiency", "steps.total", "skin_temp.nightly"):
        assert (dropped, day) not in a1
    assert ("hr.resting", date(2021, 5, 29)) not in a1
    assert ("steps.total", date(2021, 5, 29)) in a1
    assert {t for t, _ in a1} == {
        "hr.resting", "hrv.rmssd.nightly", "steps.total", "sleep.duration", "sleep.efficiency", "resp_rate.nightly", "spo2.nightly",
        "skin_temp.nightly", "vo2max",
    }
    assert "dropped 6 values at or below its column's floor" in summary["warnings"]
    assert "skipped 1 cell that is not a number" in summary["warnings"]
    assert "skipped 1 row with an unreadable date" in summary["warnings"]
    assert "left out 1 person with no value kept" in summary["warnings"]


def test_summaries_count_people_and_person_days(tmp_path):
    summary = run(tmp_path)
    assert [(p["key"], p["n"], p["days"], p["start"], p["end"], p["arm"]) for p in summary["people"]] == [
        ("a1", 1, 7, "2021-05-24", "2021-05-31", None), ("b2", 2, 8, "2021-06-01", "2021-06-08", None),
        ("c3", 3, 8, "2021-12-28", "2022-01-04", None),
    ]
    assert person(summary, "c3")["types"] == ["sleep.duration", "steps.total"]
    assert (summary["days"], summary["start"], summary["end"]) == (23, "2021-05-24", "2022-01-04")
    measures = {m["type"]: m for m in summary["measures"]}
    assert list(measures)[:3] == ["hr.resting", "hrv.rmssd.nightly", "steps.total"]
    assert measures["hr.resting"] == {"type": "hr.resting", "people": 2, "days": 13, "low": 61.2, "mid": 71.0, "high": 75.8}
    assert measures["steps.total"]["people"] == 3 and measures["steps.total"]["days"] == 6 + 8 + 7
    assert "skin_temp.deviation" not in measures
    assert summary["fingerprint"] == __import__("hashlib").sha256(DAILY.read_bytes()).hexdigest()


def test_numbers_already_given_stay_and_new_people_take_the_next_free_ones(tmp_path):
    summary = run(tmp_path, numbers={"c3": 1})
    assert {p["key"]: p["n"] for p in summary["people"]} == {"c3": 1, "a1": 2, "b2": 3}
    assert number(["x", "y", "z"], {"y": 2}, retired=[1]) == {"y": 2, "x": 3, "z": 4}


def test_a_repeat_import_returns_the_same_heads(tmp_path):
    first = run(tmp_path)
    again = run(tmp_path, numbers={p["key"]: p["n"] for p in first["people"]}, at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert again == first


def test_a_reader_that_keeps_fewer_columns_leaves_no_row_of_a_dropped_type_in_the_new_head(tmp_path):
    first = run(tmp_path)
    table = DAILY_ONLY.tables[0]
    fewer = replace(table, columns={k: c for k, c in table.columns.items() if c.type not in ("steps.total", "vo2max")})
    again = run(tmp_path, numbers={p["key"]: p["n"] for p in first["people"]}, at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                reader=replace(DAILY_ONLY, tables=(fewer,)))
    s = Store(tmp_path)
    for p in again["people"]:
        was = person(first, p["key"])["head"]
        assert p["head"] != was and s.manifest(p["head"])["parent"] == was
        assert {t for t, _ in kept(tmp_path, p["head"])} & {"steps.total", "vo2max"} == set()
        assert s.read(p["head"], "sample").num_rows == 0
    assert ("steps.total", date(2021, 5, 24)) in kept(tmp_path, person(first, "a1")["head"])


def test_a_removed_persons_number_is_never_given_to_someone_new(tmp_path):
    second = run(tmp_path, numbers={"b2": 2, "c3": 3}, retired=[1])
    assert person(second, "a1")["n"] == 4


def test_numbers_come_from_the_arguments_alone_never_from_what_the_store_holds(tmp_path):
    first = run(tmp_path)
    again = run(tmp_path, at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert [(p["key"], p["n"]) for p in again["people"]] == [(p["key"], p["n"]) for p in first["people"]] == [("a1", 1), ("b2", 2), ("c3", 3)]
    assert [p["head"] for p in again["people"]] == [p["head"] for p in first["people"]]


def test_refs_are_written_only_under_the_prefix(tmp_path):
    run(tmp_path)
    refs = sorted(p.relative_to(tmp_path / "refs").as_posix() for p in (tmp_path / "refs").rglob("*") if p.is_file())
    assert refs == [f"{PREFIX}/1", f"{PREFIX}/2", f"{PREFIX}/3"]
    with pytest.raises(ValueError, match="prefix"):
        import_population(DAILY, "lifesnaps", tmp_path, "_outside/../users", AT)
    with pytest.raises(ValueError, match="prefix"):
        import_population(DAILY, "lifesnaps", tmp_path, "outside/10.1234-study.1", AT)


def test_reads_the_table_out_of_a_zip_by_its_name(tmp_path):
    archive = tmp_path / "study.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("study/readme.txt", "not this")
        z.writestr("study/csv/daily_fitbit_sema_df_unprocessed.csv", DAILY.read_bytes())
    assert run(tmp_path / "a", archive) == run(tmp_path / "b")


def test_a_table_without_the_readers_columns_is_refused(tmp_path):
    f = tmp_path / "other.csv"
    f.write_text("id,date,heart\na,2021-01-01,60\n")
    with pytest.raises(ValueError, match="resting_hr"):
        run(tmp_path / "store", f)


def test_the_command_prints_one_json_line_last_and_warnings_on_stderr(tmp_path, capsys):
    assert main([str(lifesnaps_folder(tmp_path)), "--reader", "lifesnaps", "--store", str(tmp_path / "s"), "--prefix", PREFIX,
                 "--at", "2026-11-24T12:00:00Z", "--numbers", json.dumps({"b2": 5}), "--retired", "[1]"]) == 0
    out, err = capsys.readouterr()
    lines = out.strip().splitlines()
    assert len(lines) == 1
    summary = json.loads(lines[0])
    assert [(p["key"], p["n"]) for p in summary["people"]] == [("a1", 2), ("c3", 3), ("f6", 4), ("b2", 5)]
    assert "warning: left out 1 person with no value kept" in err


def lifesnaps_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "rais_anonymized" / "csv_rais_anonymized"
    folder.mkdir(parents=True)
    shutil.copy(DAILY, folder / "daily_fitbit_sema_df_unprocessed.csv")
    shutil.copy(HOURLY, folder / "hourly_fitbit_sema_df_unprocessed.csv")
    return tmp_path / "rais_anonymized"


# ── a table read by the hour ────────────────────────────────────────────────────────────────────────────────────────


def test_an_hourly_table_keeps_heart_rate_at_each_hours_start_and_steps_over_the_hour(tmp_path):
    summary = import_population(lifesnaps_folder(tmp_path), "lifesnaps", tmp_path / "store", PREFIX, AT)
    s = Store(tmp_path / "store")
    a1 = person(summary, "a1")
    samples = sorted((r["t"], r["tz_offset_min"], r["value"]) for r in s.read(a1["head"], "sample").to_pylist() if r["type"] == "hr")
    assert samples == [(datetime(2021, 5, 23, 23, tzinfo=UTC), 0, 61.0), (datetime(2021, 5, 24, 0, tzinfo=UTC), 0, 66.5),
                       (datetime(2021, 5, 24, 1, tzinfo=UTC), 0, 58.7), (datetime(2021, 5, 24, 2, tzinfo=UTC), 0, 55.1)]
    spans = sorted((r["type"], r["start"], r["end"], r["tz_offset_min"], r["value"], r["unit"]) for r in s.read(a1["head"], "interval").to_pylist())
    assert spans == [
        ("steps", datetime(2021, 5, 23, 23, tzinfo=UTC), datetime(2021, 5, 24, 0, tzinfo=UTC), 0, 12.0, "count"),
        ("steps", datetime(2021, 5, 24, 0, tzinfo=UTC), datetime(2021, 5, 24, 1, tzinfo=UTC), 0, 134.0, "count"),
        ("steps", datetime(2021, 5, 24, 1, tzinfo=UTC), datetime(2021, 5, 24, 2, tzinfo=UTC), 0, 0.0, "count"),
    ]
    for shape in ("daily", "sample", "interval"):
        schema.validate(shape, s.read(a1["head"], shape))
    assert kept(tmp_path / "store", a1["head"])[("hr.resting", date(2021, 5, 24))] == 60.0
    assert (a1["days"], a1["start"], a1["end"]) == (8, "2021-05-23", "2021-05-31")
    assert {"hr", "steps", "hr.resting"} <= set(a1["types"])
    assert (person(summary, "f6")["types"], person(summary, "f6")["days"]) == (["hr"], 1)
    assert person(summary, "b2")["types"][-1] == "vo2max" and "steps" in person(summary, "b2")["types"]


def test_an_hourly_measure_is_summed_up_by_its_hours_and_the_days_that_hold_them(tmp_path):
    summary = import_population(lifesnaps_folder(tmp_path), "lifesnaps", tmp_path / "store", PREFIX, AT)
    measures = {m["type"]: m for m in summary["measures"]}
    assert measures["hr"] == {"type": "hr", "every": "hour", "people": 2, "days": 3, "hours": 5, "low": 56.54, "mid": 61.0, "high": 74.6}
    assert {k: measures["steps"][k] for k in ("people", "days", "hours")} == {"people": 2, "days": 3, "hours": 4}
    assert "every" not in measures["hr.resting"] and list(measures)[-2:] == ["hr", "steps"]
    assert summary["days"] == 7 + 1 + 8 + 8 + 1
    for words in ("skipped 1 row repeating a person's hour", "skipped 1 row with an unreadable hour", "dropped 7 values at or below its column's floor"):
        assert words in summary["warnings"]


def test_an_hour_with_no_heart_rate_and_no_steps_was_not_worn_and_steps_never_go_below_zero(tmp_path):
    f = tmp_path / "hourly_fitbit_sema_df_unprocessed.csv"
    f.write_text("id,date,hour,bpm,steps\na,2021-05-24,8,,0\na,2021-05-24,9,61,0\na,2021-05-24,10,,40\na,2021-05-24,11,70,-3\na,2021-05-24,12,nan,0.0\n")
    reader = Reader(source="fitbit", tables=(READERS["lifesnaps"].tables[1],))
    summary = import_population(f, "lifesnaps", tmp_path / "store", PREFIX, AT, reader=reader)
    s, head = Store(tmp_path / "store"), summary["people"][0]["head"]
    assert sorted((r["start"].hour, r["value"]) for r in s.read(head, "interval").to_pylist()) == [(9, 0.0), (10, 40.0)]
    assert sorted((r["t"].hour, r["value"]) for r in s.read(head, "sample").to_pylist()) == [(9, 61.0), (11, 70.0)]
    assert summary["warnings"] == ["dropped 1 value at or below its column's floor", "left out zeros from 2 hours with no sign the tracker was worn"]
    with pytest.raises(ValueError, match="worn"):
        import_population(f, "t", tmp_path / "s", PREFIX, AT, reader=Reader(source="fitbit", tables=(replace(reader.tables[0], worn="temperature"),)))


def test_reads_an_hour_written_whole_with_a_decimal_point_or_as_a_clock_time():
    assert [hour_of(x) for x in ("0", "0.0", "23.0", "9", "14:00", "07:00:00")] == [0, 0, 23, 9, 14, 7]
    for bad in ("24", "-1", "1.5", "14:30", "", "nan", "noon"):
        with pytest.raises(ValueError):
            hour_of(bad)


def test_an_hourly_table_keeps_only_timed_measures_and_a_daily_one_never_a_span(tmp_path):
    f = tmp_path / "h.csv"
    f.write_text("id,date,hour,n\na,2021-01-01,3,10\n")
    hourly = Table(member="h.csv", person="id", date="date", hour="hour", columns={"n": Column("steps.total")})
    with pytest.raises(ValueError, match="steps.total is not a sample or interval measure"):
        import_population(f, "t", tmp_path / "s", PREFIX, AT, reader=Reader(source="fitbit", tables=(hourly,)))
    daily = Table(member="h.csv", person="id", date="date", columns={"n": Column("steps")})
    with pytest.raises(ValueError, match="steps is not a daily or sample measure"):
        import_population(f, "t", tmp_path / "s", PREFIX, AT, reader=Reader(source="fitbit", tables=(daily,)))
    assert not (tmp_path / "s").exists()


# ── readers of several tables, other date formats, and readers declared as JSON ──────────────────────────────────────

FOLDER = "Fitabase Data 4.12.16-5.12.16"
ACTIVITY = """Id,ActivityDate,TotalSteps,TotalDistance,VeryActiveMinutes,Calories
1503960366,4/12/2016,13162,8.5,25,1985
1503960366,4/13/2016,10735,6.97,21,1797
1503960366,4/14/2016,0,0,0,1200
1624580081,4/12/2016,8163,5.31,0,1432
1624580081,4/12/2016,9999,6,0,1500
"""
SLEEP = """Id,SleepDay,TotalSleepRecords,TotalMinutesAsleep,TotalTimeInBed
1503960366,4/12/2016 12:00:00 AM,1,327,346
1503960366,4/13/2016 12:00:00 AM,2,384,407
1927972279,4/12/2016 12:00:00 AM,3,750,775
"""
WEIGHT = """Id,Date,WeightKg,WeightPounds,Fat,BMI,IsManualReport,LogId
1503960366,5/2/2016 11:59:59 PM,52.599998474121,115.963147,22,22.649999618530,True,1462233599000
1624580081,4/13/2016 1:08:52 AM,105.400001525879,232.366,,47.540000915527,False,1460509732000
"""


def fitbit_zip(tmp_path: Path) -> Path:
    archive = tmp_path / "mturkfitbit.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{FOLDER}/dailyActivity_merged.csv", ACTIVITY)
        z.writestr(f"{FOLDER}/heartrate_seconds_merged.csv", "Id,Time,Value\n1,4/12/2016 7:21:00 AM,97\n")
        z.writestr(f"{FOLDER}/sleepDay_merged.csv", SLEEP)
        z.writestr(f"{FOLDER}/weightLogInfo_merged.csv", WEIGHT)
    return archive


def test_a_reader_of_several_tables_merges_each_persons_days_across_them(tmp_path):
    summary = import_population(fitbit_zip(tmp_path), "fitbit-mturk-daily", tmp_path / "store", PREFIX, AT)
    assert [(p["key"], p["n"], p["days"], p["start"], p["end"], p["types"]) for p in summary["people"]] == [
        ("1503960366", 1, 3, "2016-04-12", "2016-05-02", ["body_fat", "sleep.duration", "steps.total", "weight"]),
        ("1624580081", 2, 2, "2016-04-12", "2016-04-13", ["steps.total", "weight"]),
        ("1927972279", 3, 1, "2016-04-12", "2016-04-12", ["sleep.duration"]),
    ]
    a = kept(tmp_path / "store", person(summary, "1503960366")["head"])
    assert a == {
        ("steps.total", date(2016, 4, 12)): 13162.0, ("sleep.duration", date(2016, 4, 12)): 327.0,
        ("steps.total", date(2016, 4, 13)): 10735.0, ("sleep.duration", date(2016, 4, 13)): 384.0,
        ("weight", date(2016, 5, 2)): pytest.approx(52.6), ("body_fat", date(2016, 5, 2)): 22.0,
    }
    assert [m["type"] for m in summary["measures"]] == ["steps.total", "sleep.duration", "weight", "body_fat"]
    assert "dropped 1 value at or below its column's floor" in summary["warnings"]
    assert "skipped 1 row repeating a person's day" in summary["warnings"]


def test_the_same_day_in_two_tables_is_one_day_and_a_table_missing_from_the_archive_is_refused(tmp_path):
    summary = import_population(fitbit_zip(tmp_path), "fitbit-mturk-daily", tmp_path / "store", PREFIX, AT)
    assert summary["days"] == 6
    lone = tmp_path / "lone.zip"
    with zipfile.ZipFile(lone, "w") as z:
        z.writestr(f"{FOLDER}/dailyActivity_merged.csv", ACTIVITY)
    with pytest.raises(ValueError, match="sleepDay_merged.csv is not in lone.zip"):
        import_population(lone, "fitbit-mturk-daily", tmp_path / "other", PREFIX, AT)


def test_reads_iso_month_first_and_day_first_dates(tmp_path):
    from selftrials_ingest.population import day_of

    assert day_of("2021-05-24", "iso") == day_of("2021-05-24T23:10:00Z", "iso") == day_of("2021-05-24 10:00", "iso") == date(2021, 5, 24)
    assert day_of("4/12/2016", "mdy") == day_of("4/12/2016 12:00:00 AM", "mdy") == day_of("04/12/2016 11:59:59 PM", "mdy") == date(2016, 4, 12)
    assert day_of("12/4/2016", "dmy") == day_of("12.04.2016", "dmy") == day_of("12-04-2016 08:30", "dmy") == date(2016, 4, 12)
    for raw, fmt in [("2016-4-12", "iso"), ("4/12/2016", "iso"), ("13/12/2016", "mdy"), ("12/13/2016", "dmy"), ("4/12/16", "mdy"), ("4/12-2016", "mdy"), ("not-a-date", "dmy")]:
        with pytest.raises(ValueError):
            day_of(raw, fmt)


def lifesnaps_json(**changes) -> dict:
    columns = {name: {"type": c.type, "min": c.min} for name, c in READERS["lifesnaps"].tables[0].columns.items()}
    table = {"member": "daily_fitbit_sema_df_unprocessed.csv", "person": "id", "date": "date", "columns": columns} | changes
    return {"source": "fitbit", "tables": [table]}


def test_a_reader_declared_as_json_keeps_what_the_same_reader_by_name_keeps(tmp_path, capsys):
    by_name = run(tmp_path / "a")
    args = ["--store", str(tmp_path / "b"), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"]
    assert main([str(DAILY), "--reader-json", json.dumps(lifesnaps_json()), *args]) == 0
    by_json = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert [{k: v for k, v in p.items() if k != "head"} for p in by_json["people"]] == [{k: v for k, v in p.items() if k != "head"} for p in by_name["people"]]
    assert by_json["measures"] == by_name["measures"] and by_json["warnings"] == by_name["warnings"]
    for p in by_json["people"]:
        assert kept(tmp_path / "b", p["head"]) == kept(tmp_path / "a", person(by_name, p["key"])["head"])


@pytest.mark.parametrize("bad, words", [
    ({"source": "fitbit"}, "tables"),
    (lifesnaps_json(columns={"steps": {"type": "steps.totl"}}), "unknown type"),
    (lifesnaps_json(columns={"steps": {"type": "sleep.session"}}), "daily or sample"),
    (lifesnaps_json(columns={"steps": {"type": "steps.total", "min": float("inf")}}), "finite"),
    (lifesnaps_json(columns={"steps": {"type": "steps.total", "scale": True}}), "number"),
    (lifesnaps_json(columns={"steps": {"type": "steps.total", "unit": "count"}}), "unit"),
    (lifesnaps_json(date_format="ymd"), "date_format"),
    (lifesnaps_json(member="../daily.csv"), "member"),
    (lifesnaps_json(delimiter="|"), "delimiter"),
    (lifesnaps_json(person=""), "person"),
    (lifesnaps_json(columns={"steps": {"type": "steps.total"}, "minutesAsleep": {"type": "steps.total"}}), "twice"),
    ({**lifesnaps_json(), "extra": 1}, "extra"),
])
def test_a_json_reader_is_checked_strictly(tmp_path, capsys, bad, words):
    with pytest.raises(SystemExit):
        main([str(DAILY), "--reader-json", json.dumps(bad), "--store", str(tmp_path), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"])
    assert words in capsys.readouterr().err
    assert not (tmp_path / "refs").exists()


def test_a_ceiling_drops_values_above_it_and_keeps_one_equal_to_it(tmp_path, capsys):
    f = tmp_path / "t.csv"
    f.write_text("who;day;rhr_f\na;12.04.2016;140\na;13.04.2016;212\na;14.04.2016;213\n")
    spec = {"source": "wearable", "tables": [{
        "member": "t.csv", "person": "who", "date": "day", "date_format": "dmy", "delimiter": ";",
        "columns": {"rhr_f": {"type": "body_temp", "scale": 5 / 9, "offset": -160 / 9, "max": 100}},
    }]}
    assert main([str(f), "--reader-json", json.dumps(spec), "--store", str(tmp_path / "s"), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"]) == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["days"] == 2 and "dropped 1 value above its column's ceiling" in summary["warnings"]
    values = sorted(kept(tmp_path / "s", summary["people"][0]["head"]).values())
    assert values == [pytest.approx(60.0), pytest.approx(100.0)]


def _steps(tmp_path: Path, rows: str) -> tuple[Path, str]:
    f = tmp_path / "t.csv"
    f.write_bytes(("id,date,steps\n" + rows).encode("latin-1"))
    spec = {"source": "wearable", "tables": [{"member": "t.csv", "person": "id", "date": "date", "columns": {"steps": {"type": "steps.total", "min": 0, "max": 150000}}}]}
    return f, json.dumps(spec)


def test_a_table_over_its_caps_is_refused_before_anything_is_written(tmp_path):
    rows = "".join(f"p{i},2021-03-0{d},{5000 + i}\n" for i in range(6) for d in (1, 2))
    f, spec = _steps(tmp_path, rows)
    base = [str(f), "--reader-json", spec, "--store", str(tmp_path / "s"), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"]
    with pytest.raises(ValueError, match=r"limit: 6 people, more than the 5 one import takes"):
        main([*base, "--max-people", "5"])
    with pytest.raises(ValueError, match=r"limit: 12 days of data, more than the 11 one import takes"):
        main([*base, "--max-days", "11"])
    assert not (tmp_path / "s").exists()
    assert main([*base, "--max-people", "6", "--max-days", "12"]) == 0


def test_a_byte_that_is_not_utf8_is_read_as_a_mark_and_a_value_past_any_number_is_skipped(tmp_path, capsys):
    f, spec = _steps(tmp_path, "caf\xe9,2021-03-01,7000\ncaf\xe9,2021-03-02,1e308\nb,2021-03-01,8000\n")
    spec = spec.replace('"min": 0, "max": 150000', '"scale": 1e10, "min": 0')
    assert main([str(f), "--reader-json", spec, "--store", str(tmp_path / "s"), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"]) == 0
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert "NaN" not in out and "Infinity" not in out
    summary = json.loads(out)
    assert sorted(p["days"] for p in summary["people"]) == [1, 1]
    assert "skipped 1 cell that is not a number" in summary["warnings"]


def test_refuses_a_kept_column_named_twice_and_tables_past_the_reading_and_month_caps(tmp_path):
    table = Table(member="t.csv", person="id", date="date", columns={"steps": Column(type="steps.total"), "rhr": Column(type="hr.resting")})
    reader = Reader(source="wearable", tables=(table,))
    at = datetime(2026, 11, 27, tzinfo=timezone.utc)
    store = tmp_path / "store"
    twice = tmp_path / "twice.csv"
    twice.write_text("id,date,steps,rhr,steps\np1,2021-03-01,7000,60,12000\np1,2021-03-02,7100,61,12100\n")
    with pytest.raises(ValueError, match="more than once"):
        import_population(twice, "t", store, "_outside/t", at, reader=reader)
    file = tmp_path / "t.csv"
    days = [f"2021-{month:02d}-0{day}" for month in (1, 2, 3) for day in (1, 2)]
    file.write_text("id,date,steps,rhr\n" + "".join(f"p{p},{d},7000,60\n" for p in range(3) for d in days))
    with pytest.raises(ValueError, match="limit: 36 readings, more than the 35"):
        import_population(file, "t", store, "_outside/t", at, reader=reader, max_cells=35)
    with pytest.raises(ValueError, match="limit: 3 people over 9 person-months, more than the 17 files"):
        import_population(file, "t", store, "_outside/t", at, reader=reader, max_files=17)
    weighed = tmp_path / "w.csv"
    weighed.write_text("id,date,steps,kg\n" + "".join(f"p{p},{d},7000,70\n" for p in range(3) for d in days))
    both = Reader(source="wearable", tables=(Table(member="w.csv", person="id", date="date", columns={"steps": Column(type="steps.total"), "kg": Column(type="weight")}),))
    with pytest.raises(ValueError, match="limit: 3 people over 9 person-months, more than the 26 files"):
        import_population(weighed, "t", store, "_outside/t", at, reader=both, max_files=26)
    assert not store.exists() or not any(p.is_file() for p in store.rglob("*"))


# ── a trial's table, by day of the trial and with groups, from a spreadsheet ──────────────────────────────────────────

WHOOP = READERS["whoop-breathwork"]
WHOOP_PREFIX = "_outside/10.5061-dryad.mpg4f4r0v"
HEAD = ["ScrSubjectID", "Days from  Round1 Day1", "Round 1 Exercise", "Pre PANAS Positive Affect", "RHR", "HRV", "Sleep Score",
        "Hours of Sleep", "Sleep Efficiency", "Respiration Rate"]
# As the published sheet holds it: one row per person and day, "." for a missing value, the arm as the sheet names it.
TRIAL_ROWS = [
    ["1000131", "-1", "Box Breathing", "30", "50", "84", "92", "8.0399999999999991", "89", "13.5352"],
    ["1000131", "0", "Box Breathing", ".", "52", "90", "90", ".", "91", "13.5938"],
    ["1000131", "1", "Box Breathing", "31", "49", "95", "88", "7.5", "93", "13.4"],
    ["1000500", "0", "Slow Breathing", ".", "60", "40", "70", "6", "85", "15"],
    ["1000500", "2", "Slow Breathing", ".", ".", ".", ".", ".", ".", "."],
    ["1000900", "-62", "Super Oxygenation", "20", "44", "120", "99", "9.25", "96", "12.8"],
    ["1000900", "35", "Super Oxygenation", "22", "45", "118", "97", "8.5", "95", "12.9"],
    ["1001000", "1.5", "Mindful Meditation", "25", "58", "70", "80", "7", "90", "14"],
    ["1001000", "3", "Mindful Meditation", "25", "10", "70", "80", "7", "90", "14"],
]


def trial_book(path: Path, rows: list[list[str]] = TRIAL_ROWS, head: list[str] = HEAD) -> Path:
    """The trial's sheet as a workbook: text in shared strings, numbers as numbers, as the published file has it."""
    from test_xlsx import workbook_parts, write

    strings: list[str] = []

    def cell(col: int, r: int, value: str) -> str:
        ref = f"{chr(65 + col)}{r}"
        try:
            float(value)
            return f'<c r="{ref}"><v>{value}</v></c>'
        except ValueError:
            if value not in strings:
                strings.append(value)
            return f'<c r="{ref}" t="s"><v>{strings.index(value)}</v></c>'

    body = "".join(f'<row r="{r}">{"".join(cell(i, r, v) for i, v in enumerate(row))}</row>' for r, row in enumerate([head, *rows], start=1))
    return write(path, workbook_parts({"Sheet1": body}, strings))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trial_run(tmp_path: Path, **kw) -> dict:
    book = trial_book(tmp_path / "whoop.xlsx")
    return import_population(book, "whoop-breathwork", tmp_path / "store", WHOOP_PREFIX, AT, workbook_sha256=sha(book), **kw)


def test_the_breathwork_reader_keeps_five_exact_matches_by_day_of_the_trial_with_each_persons_group():
    [table] = WHOOP.tables
    assert (WHOOP.source, table.sheet, table.person, table.date, table.date_format, table.day_add, table.arm, table.missing) == (
        "whoop", "Sheet1", "ScrSubjectID", "Days from  Round1 Day1", "trial-day", 1, "Round 1 Exercise", (".",))
    assert {name: (c.type, c.scale) for name, c in table.columns.items()} == {
        "RHR": ("hr.resting", 1.0), "HRV": ("hrv.rmssd.nightly", 1.0), "Hours of Sleep": ("sleep.duration", 60.0),
        "Sleep Efficiency": ("sleep.efficiency", 1.0), "Respiration Rate": ("resp_rate.nightly", 1.0),
    }
    assert table.arms == {
        "Box Breathing": "Box breathing", "Slow Breathing": "Cyclic sighing", "Super Oxygenation": "Cyclic hyperventilation with retention",
        "Mindful Meditation": "Mindfulness meditation",
    }


def test_the_sheets_first_day_0_becomes_day_1_and_each_day_is_kept_that_many_days_from_the_stores_zero(tmp_path):
    summary = trial_run(tmp_path)
    assert (summary["axis"], summary["days_from"]) == ("day", {"column": "Days from  Round1 Day1", "add": 1})
    assert (summary["start"], summary["end"], summary["first"], summary["last"]) == (None, None, -61, 36)
    assert [(p["key"], p["n"], p["arm"], p["first"], p["last"], p["days"], p["start"], p["end"]) for p in summary["people"]] == [
        ("1000131", 1, "Box breathing", 0, 2, 3, None, None), ("1000500", 2, "Cyclic sighing", 1, 1, 1, None, None),
        ("1000900", 3, "Cyclic hyperventilation with retention", -61, 36, 2, None, None), ("1001000", 4, "Mindfulness meditation", 4, 4, 1, None, None),
    ]
    one = kept(tmp_path / "store", person(summary, "1000131")["head"])
    day = lambda d: date(1970, 1, 1) + timedelta(days=d)  # noqa: E731
    assert one[("hr.resting", day(0))] == 50.0
    assert one[("sleep.duration", day(0))] == pytest.approx(8.04 * 60)
    assert ("sleep.duration", day(1)) not in one
    assert one[("sleep.efficiency", day(2))] == 93.0 and one[("resp_rate.nightly", day(2))] == 13.4
    rows = Store(tmp_path / "store").read(person(summary, "1000131")["head"], "daily").to_pylist()
    assert {r["source"] for r in rows} == {"whoop"}
    assert {r["type"] for r in rows} == {"hr.resting", "hrv.rmssd.nightly", "sleep.duration", "sleep.efficiency", "resp_rate.nightly"}
    assert [m["type"] for m in summary["measures"]] == ["hr.resting", "hrv.rmssd.nightly", "sleep.duration", "sleep.efficiency", "resp_rate.nightly"]


def test_a_dot_is_an_empty_cell_and_a_day_that_isnt_a_whole_number_is_skipped(tmp_path):
    summary = trial_run(tmp_path)
    assert summary["warnings"] == ["dropped 1 value at or below its column's floor", "skipped 1 row with an unreadable day of the trial"]
    assert summary["fingerprint"] == sha(tmp_path / "whoop.xlsx")


def test_a_day_past_ten_years_either_way_once_moved_is_unreadable(tmp_path):
    rows = [["1", "3650", "Box Breathing", ".", "50", "80", "90", "8", "90", "14"], ["1", "-3651", "Box Breathing", ".", "51", "80", "90", "8", "90", "14"]]
    book = trial_book(tmp_path / "w.xlsx", rows)
    summary = import_population(book, "whoop-breathwork", tmp_path / "s", WHOOP_PREFIX, AT, workbook_sha256=sha(book))
    assert (summary["first"], summary["last"], summary["warnings"]) == (-3650, -3650, ["skipped 1 row with an unreadable day of the trial"])


def test_a_person_the_sheet_puts_in_two_groups_keeps_the_first_and_is_counted(tmp_path):
    rows = [*TRIAL_ROWS, ["1000131", "2", "Slow Breathing", ".", "50", "80", "90", "8", "90", "14"]]
    book = trial_book(tmp_path / "w.xlsx", rows)
    summary = import_population(book, "whoop-breathwork", tmp_path / "s", WHOOP_PREFIX, AT, workbook_sha256=sha(book))
    assert person(summary, "1000131")["arm"] == "Box breathing"
    assert "kept the first group of 1 person the table lists in more than one" in summary["warnings"]


def test_the_gate_is_the_workbooks_pinned_sha256_checked_before_it_is_opened(tmp_path, capsys, monkeypatch):
    book = trial_book(tmp_path / "whoop.xlsx")
    pinned = sha(book)
    opened: list[str] = []
    monkeypatch.setattr("selftrials_ingest.population.sheet_rows", lambda *a: opened.append("opened") or iter(()))
    with pytest.raises(PermissionError, match="--workbook-sha256"):
        import_population(book, "whoop-breathwork", tmp_path / "store", WHOOP_PREFIX, AT)
    changed = bytearray(book.read_bytes())
    changed[100] ^= 1
    (tmp_path / "changed.xlsx").write_bytes(bytes(changed))
    with pytest.raises(PermissionError, match="isn’t the workbook its registration pins"):
        import_population(tmp_path / "changed.xlsx", "whoop-breathwork", tmp_path / "store", WHOOP_PREFIX, AT, workbook_sha256=pinned)
    with pytest.raises(PermissionError, match="reads no workbook"):
        import_population(DAILY, "lifesnaps-daily", tmp_path / "store", PREFIX, AT, reader=DAILY_ONLY, workbook_sha256=pinned)
    assert opened == [] and not (tmp_path / "store").exists()
    monkeypatch.undo()
    args = [str(book), "--reader", "whoop-breathwork", "--store", str(tmp_path / "store"), "--prefix", WHOOP_PREFIX, "--at", "2026-12-02T12:00:00Z"]
    assert main([*args, "--workbook-sha256", pinned]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["axis"] == "day"


def test_a_spreadsheet_reader_reads_its_workbook_by_its_own_name_from_a_folder(tmp_path):
    folder = tmp_path / "study"
    folder.mkdir()
    book = trial_book(folder / WHOOP.tables[0].member)
    summary = import_population(folder, "whoop-breathwork", tmp_path / "store", WHOOP_PREFIX, AT, workbook_sha256=sha(book))
    assert len(summary["people"]) == 4
    with pytest.raises(ValueError, match="is not in"):
        import_population(tmp_path, "whoop-breathwork", tmp_path / "s2", WHOOP_PREFIX, AT, workbook_sha256=sha(book))


def test_a_trial_day_table_is_never_read_by_the_hour_and_a_readers_tables_share_one_axis(tmp_path):
    by_hour = replace(WHOOP.tables[0], hour="hour", columns={"RHR": Column("hr", min=20)})
    with pytest.raises(ValueError, match="by day of the trial can’t be read by the hour"):
        trial_run(tmp_path, reader=replace(WHOOP, tables=(by_hour,)))
    mixed = Reader(source="whoop", tables=(WHOOP.tables[0], replace(DAILY_ONLY.tables[0], member="daily.csv")))
    with pytest.raises(ValueError, match="one by day of the trial and one by date"):
        trial_run(tmp_path, reader=mixed)


def test_a_json_reader_can_name_neither_a_sheet_nor_a_day_of_the_trial(tmp_path, capsys):
    for bad, words in [(lifesnaps_json(sheet="Sheet1"), "'sheet'"), (lifesnaps_json(date_format="trial-day"), "date_format"), (lifesnaps_json(missing="."), "'missing'")]:
        with pytest.raises(SystemExit):
            main([str(DAILY), "--reader-json", json.dumps(bad), "--store", str(tmp_path), "--prefix", PREFIX, "--at", "2026-11-24T12:00:00Z"])
        assert words in capsys.readouterr().err
