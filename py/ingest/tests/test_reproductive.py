"""Reproductive and sexual health data is dropped at parse unless the member has turned collection on, from every source."""

import io
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from conftest import FIXTURES, rows
from selftrials_core import reproductive
from selftrials_ingest import __main__ as cli
from selftrials_ingest import apple, import_apple, import_csv, import_oura, import_whoop, sync
from selftrials_ingest.common import Collector
from selftrials_ingest.generic_csv import CsvMapping

UTC = timezone.utc
NAMES = ("menstru", "sexual", "ovulation", "contracept", "pregnan", "lactation", "cervical", "basal", '"period"', "cycle", "cramps", "had_sex")

APPLE = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <ExportDate value="2026-01-10 08:00:00 -0500"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Ana’s Apple Watch" unit="count/min" startDate="2026-01-05 07:30:00 -0500" endDate="2026-01-05 07:30:00 -0500" value="62"/>
 <Record type="HKCategoryTypeIdentifierMenstrualFlow" sourceName="Health" startDate="2026-01-03 00:00:00 -0500" endDate="2026-01-03 00:00:00 -0500" value="HKCategoryValueMenstrualFlowHeavy">
  <MetadataEntry key="HKMenstrualCycleStart" value="1"/>
 </Record>
 <Record type="HKCategoryTypeIdentifierMenstrualFlow" sourceName="Health" startDate="2026-01-04 00:00:00 -0500" endDate="2026-01-04 00:00:00 -0500" value="HKCategoryValueMenstrualFlowLight"/>
 <Record type="HKCategoryTypeIdentifierMenstrualFlow" sourceName="Health" startDate="2026-01-04 08:00:00 -0500" endDate="2026-01-04 08:00:00 -0500" value="HKCategoryValueMenstrualFlowMedium"/>
 <Record type="HKQuantityTypeIdentifierBasalBodyTemperature" sourceName="Health" unit="degF" startDate="2026-01-05 06:30:00 -0500" endDate="2026-01-05 06:30:00 -0500" value="97.7"/>
 <Record type="HKCategoryTypeIdentifierSexualActivity" sourceName="Health" startDate="2026-01-05 22:00:00 -0500" endDate="2026-01-05 22:00:00 -0500" value="HKCategoryValueNotApplicable">
  <MetadataEntry key="HKSexualActivityProtectionUsed" value="1"/>
 </Record>
 <Record type="HKCategoryTypeIdentifierOvulationTestResult" sourceName="Clue" startDate="2026-01-06 08:00:00 -0500" endDate="2026-01-06 08:00:00 -0500" value="HKCategoryValueOvulationTestResultLuteinizingHormoneSurge"/>
 <Record type="HKCategoryTypeIdentifierCervicalMucusQuality" sourceName="Clue" startDate="2026-01-06 08:05:00 -0500" endDate="2026-01-06 08:05:00 -0500" value="HKCategoryValueCervicalMucusQualityEggWhite"/>
 <Record type="HKCategoryTypeIdentifierContraceptive" sourceName="Health" startDate="2026-01-01 00:00:00 -0500" endDate="2026-01-31 00:00:00 -0500" value="HKCategoryValueContraceptiveOral"/>
 <Record type="HKCategoryTypeIdentifierPregnancyTestResult" sourceName="Health" startDate="2026-01-07 07:00:00 -0500" endDate="2026-01-07 07:00:00 -0500" value="HKCategoryValuePregnancyTestResultNegative"/>
 <Record type="HKCategoryTypeIdentifierLactation" sourceName="Health" startDate="2026-01-02 00:00:00 -0500" endDate="2026-01-09 00:00:00 -0500" value="HKCategoryValueNotApplicable"/>
 <Record type="HKCategoryTypeIdentifierHeadache" sourceName="Health" startDate="2026-01-06 12:00:00 -0500" endDate="2026-01-06 13:00:00 -0500" value="HKCategoryValueSeverityMild"/>
