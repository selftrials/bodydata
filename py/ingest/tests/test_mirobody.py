"""Mirobody's own exports: the Data page's CSV and the whole-record NDJSON in fixtures/mirobody/, written by Mirobody's
`collect.query._record_row` and `export_row` (thetahealth/mirobody 032c16d) from rows shaped as its records query returns
them. One mapping reads both; genetic data never comes in, only its count."""

import csv
import json
import zipfile
from datetime import date, datetime, timezone

import pytest

from conftest import FIXTURES
from selftrials_core import labs, schema
from selftrials_core.store import Store
from selftrials_ingest import mirobody

HERE = FIXTURES / "mirobody"
CSV = HERE / "mirobody-indicators.csv"
NDJSON = HERE / "mirobody-2026-12-11.ndjson"
TZ = "America/New_York"


def _rows(result, shape: str) -> list[dict]:
    return result.tables[shape].to_pylist()


def _daily(result) -> dict[tuple[str, str], float]:
    return {(r["type"], r["date"].isoformat()): r["value"] for r in _rows(result, "daily")}


def _csv(tmp_path, rows: list[dict], name="mirobody-indicators.csv"):
    path = tmp_path / name
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[*mirobody.COLUMNS, "provenance", "ref", "value_canonical", "unit_canonical"])
        writer.writeheader()
        for row in rows:
            writer.writerow({"row_id": 1, "kind": "measurement", "indicator": row.get("name", ""), "system": "", "code": "",
                             "date": row["time"][:10], "modality": "device-sensed", **row})
    return path


def every_type(tmp_path):
    """One row per type the mapping can write, and one lab-report row per marker, so `supplies` can be held to it."""
    reg = schema.registry()
    rows = []
    for table, time in ((mirobody.SAMPLES, "2026-01-01 08:00:00"), (mirobody.DAILY, "2026-01-01"), (mirobody.SUMMED, "2026-01-01 09:00:00")):
        for key, kind in table.items():
            value = "Heavy" if kind == "menstrual.flow" else "1"
            rows.append({"name": key, "code": key, "system": mirobody.DEVICE, "time": time, "value": value, "unit": reg.types[kind].unit})
    for marker, m in labs.markers().items():
        text = m["unit"] == "text"
        code = next(iter(m.get("loinc") or {}), "")
        rows.append({"name": m["label"], "code": code, "system": "http://loinc.org" if code else "", "time": "2026-01-02 09:00:00",
                     "value": "Negative" if text else "1", "unit": "" if text else reg.ucum.get(m["unit"]) or m["unit"],
                     "modality": "lab-report"})
    return mirobody.import_mirobody(_csv(tmp_path, rows), tz="UTC", reproductive=True)


def test_the_page_export_and_the_whole_record_download_read_the_same():
    page, stream = mirobody.import_mirobody(CSV, tz=TZ), mirobody.import_mirobody(NDJSON, tz=TZ)
    for shape in ("sample", "daily", "result"):
        assert sorted(map(str, _rows(page, shape))) == sorted(map(str, _rows(stream, shape)))
    assert page.summary() == stream.summary()


def test_device_measures_land_on_the_types_they_mean_in_their_units():
    result = mirobody.import_mirobody(CSV, tz=TZ)
    days = _daily(result)
    assert days[("steps.total", "2026-05-01")] == 8412 and days[("hr.resting", "2026-05-01")] == 58
    assert days[("sleep.duration", "2026-05-02")] == pytest.approx(444), "7.4 hours is 444 minutes"
    assert days[("sleep.stage.deep.duration", "2026-05-02")] == 90
    assert days[("nutrition.caffeine", "2026-05-01")] == 200 and days[("nutrition.water", "2026-05-01")] == 1500
    assert days[("steps.total", "2026-05-03")] == 5500.5, "a day with only windows is their sum"
    samples = {r["type"]: r for r in _rows(result, "sample")}
    assert samples["weight"]["value"] == 72.4 and samples["vo2max"]["value"] == 44.1 and samples["skin_temp"]["unit"] == "degC"
    assert samples["hr"]["t"] == datetime(2026, 5, 1, 12, 15, tzinfo=timezone.utc), "08:15 in New York"
    assert samples["hr"]["tz_offset_min"] == -240
    assert {r["source"] for shape in ("sample", "daily", "result") for r in _rows(result, shape)} == {"mirobody"}


