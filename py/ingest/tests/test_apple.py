import json
import shutil
import zipfile
from datetime import date, datetime, timezone

import pytest

from conftest import FIXTURES, daily, rows, zip_dir
from selftrials_core import schema
from selftrials_ingest import apple
from selftrials_ingest.common import Collector, ParquetSink

XML = FIXTURES / "apple" / "export.xml"
UTC = timezone.utc


@pytest.fixture(scope="module")
def result():
    return apple.import_apple(XML)


@pytest.fixture(scope="module")
def with_labs():
    return apple.import_apple(XML, labs=True)


def _beside(tmp_path, xml_text: str | None = None):
    """The fixture export copied into tmp_path with its folders, so a test can change one file."""
    for folder in ("clinical-records", "electrocardiograms"):
        shutil.copytree(FIXTURES / "apple" / folder, tmp_path / folder)
    (tmp_path / "export.xml").write_text(xml_text if xml_text is not None else XML.read_text())
    return tmp_path / "export.xml"


def test_every_shape_is_present_and_valid(result):
    assert set(result.tables) == set(schema.SHAPES)
    for shape, table in result.tables.items():
        schema.validate(shape, table)


def test_heart_rate_is_utc_plus_capture_offset(result):
    hr = rows(result, "sample", type="hr")
    assert [r["value"] for r in hr] == [62.0, 64.5, 58.0]
    assert hr[0]["t"] == datetime(2026, 1, 5, 12, 30, tzinfo=UTC)
    assert hr[0]["tz_offset_min"] == -300
    assert hr[2]["t"] == datetime(2026, 1, 7, 6, 10, tzinfo=UTC)
    assert hr[2]["tz_offset_min"] == -480
    assert hr[0]["source"] == "apple.apple_watch"
    assert hr[0]["device"] == "Apple Watch (Watch6,2), software 10.2"


def test_the_devices_own_software_version_is_kept(result):
    """The watch's software, else the version of the app that wrote the record, so a person's own updates are known."""
    resting = rows(result, "daily", type="hr.resting")
    assert resting, "resting heart rate is a daily row, with no device column"
    devices = {r["device"] for shape in ("sample", "interval") for r in rows(result, shape)}
    assert "Apple Watch (Watch6,2), software 10.2" in devices
    assert all(d is None or "software" not in d or d.rsplit(", software ", 1)[-1] for d in devices)


def test_a_version_without_a_device_is_still_kept():
    parser = apple._AppleExport(apple.Collector())
    assert parser.device(None, "7.3") == "software 7.3"
    assert parser.device(None, None) is None
    raw = "<<HKDevice: 0x1>, name:Apple Watch, manufacturer:Apple Inc., model:Watch, hardware:Watch7,4, software:11.1>"
    assert parser.device(raw, "11.0") == "Apple Watch (Watch7,4), software 11.1"
    assert parser.device("<<HKDevice: 0x2>, name:Oura, manufacturer:Oura>", "4.9.1") == "Oura, software 4.9.1"


def test_sources_never_carry_the_owners_name(result):
    sources = set()
    for table in result.tables.values():
        sources |= set(table.column("source").to_pylist())
    assert sources == {"apple.apple_watch", "apple.iphone", "apple.oura", "apple.health", "apple.withings", "apple.my_fitness_pal"}


def test_quantities_are_converted_to_canonical_units(result):
    value = lambda shape, kind: [r["value"] for r in rows(result, shape, type=kind)]
    assert value("sample", "weight") == [pytest.approx(165 * 0.45359237)]
    assert value("sample", "spo2") == [pytest.approx(97.0)]
    assert value("sample", "vo2max") == [48.3]
    assert value("sample", "resp_rate") == [14.5]
    assert value("sample", "hrv.sdnn") == [45.2]
    assert value("sample", "glucose") == [pytest.approx(5.5 * 18.015588, rel=1e-6)]
    assert value("interval", "distance") == [pytest.approx(850.0), pytest.approx(804.672)]
    assert value("interval", "active_energy") == [50.5, pytest.approx(100.0)]
    assert len(rows(result, "interval", type="mindful")) == 1


def test_beat_intervals_come_from_the_beats_inside_an_hrv_reading(result):
    [beat] = rows(result, "sample", type="hr.beat_interval")
    assert (beat["t"], beat["tz_offset_min"], beat["value"]) == (datetime(2026, 1, 5, 12, 31, 2, 180000, tzinfo=UTC), -300, 950.0)
    assert (beat["unit"], beat["source"], beat["device"]) == ("ms", "apple.apple_watch", "Apple Watch (Watch6,2), software 10.2")
    assert result.stats["beats"] == {"intervals": 1}