</HealthData>
"""


def _no_names(result) -> None:
    """Nothing the person sees or the database keeps may name what was left out."""
    words = json.dumps(result.summary()).lower()
    assert not any(n in words for n in NAMES), words


def _apple(tmp_path: Path, **kw):
    path = tmp_path / "export.xml"
    path.write_text(APPLE)
    return import_apple(path, **kw)


def test_collector_drops_the_category_unless_told_to_keep_it():
    off, on = Collector(), Collector(reproductive=True)
    for out in (off, on):
        out.daily(date(2026, 1, 3), "menstrual.flow", 2.0, "level", "manual")
        out.daily(date(2026, 1, 3), "hr.resting", 54.0, "bpm", "manual")
        out.annotation(date(2026, 1, 3), None, None, "period", "yes", "heavy day", "manual")
        out.annotation(date(2026, 1, 3), None, None, "alcohol", "yes", None, "manual")
    a, b = off.result("manual", []), on.result("manual", [])
    assert [r["type"] for r in rows(a, "daily")] == ["hr.resting"]
    assert [r["tag"] for r in rows(a, "annotation")] == ["alcohol"]
    assert a.summary()["reproductive"] == {"collected": False, "skipped": 2, "files": 0}
    assert {r["type"] for r in rows(b, "daily")} == {"hr.resting", "menstrual.flow"}
    assert {r["tag"] for r in rows(b, "annotation")} == {"period", "alcohol"}
    assert b.summary()["reproductive"] == {"collected": True, "skipped": 0, "files": 0}


def test_apple_off_keeps_only_the_rest_and_counts_without_naming(tmp_path):
    result = _apple(tmp_path)
    assert result.stats["types"] == {"hr": 1}
    assert result.summary()["reproductive"] == {"collected": False, "skipped": 10, "files": 0}
    assert result.stats["skipped_types"] == {"HKCategoryTypeIdentifierHeadache": 1}
    _no_names(result)


def test_apple_on_brings_flow_temperature_and_tags(tmp_path):
    result = _apple(tmp_path, reproductive=True)
    flow = {(r["date"].isoformat(), r["value"]) for r in rows(result, "daily", type="menstrual.flow")}
    assert flow == {("2026-01-03", 3.0), ("2026-01-04", 2.0)}
    assert {r["source"] for r in rows(result, "daily", type="menstrual.flow")} == {"apple.health"}
    [bbt] = rows(result, "sample", type="basal_body_temp")
    assert bbt["value"] == pytest.approx(36.5, abs=0.01) and bbt["unit"] == "degC"
    assert bbt["t"] == datetime(2026, 1, 5, 11, 30, tzinfo=UTC) and bbt["tz_offset_min"] == -300
    tags = {(r["tag"], r["value"], r["date"].isoformat()) for r in rows(result, "annotation")}
    assert tags == {
        ("sexual_activity", "protected", "2026-01-05"),
        ("ovulation_test_result", "luteinizing_hormone_surge", "2026-01-06"),
        ("cervical_mucus_quality", "egg_white", "2026-01-06"),
        ("contraceptive", "oral", "2026-01-01"),
        ("pregnancy_test_result", "negative", "2026-01-07"),
        ("lactation", None, "2026-01-02"),
    }
    assert result.summary()["reproductive"] == {"collected": True, "skipped": 0, "files": 0}


def test_apple_maps_exactly_the_listed_identifiers_and_nothing_else_reproductive():
    """Fails when someone maps a new HealthKit type that reads as reproductive health without putting it on the list."""
    assert set(apple.REPRODUCTIVE) == reproductive.apple()
    assert not set(apple.QUANTITY) & reproductive.apple()
    for hk in [*apple.QUANTITY, apple.SLEEP, apple.MINDFUL]:
        assert not reproductive.is_text(reproductive.apple_tag(hk)), f"{hk} reads as reproductive: list it in schema/reproductive.yaml"
    for kind in apple.QUANTITY.values():
        assert not reproductive.is_type(kind)


def _oura_export(tmp_path: Path) -> Path:
    root = tmp_path / "oura" / "App Data"
    root.mkdir(parents=True)
    (root / "enhancedtag.csv").write_text(
        "id;comment;custom_tag_name;end_day;end_time;start_day;start_time;tag_type_code\n"
        "a1;;;;;2026-01-04;2026-01-04T20:00:00.000-05:00;tag_sleep_alcohol\n"
        "a2;cramps all day;;;;2026-01-05;2026-01-05T08:00:00.000-05:00;tag_generic_period\n"
        "a3;;Had sex;;;2026-01-05;2026-01-05T23:00:00.000-05:00;custom\n"
    )
    (root / "dailycyclephases.csv").write_text("id;day;phase\nb1;2026-01-05;menstrual\n")
    return tmp_path / "oura"


def test_oura_export_off_drops_cycle_tags_and_does_not_name_the_cycle_file(tmp_path):
    result = import_oura(_oura_export(tmp_path))
    assert [r["tag"] for r in rows(result, "annotation")] == ["alcohol"]
    assert result.summary()["reproductive"] == {"collected": False, "skipped": 2, "files": 1}
    assert "dailycyclephases" not in result.stats["skipped_files"]
    _no_names(result)


def test_oura_export_on_keeps_the_tags_and_names_the_unmapped_file(tmp_path):
    result = import_oura(_oura_export(tmp_path), reproductive=True)
    assert {r["tag"] for r in rows(result, "annotation")} == {"alcohol", "period", "had_sex"}
    assert result.summary()["reproductive"] == {"collected": True, "skipped": 0, "files": 0}
    assert "dailycyclephases" in result.stats["skipped_files"]


OURA_API = {"enhanced_tag": [
    {"id": "t1", "tag_type_code": "tag_generic_period", "start_time": "2026-01-05T08:00:00-05:00", "end_time": None,
     "start_day": "2026-01-05", "end_day": None, "comment": "cramps", "custom_name": None},
    {"id": "t2", "tag_type_code": "tag_sleep_alcohol", "start_time": "2026-01-04T20:00:00-05:00", "end_time": None,
     "start_day": "2026-01-04", "end_day": None, "comment": None, "custom_name": None},
    {"id": "t3", "tag_type_code": "custom", "start_time": "2026-01-04T23:00:00-05:00", "end_time": None,
     "start_day": "2026-01-04", "end_day": None, "comment": None, "custom_name": "Had sex"},
]}


def test_oura_live_sync_drops_cycle_tags_unless_on():
    off = sync.normalize("oura", OURA_API)
    on = sync.normalize("oura", OURA_API, reproductive=True)
    assert [r["tag"] for r in rows(off, "annotation")] == ["alcohol"]
    assert {r["tag"] for r in rows(on, "annotation")} == {"alcohol", "period", "had_sex"}
    _no_names(off)


@pytest.mark.parametrize("provider", sorted(sync.NORMALIZERS))
def test_every_live_normalizer_reports_the_choice(provider):
    fixture = FIXTURES / "live" / f"{provider}.json"
    docs = json.loads(fixture.read_text()) if fixture.exists() else OURA_API
    assert sync.normalize(provider, docs).summary()["reproductive"]["collected"] is False
    assert sync.normalize(provider, docs, reproductive=True).summary()["reproductive"]["collected"] is True


def _whoop_export(tmp_path: Path) -> Path:
    root = tmp_path / "whoop"
    root.mkdir()
    (root / "journal_entries.csv").write_text(
        "Cycle start time,Cycle end time,Cycle timezone,Question text,Answered yes,Notes\n"
        "2026-01-06 23:41:12,,UTC-05:00,Have any alcoholic drinks?,false,\n"
        "2026-01-06 23:41:12,,UTC-05:00,Have sexual activity?,true,with my partner\n"
        "2026-01-05 23:58:03,2026-01-06 23:41:12,UTC-05:00,Are you currently menstruating?,true,\n"
    )
    (root / "menstrual_cycles.csv").write_text("Cycle start,Phase\n2026-01-01,follicular\n")
    return root


def test_whoop_journal_off_drops_sexual_and_cycle_answers(tmp_path):
    result = import_whoop(_whoop_export(tmp_path))
    assert [r["tag"] for r in rows(result, "annotation")] == ["have_any_alcoholic_drinks"]
    assert result.summary()["reproductive"] == {"collected": False, "skipped": 2, "files": 1}
    _no_names(result)


def test_whoop_journal_on_keeps_them(tmp_path):
    result = import_whoop(_whoop_export(tmp_path), reproductive=True)
    tags = {r["tag"]: r["note"] for r in rows(result, "annotation")}
    assert tags["have_sexual_activity"] == "with my partner" and "are_you_currently_menstruating" in tags


CSV = "time,flow,bbt,rhr\n2026-01-03T07:00:00-05:00,3,97.6,55\n2026-01-04T07:00:00-05:00,2,97.5,56\n"
MEASURES = CsvMapping(timestamp="time", measures=[
    {"value": "flow", "type": "menstrual.flow"}, {"value": "bbt", "type": "basal_body_temp", "unit": "degF"},
    {"value": "rhr", "type": "hr.resting"},
])


def test_csv_columns_mapped_to_the_category_are_dropped_unless_on(tmp_path):
    path = tmp_path / "cycle.csv"
    path.write_text(CSV)
    off, on = import_csv(path, MEASURES), import_csv(path, MEASURES, reproductive=True)
    assert off.stats["types"] == {"hr.resting": 2}
    assert off.summary()["reproductive"] == {"collected": False, "skipped": 4, "files": 0}
    assert on.stats["types"] == {"hr.resting": 2, "menstrual.flow": 2, "basal_body_temp": 2}
    _no_names(off)


def test_a_csv_label_that_names_the_category_is_counted_not_named(tmp_path):
    path = tmp_path / "long.csv"
    path.write_text("time,what,value\n2026-01-03T07:00:00-05:00,Period flow,3\n2026-01-03T07:00:00-05:00,Mystery,1\n")
    result = import_csv(path, CsvMapping(timestamp="time", value="value", type_column="what"))
    assert result.stats["unknown_types"] == {"Mystery": 1}
    assert result.summary()["reproductive"] == {"collected": False, "skipped": 1, "files": 0}
    _no_names(result)


def test_the_import_command_is_off_unless_told(tmp_path, monkeypatch):
    path = tmp_path / "export.xml"
    path.write_text(APPLE)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    cli.main([str(path), "--source", "apple", "--out", str(tmp_path / "off")])
    cli.main([str(path), "--source", "apple", "--out", str(tmp_path / "on"), "--reproductive", "collect"])
    off = json.loads((tmp_path / "off" / "summary.json").read_text())
    on = json.loads((tmp_path / "on" / "summary.json").read_text())
    assert off["reproductive"] == {"collected": False, "skipped": 10, "files": 0}
    assert on["reproductive"]["collected"] is True and on["types"]["menstrual.flow"] == 2


def test_the_sync_command_is_off_unless_told(tmp_path, monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    for flag, batch in ((), "b1"), (("--reproductive", "collect"), "b2"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(OURA_API)))
        sync.main(["normalize", "--provider", "oura", "--staging", str(tmp_path), "--batch", batch, *flag])
    first, second = (json.loads(line) for line in out.getvalue().strip().splitlines())
    assert first["tags"] == {"alcohol": 1} and first["reproductive"]["skipped"] == 2
    assert second["tags"] == {"alcohol": 1, "had_sex": 1, "period": 1}


SOURCE_AND_SPELLING = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <ExportDate value="2026-01-10 08:00:00 -0500"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Ovia Pregnancy" unit="count/min" startDate="2026-01-05 07:30:00 -0500" endDate="2026-01-05 07:30:00 -0500" value="62"/>
 <Record type="HKCategoryTypeIdentifierMenstrualFlow" sourceName="Health" startDate="2026-01-03 00:00:00 -0500" endDate="2026-01-03 00:00:00 -0500" value="HKCategoryValueVaginalBleedingHeavy"/>
</HealthData>
"""