def test_lab_report_rows_go_through_the_lab_table_by_code():
    results = {r["type"]: r for r in _rows(mirobody.import_mirobody(CSV, tz=TZ), "result")}
    assert set(results) == {"lab.ldl_c", "lab.hba1c", "lab.glucose", "lab.other"}
    assert results["lab.ldl_c"]["value"] == 96 and results["lab.ldl_c"]["ref_high"] == 100
    assert results["lab.ldl_c"]["date"] == date(2026, 5, 4)


def test_genetic_records_are_counted_and_never_kept():
    result = mirobody.import_mirobody(CSV, tz=TZ, reproductive=True)
    assert result.summary()["genetic"] == 3
    kept = json.dumps([_rows(result, s) for s in ("sample", "daily", "result")], default=str).lower()
    for word in ("apoe", "cyp2c19", "rs1801133", "e3/e4", "*1/*2"):
        assert word not in kept
    assert "lab.apoe_genotype" not in result.stats["types"]


def test_a_genetic_file_alone_adds_nothing_and_says_how_much_it_left_out(tmp_path):
    vcf = tmp_path / "mirobody-genome.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE\n"
                   "1\t11796321\trs1801133\tG\tA\t.\tPASS\t.\tGT\t0/1\n19\t44908684\trs429358\tT\tC\t.\tPASS\t.\tGT\t0/1\n")
    result = mirobody.import_mirobody(vcf)
    assert result.summary()["genetic"] == 2 and not any(result.summary()["rows"].values())
    variant = {"resourceType": "Observation", "code": {"coding": [{"system": "http://loinc.org", "code": "69548-6"}]}}
    fhir = tmp_path / "export.fhir.json"
    fhir.write_text(json.dumps({"code": 0, "msg": "ok", "data": {"bundle": {"resourceType": "Bundle", "entry": [{"resource": variant}] * 3}}}))
    assert mirobody.import_mirobody(fhir).summary()["genetic"] == 3


def test_a_zip_of_the_export_and_a_genome_reads_both(tmp_path):
    path = tmp_path / "mirobody.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.write(CSV, "mirobody-indicators.csv")
        z.writestr("genome.vcf", "##fileformat=VCFv4.2\n1\t1\trs1\tA\tG\t.\t.\t.\tGT\t0/1\n")
    result = mirobody.import_mirobody(path, tz=TZ)
    assert result.summary()["genetic"] == 4 and result.stats["types"]["steps.total"] == 3


def test_reproductive_data_comes_in_only_when_the_member_collects_it():
    off = mirobody.import_mirobody(CSV, tz=TZ)
    assert off.summary()["reproductive"] == {"collected": False, "skipped": 4, "files": 0}
    assert not {"menstrual.flow", "basal_body_temp", "lab.hcg"} & set(off.stats["types"])
    on = mirobody.import_mirobody(CSV, tz=TZ, reproductive=True)
    assert _daily(on)[("menstrual.flow", "2026-05-02")] == 2.0, "Medium flow is level 2, as Apple's is read"
    assert {"basal_body_temp", "lab.hcg"} <= set(on.stats["types"])
    assert on.stats["mirobody"]["unread"] == 2, "sexual activity has no type here: skipped and counted"


def test_what_has_no_home_is_skipped_and_counted():
    result = mirobody.import_mirobody(CSV, tz=TZ)
    assert result.warnings == [
        "1 reading we don’t read yet, like sleep apnea counts or stress levels",
        "2 journal entries, like symptoms and notes, that we don’t read yet",
    ]
    assert "since last night" not in json.dumps([_rows(result, s) for s in ("sample", "daily", "result")], default=str)