def _hrv(start: str, beats: list[tuple[str, str]], offset: str = "-0500") -> str:
    items = "".join(f'<InstantaneousBeatsPerMinute bpm="{bpm}" time="{t}"/>' for bpm, t in beats)
    return (f'<Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" sourceName="Avery’s Apple Watch" unit="ms" '
            f'startDate="{start} {offset}" endDate="{start} {offset}" value="40">'
            f"<HeartRateVariabilityMetadataList>{items}</HeartRateVariabilityMetadataList></Record>")


def test_beat_intervals_cross_midnight_but_never_a_missing_beat_or_a_gap_between_readings(tmp_path):
    path = tmp_path / "export.xml"
    path.write_text("<HealthData>" + _hrv("2026-01-05 23:59:58", [
        ("60", "23:59:58.50"), ("60", "23:59:59.50"), ("60", "00:00:00.50"), ("61", "00:00:02.48"), ("59", "00:00:03.50"),
        ("abc", "00:00:04.50"), ("60", "00:00:05.50"),
    ]) + _hrv("2026-01-06 00:00:10", [("60", "12:00:10.00 AM"), ("60", "12:00:11.00 AM")])
        + _hrv("2026-07-01 13:15:00", [("75", "1:15:00.40 PM"), ("75", "1:15:01.20 PM")], "+0100") + "</HealthData>")
    got = apple.import_apple(path)
    beats = [(r["t"], r["value"]) for r in rows(got, "sample", type="hr.beat_interval")]
    assert beats == [
        (datetime(2026, 1, 6, 4, 59, 59, 500000, tzinfo=UTC), 1000.0),
        (datetime(2026, 1, 6, 5, 0, 0, 500000, tzinfo=UTC), 1000.0),
        (datetime(2026, 1, 6, 5, 0, 3, 500000, tzinfo=UTC), 1020.0),
        (datetime(2026, 1, 6, 5, 0, 11, tzinfo=UTC), 1000.0),
        (datetime(2026, 7, 1, 12, 15, 1, 200000, tzinfo=UTC), 800.0),
    ]
    assert got.stats["beats"] == {"intervals": 5, "disagree": 1, "unreadable": 1}
    assert any("1 heartbeats with unreadable" in w for w in got.warnings)


def test_a_beat_far_from_its_reading_is_unreadable():
    local_start = (date(2026, 1, 5).toordinal() - date(1970, 1, 1).toordinal()) * 86_400_000_000 + 7 * 3_600_000_000
    assert apple._beat_time("7:00:01.5 AM", local_start) == local_start + 1_500_000
    assert apple._beat_time("19:00:01", local_start) is None
    assert apple._beat_time("7:31", local_start) is None


def test_correlation_children_are_not_double_counted(result):
    assert [r["value"] for r in rows(result, "sample", type="bp.systolic")] == [118.0]
    assert [r["value"] for r in rows(result, "sample", type="bp.diastolic")] == [76.0]


def test_daily_totals_use_local_days_and_stay_per_source(result):
    watch = daily(result, "apple.apple_watch")
    assert watch[("steps.total", "2026-01-05")] == 2100
    assert watch[("steps.total", "2026-01-06")] == 500
    assert daily(result, "apple.iphone")[("steps.total", "2026-01-05")] == 1150
    assert watch[("active_energy.total", "2026-01-05")] == pytest.approx(150.5)
    assert watch[("hr.resting", "2026-01-05")] == 52
    assert watch[("hr.resting", "2026-01-06")] == 54


def test_a_night_belongs_to_the_day_you_wake_up(result):
    watch = daily(result, "apple.apple_watch")
    assert watch[("sleep.duration", "2026-01-05")] == 460
    assert watch[("sleep.stage.deep.duration", "2026-01-05")] == 50
    assert watch[("sleep.stage.rem.duration", "2026-01-05")] == 55
    assert watch[("sleep.stage.light.duration", "2026-01-05")] == 355
    assert ("sleep.duration", "2026-01-04") not in watch
    oura = daily(result, "apple.oura")
    assert oura[("sleep.duration", "2026-01-05")] == 440
    assert ("sleep.stage.deep.duration", "2026-01-05") not in oura