def test_an_app_named_for_the_category_is_not_named_in_the_source_while_off(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(SOURCE_AND_SPELLING)
    off = import_apple(path)
    assert {r["source"] for r in rows(off, "sample")} == {"apple.app"}
    on = import_apple(path, reproductive=True)
    assert "apple.ovia_pregnancy" in {r["source"] for r in rows(on, "sample")}


BRANDED = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <ExportDate value="2026-01-10 08:00:00 -0500"/>
 <Record type="HKQuantityTypeIdentifierBodyTemperature" sourceName="Natural Cycles" device="&lt;&lt;HKDevice: 0x1&gt;, name:Ovia Fertility Thermometer, manufacturer:X, model:T1, hardware:1, software:2&gt;" unit="degC" startDate="2026-01-05 07:30:00 -0500" endDate="2026-01-05 07:30:00 -0500" value="36.6"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Flo" unit="count/min" startDate="2026-01-05 07:30:00 -0500" endDate="2026-01-05 07:30:00 -0500" value="62"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Ana’s Apple Watch" unit="count/min" startDate="2026-01-05 07:31:00 -0500" endDate="2026-01-05 07:31:00 -0500" value="63"/>
</HealthData>
"""


def test_a_source_or_device_named_for_an_app_or_maker_of_the_category_is_not_named_while_off(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(BRANDED)
    off = rows(import_apple(path), "sample")
    assert sorted((r["source"], r["device"]) for r in off) == [("apple.app", None), ("apple.app", None), ("apple.apple_watch", None)]
    on = rows(import_apple(path, reproductive=True), "sample")
    assert {r["source"] for r in on} == {"apple.natural_cycles", "apple.flo", "apple.apple_watch"}
    assert "Ovia Fertility Thermometer (1), software 2" in {r["device"] for r in on}
    out = Collector()
    out.sample(1, 0, "hr", 60.0, "bpm", "csv", "Clue Band")
    out.daily(date(2026, 1, 3), "hr.resting", 54.0, "bpm", "garmin.ovia")
    kept = out.result("csv", [])
    assert [(r["source"], r["device"]) for r in rows(kept, "sample")] == [("csv", None)]
    assert [r["source"] for r in rows(kept, "daily")] == ["garmin.app"]


def test_flow_reads_in_ios_18s_vaginal_bleeding_spelling_too(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text(SOURCE_AND_SPELLING)
    on = import_apple(path, reproductive=True)
    flow = [r for r in rows(on, "daily") if r["type"] == "menstrual.flow"]
    assert [r["value"] for r in flow] == [3.0]


def test_an_apple_export_without_its_xml_is_refused_without_naming_the_file(tmp_path):
    import zipfile

    path = tmp_path / "Period tracker export.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("notes.txt", "nothing here")
    with pytest.raises(ValueError) as refused:
        import_apple(path)
    assert "export.xml" in str(refused.value) and "Period" not in str(refused.value)


SPELLINGS = ["PMSSymptoms", "IUDCheck", "HCGLevel", "ＰＥＲＩＯＤ", "pe­riod"]


def test_an_oura_export_tag_or_whoop_question_is_read_as_written_before_it_becomes_a_tag(tmp_path):
    oura = tmp_path / "oura" / "App Data"
    oura.mkdir(parents=True)
    (oura / "enhancedtag.csv").write_text(
        "id;comment;custom_tag_name;end_day;end_time;start_day;start_time;tag_type_code\n"
        + "".join(f"c{i};;{name};;;2026-01-05;2026-01-05T08:00:00.000-05:00;custom\n" for i, name in enumerate(SPELLINGS))
    )
    assert rows(import_oura(tmp_path / "oura"), "annotation") == []
    whoop = tmp_path / "whoop"
    whoop.mkdir()
    (whoop / "journal_entries.csv").write_text(
        "Cycle start time,Cycle end time,Cycle timezone,Question text,Answered yes,Notes\n"
        + "".join(f"2026-01-06 23:41:12,,UTC-05:00,{name}?,true,\n" for name in SPELLINGS)
    )
    assert rows(import_whoop(whoop), "annotation") == []


LATE_PMS = ["late PMS", "late PMS symptoms", "Late PMS cramps", "LATE PMS", "very late PMS this month"]


def test_late_pms_is_withheld_however_it_is_written():
    assert [reproductive.is_text(t) for t in LATE_PMS] == [True] * 5


def test_an_oura_export_tag_or_whoop_question_saying_late_pms_is_withheld_as_the_sync_withholds_it(tmp_path):
    oura = tmp_path / "oura" / "App Data"
    oura.mkdir(parents=True)
    (oura / "enhancedtag.csv").write_text(
        "id;comment;custom_tag_name;end_day;end_time;start_day;start_time;tag_type_code\n"
        + "".join(f"c{i};;{name};;;2026-01-05;2026-01-05T08:00:00.000-05:00;custom\n" for i, name in enumerate(LATE_PMS))
    )
    assert rows(import_oura(tmp_path / "oura"), "annotation") == []
    whoop = tmp_path / "whoop"
    whoop.mkdir()
    (whoop / "journal_entries.csv").write_text(
        "Cycle start time,Cycle end time,Cycle timezone,Question text,Answered yes,Notes\n"
        + "".join(f"2026-01-06 23:41:12,,UTC-05:00,{name}?,true,\n" for name in LATE_PMS)
    )
    assert rows(import_whoop(whoop), "annotation") == []


def test_lab_results_of_the_category_are_withheld_unless_collected():
    from datetime import date

    from selftrials_core import labs
    from selftrials_ingest.common import Collector

    marker = next(m for m, spec in labs.markers().items() if spec.get("reproductive"))
    unit = labs.markers()[marker]["unit"]
    hcg = labs.Reading(marker, unit, None if unit == "text" else 1.0, "Negative" if unit == "text" else None, None, None,
                       None, {"name": labs.markers()[marker]["label"]})
    unlisted = labs.Reading("lab.other", "", None, "Not detected", None, None, None, {"name": "Chlamydia trachomatis RNA"})
    ldl = labs.Reading("lab.ldl_c", "mg_dL", 98.0, None, None, None, 99.0, {"name": "LDL-C"})
    off, on = Collector(), Collector(reproductive=True)
    for c in (off, on):
        for r in (hcg, unlisted, ldl):
            c.lab(date(2026, 1, 5), None, None, r, "lab")
    kept = off.result("lab", []).tables["result"]["type"].to_pylist()
    assert kept == ["lab.ldl_c"] and off.withheld["records"] == 2
    assert sorted(on.result("lab", []).tables["result"]["type"].to_pylist()) == sorted([marker, "lab.ldl_c", "lab.other"])