def test_importing_the_same_record_again_adds_nothing(tmp_path):
    store = Store(tmp_path / "store")
    at = datetime(2026, 12, 11, tzinfo=timezone.utc)
    first = store.commit("r", mirobody.import_mirobody(CSV, tz=TZ).tables, "first", at=at)
    again = store.commit("r", mirobody.import_mirobody(CSV, tz=TZ).tables, "again", at=at, allow_empty=False)
    assert again == first
    other = store.commit("r", mirobody.import_mirobody(NDJSON, tz=TZ).tables, "download", at=at, allow_empty=False)
    assert other == first, "the whole-record download of the same record is the same rows"
    assert store.read(first, "daily").num_rows == 10 and store.read(first, "result").num_rows == 4


def test_a_later_export_with_more_days_adds_only_those_days(tmp_path):
    store = Store(tmp_path / "store")
    at = datetime(2026, 12, 11, tzinfo=timezone.utc)
    first = store.commit("r", mirobody.import_mirobody(CSV, tz=TZ).tables, "first", at=at)
    rows = list(csv.DictReader(CSV.open()))
    rows.append({**rows[0], "row_id": "2001", "time": "2026-05-05", "date": "2026-05-05", "value": "7000"})
    later = tmp_path / "later.csv"
    with later.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    second = store.commit("r", mirobody.import_mirobody(later, tz=TZ).tables, "second", at=at, allow_empty=False)
    assert second != first
    assert store.read(second, "daily").num_rows == store.read(first, "daily").num_rows + 1


def test_the_day_mirobody_chose_wins_and_a_night_belongs_to_the_morning(tmp_path):
    rows = [
        {"name": "dailySteps", "code": "dailySteps", "system": mirobody.DEVICE, "time": "2026-05-01", "value": "900", "unit": "count"},
        {"name": "dailySteps", "code": "dailySteps", "system": mirobody.DEVICE, "time": "2026-05-01", "value": "8000", "unit": "count",
         "provenance": "elected:day_authority"},
        {"name": "sleepAnalysis_Asleep(Deep)", "code": "93831-6", "system": "http://loinc.org", "time": "2026-05-01 23:10:00",
         "value": "1800000", "unit": "ms"},
        {"name": "sleepAnalysis_Asleep(Deep)", "code": "93831-6", "system": "http://loinc.org", "time": "2026-05-02 02:00:00",
         "value": "1200000", "unit": "ms"},
    ]
    days = _daily(mirobody.import_mirobody(_csv(tmp_path, rows), tz="UTC"))
    assert days == {("steps.total", "2026-05-01"): 8000, ("sleep.stage.deep.duration", "2026-05-02"): 50}


def test_a_download_that_stopped_early_says_so(tmp_path):
    cut = tmp_path / "mirobody-cut.ndjson"
    cut.write_text("".join(NDJSON.read_text().splitlines(keepends=True)[:-1]))
    assert any("stopped before the end" in w for w in mirobody.import_mirobody(cut, tz=TZ).warnings)


def test_another_file_is_refused_in_plain_words(tmp_path):
    other = tmp_path / "weights.csv"
    other.write_text("date,weight\n2026-01-01,70\n")
    with pytest.raises(ValueError, match="In Mirobody, open Data and choose Export"):
        mirobody.import_mirobody(other)
    bundle = tmp_path / "record.json"
    bundle.write_text(json.dumps({"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Observation",
                                  "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]}}}]}))
    with pytest.raises(ValueError, match="Import it as Health records"):
        mirobody.import_mirobody(bundle)


def test_every_type_the_mapping_names_is_one_the_registry_has(tmp_path):
    types = schema.registry().types
    assert {*mirobody.SAMPLES.values(), *mirobody.DAILY.values(), *mirobody.SUMMED.values()} <= set(types)
    written = every_type(tmp_path).stats["types"]
    assert {*mirobody.SAMPLES.values(), *mirobody.DAILY.values(), *mirobody.SUMMED.values()} <= set(written)