def test_sleep_records_become_stage_and_session_intervals(result):
    stages = [r for r in result.tables["interval"].to_pylist() if r["type"].startswith("sleep.stage.")]
    assert len(stages) == 8
    assert {r["source"] for r in stages} == {"apple.apple_watch"}
    sessions = rows(result, "interval", type="sleep.session")
    spans = sorted((r["source"], r["start"], r["end"]) for r in sessions)
    assert spans == [
        ("apple.apple_watch", datetime(2026, 1, 5, 4, 0, tzinfo=UTC), datetime(2026, 1, 5, 11, 45, tzinfo=UTC)),
        ("apple.apple_watch", datetime(2026, 1, 5, 19, 0, tzinfo=UTC), datetime(2026, 1, 5, 19, 30, tzinfo=UTC)),
        ("apple.oura", datetime(2026, 1, 5, 3, 50, tzinfo=UTC), datetime(2026, 1, 5, 11, 50, tzinfo=UTC)),
    ]
    night = next(r for r in sessions if r["start"].hour == 4)
    assert json.loads(night["attrs"])["asleep_s"] == 460 * 60


def test_workouts_carry_sport_distance_and_energy(result):
    workouts = {json.loads(r["attrs"])["sport"]: r for r in rows(result, "interval", type="workout")}
    run, ride = workouts["running"], workouts["cycling"]
    assert run["value"] == pytest.approx(1830.0)
    assert json.loads(run["attrs"]) == {
        "sport": "running", "kcal": 320.5, "distance_m": pytest.approx(5010.0),
        "hr_avg": 152.0, "hr_max": 175.0, "indoor": False, "ascent_m": pytest.approx(41.2),
    }
    assert ride["value"] == pytest.approx(2700.0)
    ride_attrs = json.loads(ride["attrs"])
    assert ride_attrs["distance_m"] == pytest.approx(12.4 * 1609.344)
    assert ride_attrs["kcal"] == 410.0 and ride_attrs["indoor"] is True


def test_routes_and_unmapped_types_are_reported_not_imported(result):
    assert rows(result, "interval", type="route") == []
    assert result.stats["workout_routes_skipped"] == 1
    assert result.stats["skipped_types"]["HKQuantityTypeIdentifierBasalEnergyBurned"] == 2
    assert result.stats["skipped_types"]["HKQuantityTypeIdentifierDietaryVitaminC"] == 1
    assert any("route" in w for w in result.warnings)
    assert any("BasalEnergyBurned" in w for w in result.warnings)


def test_zip_export_imports_the_same_rows(tmp_path, result, with_labs):
    archive = zip_dir(FIXTURES / "apple", tmp_path / "export.zip", "apple_health_export/", {
        "apple_health_export/export_cda.xml": b"<ClinicalDocument/>",
        "apple_health_export/workout-routes/route_2026-01-05_6.32pm.gpx": b"<gpx/>",
    })
    for labs, expected in ((False, result), (True, with_labs)):
        from_zip = apple.import_apple(archive, labs=labs)
        for shape in schema.SHAPES:
            assert from_zip.tables[shape].equals(expected.tables[shape]), shape


def test_ios16_broken_dtd_and_duplicate_attributes_still_import(tmp_path, result):
    broken = XML.read_text().replace(
        "<!ELEMENT ActivitySummary EMPTY>", "  device           CDATA #IMPLIED\n<!ELEMENT MetadataEntry EMPTY>\n>\n>"
    ).replace('startDate="2026-01-05 07:35:00 -0500" endDate=', 'startDate="2026-01-05 07:35:00 -0500" startDate=')
    got = apple.import_apple(_beside(tmp_path, broken))
    for shape in schema.SHAPES:
        assert got.tables[shape].num_rows == result.tables[shape].num_rows, shape
    assert got.stats["parse_errors"] == 1
    assert any("malformed" in w for w in got.warnings)


def test_small_batches_stream_to_parquet(tmp_path, result):
    sink = ParquetSink(tmp_path)
    streamed = apple.import_apple(XML, sink=sink, batch_rows=2)
    sink.close()
    import pyarrow.parquet as pq

    for shape in schema.SHAPES:
        table = pq.read_table(tmp_path / f"{shape}.parquet")
        schema.validate(shape, table)
        assert table.num_rows == result.tables[shape].num_rows == streamed.stats["rows"][shape]


def test_progress_counts_xml_bytes_up_to_the_whole_file():
    seen = []
    apple.import_apple(XML, progress=lambda done, total: seen.append((done, total)))
    size = XML.stat().st_size
    assert seen and seen[-1] == (size, size)
    assert all(total == size for _, total in seen)
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)


def test_progress_inside_a_zip_counts_the_uncompressed_export(tmp_path):
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(XML, "apple_health_export/export.xml")
    seen = []
    apple.import_apple(archive, progress=lambda done, total: seen.append((done, total)))
    assert seen[-1] == (XML.stat().st_size, XML.stat().st_size)


def test_food_is_summed_per_local_day_and_source(result):
    food = daily(result, "apple.my_fitness_pal")
    assert food[("nutrition.energy", "2026-01-05")] == 1270  # the 23:30 snack, written in Cal, stays on its own day
    assert food[("nutrition.protein", "2026-01-05")] == 59
    assert food[("nutrition.carbs", "2026-01-05")] == 153
    assert food[("nutrition.fat", "2026-01-05")] == 43.5
    assert food[("nutrition.fiber", "2026-01-05")] == 17
    assert food[("nutrition.sugar", "2026-01-05")] == 31
    assert food[("nutrition.sodium", "2026-01-05")] == 1385
    assert food[("nutrition.caffeine", "2026-01-05")] == 95
    assert not [k for k in food if k[1] != "2026-01-05"]
    assert daily(result, "apple.health")[("nutrition.water", "2026-01-05")] == 750


def test_lean_mass_is_a_sample_in_kilograms(result):
    assert [r["value"] for r in rows(result, "sample", type="lean_mass")] == [pytest.approx(125 * 0.45359237)]


def test_an_ecg_is_one_interval_as_long_as_its_samples(result):
    [ecg] = rows(result, "interval", type="ecg.recording")
    assert ecg["start"] == datetime(2026, 1, 5, 14, 15, 42, tzinfo=UTC)
    assert (ecg["end"] - ecg["start"]).total_seconds() == ecg["value"] == 1536 / 512
    assert ecg["tz_offset_min"] == -300 and ecg["source"] == "apple.apple_watch"
    assert json.loads(ecg["attrs"]) == {"classification": "sinus_rhythm", "sample_rate": 512.0, "device": "Watch6,2",
                                        "symptoms": "Rapid, pounding, or fluttering heartbeat"}
    assert result.stats["ecg"] == {"read": 1}


def test_an_ecg_never_keeps_the_name_or_birth_date_its_file_carries(result, with_labs):
    for got in (result, with_labs):
        text = json.dumps([t.to_pylist() for t in got.tables.values()], default=str) + json.dumps(got.summary(), default=str)
        assert "Avery" not in text and "1991" not in text and "Apr 12" not in text


def test_an_ecg_without_its_date_or_rate_is_skipped_and_said(tmp_path):
    xml = _beside(tmp_path)
    (tmp_path / "electrocardiograms" / "ecg_2026-01-06.csv").write_text("Name,Someone\nClassification,Inconclusive\n\n1.0\n2.0\n")
    got = apple.import_apple(xml)
    assert len(rows(got, "interval", type="ecg.recording")) == 1
    assert got.stats["ecg"] == {"read": 1, "unreadable": 1}
    assert any("ECG" in w for w in got.warnings)


def test_lab_results_are_left_unread_unless_asked(result):
    assert result.tables["result"].num_rows == 0
    assert result.stats["clinical_records"] == {"condition": 1, "lab_result": 11, "medication": 1, "vital_sign": 1}
    assert result.stats["labs"] == {"collected": False}
    assert not any("lab" in w for w in result.warnings)


def _results(got) -> dict[str, dict]:
    return {r["type"]: r for r in rows(got, "result")}


def test_r4_lab_results_are_read_as_printed(with_labs):
    got = _results(with_labs)
    ldl = got["lab.ldl_c"]
    assert (ldl["value"], ldl["unit"], ldl["ref_low"], ldl["ref_high"]) == (112.0, "mg_dL", None, 99.0)
    assert ldl["date"] == date(2026, 1, 3) and ldl["t"] == datetime(2026, 1, 3, 13, 15, tzinfo=UTC) and ldl["tz_offset_min"] == -300
    assert ldl["source"] == "apple.example_diagnostics"
    assert json.loads(ldl["attrs"]) == {"code": "13457-7", "name": "LDL-Cholesterol (calc)", "unit": "mg/dL",
                                        "performer": "Example Diagnostics, Teterboro"}
    crp = got["lab.hs_crp"]
    assert (crp["comparator"], crp["value"], crp["ref_high"]) == ("<", 0.3, 1.0)
    assert crp["date"] == date(2026, 1, 3) and crp["tz_offset_min"] == -300, "a UTC time takes the phone's offset"
    hbsag = got["lab.hep_b_sag"]
    assert (hbsag["value"], hbsag["text"], hbsag["unit"]) == (None, "NON-REACTIVE", "text")
    assert json.loads(hbsag["attrs"])["range"] == "NON-REACTIVE"
    assert got["lab.urine_color"]["text"] == "YELLOW"


def test_dstu2_lab_results_convert_units_and_read_contained_observations(with_labs):
    got = _results(with_labs)
    glucose = got["lab.glucose"]
    assert glucose["value"] == pytest.approx(5.4 * 18.016) and glucose["unit"] == "mg_dL"
    assert (glucose["ref_low"], glucose["ref_high"]) == (pytest.approx(3.9 * 18.016), pytest.approx(5.5 * 18.016))
    assert glucose["source"] == "apple.lakeside_clinic"
    names = apple._AppleExport(Collector())
    assert names.source("St. Mary’s Hospital", institution=True) == "apple.st_mary_s_hospital"
    assert names.source("Avery’s Apple Watch") == "apple.apple_watch"
    a1c = got["lab.hba1c"]
    assert (a1c["date"], a1c["t"], a1c["tz_offset_min"], a1c["ref_low"], a1c["ref_high"]) == (date(2025, 11, 20), None, None, 4.8, 5.6)
    assert got["lab.ferritin"]["value"] == 48.0, "an observation contained in its report"


def test_reports_withdrawn_results_and_other_records_are_counted_never_read(with_labs):
    labs = with_labs.stats["labs"]
    assert labs == {"collected": True, "read": 8, "reports_skipped": 1, "withdrawn": 1, "missing_files": 1}
    assert len(rows(with_labs, "result", type="lab.glucose")) == 1, "the entered-in-error glucose is not kept"
    assert with_labs.tables["result"].num_rows == 7, "hCG is withheld with reproductive collection off"
    assert with_labs.stats["reproductive"]["skipped"] == 1
    assert any("lab results listed without their files" in w for w in with_labs.warnings)
    assert "Seasonal" not in json.dumps([t.to_pylist() for t in with_labs.tables.values()], default=str)


def test_a_reproductive_lab_result_comes_in_when_the_member_collects_it():
    got = apple.import_apple(XML, labs=True, reproductive=True)
    [hcg] = rows(got, "result", type="lab.hcg")
    assert (hcg["comparator"], hcg["value"], hcg["unit"]) == ("<", 2.0, "mIU_mL")


def test_a_lab_file_path_cannot_leave_the_export(tmp_path):
    outside = tmp_path / "secret.json"
    outside.write_text(json.dumps({"resourceType": "Observation", "status": "final", "valueString": "leak",
                                   "effectiveDateTime": "2026-01-01", "code": {"text": "Leak"}}))
    (tmp_path / "export").mkdir()
    xml = XML.read_text().replace("/clinical-records/Observation-r4-ldl.json", "/../secret.json")
    got = apple.import_apple(_beside(tmp_path / "export", xml), labs=True)
    assert "leak" not in json.dumps(rows(got, "result"), default=str)
    assert got.stats["labs"]["missing_files"] == 2


def test_a_lab_result_from_an_uploaded_export_xml_alone_says_to_send_the_zip(tmp_path):
    (tmp_path / "export.xml").write_text(XML.read_text())
    got = apple.import_apple(tmp_path / "export.xml", labs=True)
    assert got.tables["result"].num_rows == 0 and got.stats["labs"]["missing_files"] == 11
    assert any("export.zip" in w for w in got.warnings)


def test_importer_identifiers_agree_with_the_translation_table():
    from selftrials_core import spec

    table = spec.mappings()["types"]
    read = {**apple.QUANTITY, **{hk: t for hk, t in apple.REPRODUCTIVE.items() if t}, apple.MINDFUL: "mindful"}
    for hk, t in read.items():
        assert table[t]["healthkit"]["id"] == hk, t
    assert table["sleep.session"]["healthkit"]["id"] == apple.SLEEP
