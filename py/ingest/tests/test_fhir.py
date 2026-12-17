"""FHIR health records: a Synthea patient bundle, the same resources as an NDJSON bulk export in a zip, Apple Health's
clinical-records/, and a FHIR server's resources as the live sync hands them over, all through one mapping."""

import json
import zipfile
from datetime import date, datetime, timezone

import pytest

from conftest import FIXTURES
from selftrials_core import labs, schema, spec
from selftrials_core.store import Store
from selftrials_ingest import apple, fhir, sync, synth_apple

SYNTHEA = FIXTURES / "fhir" / "synthea-patient.json"
APPLE = FIXTURES / "apple"
HALLMARK = "fhir.hallmark_health_system"


def _resources(path=SYNTHEA) -> list[dict]:
    return [e["resource"] for e in json.loads(path.read_text())["entry"]]


def _rows(result, shape: str) -> list[dict]:
    return result.tables[shape].to_pylist()


def _bundle(tmp_path, *resources, name="bundle.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in resources]}))
    return path


def _vital(code: str, value, unit: str | None, when="2025-06-02T08:30:00-04:00", **extra) -> dict:
    q = {"value": value, **({"unit": unit, "code": unit} if unit else {})}
    return {"resourceType": "Observation", "status": "final", "effectiveDateTime": when,
            "category": [{"coding": [{"code": "vital-signs"}]}], "code": {"coding": [{"system": "http://loinc.org", "code": code}]},
            "valueQuantity": q, **extra}


def every_resource() -> list[dict]:
    """One Observation per type the mapping can write: each vital sign by its code, each lab marker as its lab sends it."""
    ucum = schema.registry().ucum
    out, seen = [], set()
    for code, kind in fhir.vitals().items():
        if kind not in seen:
            seen.add(kind)
            out.append(_vital(code, 1, ucum[schema.registry().types[kind].unit]))
    for marker, m in labs.markers().items():
        code = next(iter(m.get("loinc") or {}), None)
        value = {"valueString": "Negative"} if m["unit"] == "text" else {
            "valueQuantity": {"value": 1, "unit": ucum.get(m["unit"]) or m["unit"]}}
        out.append({"resourceType": "Observation", "status": "final", "effectiveDateTime": "2026-01-01",
                    "category": [{"coding": [{"code": "laboratory"}]}], **value,
                    "code": {"coding": [{"system": "http://loinc.org", "code": code}] if code else [], "text": m["label"]}})
    return out


def every_type(tmp_path):
    return fhir.import_fhir(_bundle(tmp_path, *every_resource()), reproductive=True)


def test_a_synthea_patient_comes_in_as_vitals_and_labs_from_its_hospital():
    result = fhir.import_fhir(SYNTHEA, tz="America/New_York")
    samples = _rows(result, "sample")
    assert {r["source"] for r in samples} == {HALLMARK}
    by_type = {}
    for r in samples:
        by_type.setdefault(r["type"], []).append(r)
    assert sorted(by_type) == ["body_temp", "bp.diastolic", "bp.systolic", "hr", "resp_rate", "weight"]
    first = min(by_type["weight"], key=lambda r: r["t"])
    assert first["value"] == 82.3 and first["unit"] == "kg" and first["tz_offset_min"] == -240
    assert first["t"] == datetime(2023, 3, 14, 13, 12, 31, tzinfo=timezone.utc)
    assert sorted(r["value"] for r in by_type["bp.systolic"]) == [122, 127, 131]
    assert {r["unit"] for r in by_type["hr"]} == {"bpm"} and {r["unit"] for r in by_type["body_temp"]} == {"degC"}
    results = _rows(result, "result")
    assert {r["source"] for r in results} == {HALLMARK}
    marked = {r["type"] for r in results}
    assert {"lab.glucose", "lab.ldl_c", "lab.hdl_c", "lab.hba1c", "lab.sodium", "lab.creatinine"} <= marked
    assert "lab.calcium" in marked, "Synthea's whole-blood calcium code reads as calcium"
    [ldl] = [r for r in results if r["type"] == "lab.ldl_c" and r["date"] == date(2025, 3, 25)]
    assert ldl["value"] == 106 and ldl["unit"] == "mg_dL"
    assert json.loads(ldl["attrs"])["performer"] == "HALLMARK HEALTH SYSTEM"


def test_what_isnt_read_is_counted_in_plain_words_and_a_withdrawn_reading_stays_out():
    result = fhir.import_fhir(SYNTHEA)
    stats = result.stats["fhir"]
    assert stats["unread"] == 12, "height, BMI, pain score and smoking status at each of three visits"
    assert stats["other_entries"] == 8 and stats["withdrawn"] == 1
    assert result.warnings == [
        "12 results we don’t read yet, like height or a questionnaire’s answers",
        "8 other entries, like conditions, medicines and vaccines, that we don’t read yet",
    ]
    assert not [r for r in _rows(result, "sample") if r["type"] == "weight" and r["value"] < 20]


def test_a_bulk_export_in_a_zip_reads_the_same_as_the_bundle(tmp_path):
    by_kind: dict[str, list[str]] = {}
    for r in _resources():
        by_kind.setdefault(r["resourceType"], []).append(json.dumps(r))
    path = tmp_path / "bulk.zip"
    with zipfile.ZipFile(path, "w") as z:
        for kind, lines in by_kind.items():
            z.writestr(f"export/{kind}.ndjson", "\n".join(lines) + "\n")
        z.writestr("export/manifest.txt", "not a resource")
    zipped, bundled = fhir.import_fhir(path, tz="UTC"), fhir.import_fhir(SYNTHEA, tz="UTC")
    for shape in ("sample", "result"):
        assert sorted(map(str, _rows(zipped, shape))) == sorted(map(str, _rows(bundled, shape)))


def test_a_single_ndjson_file_reads_too(tmp_path):
    path = tmp_path / "Observation.ndjson"
    path.write_text("\n".join(json.dumps(r) for r in _resources() if r["resourceType"] == "Observation"))
    result = fhir.import_fhir(path)
    assert result.stats["rows"]["sample"] == 18 and result.stats["rows"]["result"] == 39
    assert {r["source"] for r in _rows(result, "sample")} == {"fhir"}, "no encounters, so no hospital to name"


def test_apple_healths_clinical_records_give_the_labs_apples_own_importer_reads():
    result = fhir.import_fhir(APPLE, reproductive=True)
    ours = sorted((r["type"], r["value"], r["text"], r["unit"]) for r in _rows(result, "result"))
    theirs = sorted((r["type"], r["value"], r["text"], r["unit"])
                    for r in _rows(apple.import_apple(APPLE / "export.xml", labs=True, reproductive=True), "result"))
    assert ours == theirs and ours
    assert result.stats["fhir"]["withdrawn"] == 1 and result.stats["fhir"]["other_entries"] == 1
    assert not _rows(result, "sample"), "export.xml's own records stay with the Apple Health import"


def test_an_apple_export_zip_is_read_from_its_clinical_records_folder_only(tmp_path):
    path = tmp_path / "export.zip"
    synth_apple.generate(path, days=40, end=date(2026, 11, 14))
    result = fhir.import_fhir(path)
    assert result.stats["rows"]["result"] > 0 and result.stats["rows"]["sample"] == 0
    assert {r["type"] for r in _rows(result, "result")} <= set(labs.markers()) | {"lab.other"}


def test_utc_times_land_on_the_members_own_day_and_a_dated_vital_sits_at_noon(tmp_path):
    late = _vital("29463-7", 70, "kg", when="2025-06-03T02:30:00Z")
    dated = _vital("8867-4", 61, "/min", when="2025-06-04")
    result = fhir.import_fhir(_bundle(tmp_path, late, dated), tz="America/Los_Angeles")
    weight, hr = sorted(_rows(result, "sample"), key=lambda r: r["type"], reverse=True)
    assert weight["tz_offset_min"] == -420 and weight["t"] == datetime(2025, 6, 3, 2, 30, tzinfo=timezone.utc)
    assert hr["t"] == datetime(2025, 6, 4, 19, 0, tzinfo=timezone.utc) and hr["tz_offset_min"] == -420


def test_portal_units_convert_and_one_that_cant_is_counted(tmp_path):
    result = fhir.import_fhir(_bundle(
        tmp_path, _vital("29463-7", 176.4, "[lb_av]"), _vital("8310-5", 98.6, "[degF]"), _vital("2339-0", 5.5, "mmol/L"),
        _vital("3141-9", 80, "lbs"), _vital("8867-4", 60, "furlongs/min"), _vital("59408-5", 97, None),
        {**_vital("8867-4", 62, None), "valueQuantity": {"value": 62, "unit": "beats/min"}},
    ))
    got = {(r["type"], round(r["value"], 2)) for r in _rows(result, "sample")}
    assert got == {("weight", 80.01), ("body_temp", 37.0), ("glucose", 99.09), ("weight", 36.29), ("hr", 62.0)}
    assert result.stats["fhir"]["unknown_units"] == 2


def test_a_lab_result_without_the_lab_category_is_still_a_lab_result_by_its_code(tmp_path):
    obs = {"resourceType": "Observation", "status": "final", "effectiveDateTime": "2025-02-01",
           "code": {"coding": [{"system": "http://loinc.org", "code": "2276-4"}], "text": "Ferritin"},
           "valueQuantity": {"value": 48, "unit": "ng/mL"}}
    [row] = _rows(fhir.import_fhir(_bundle(tmp_path, obs)), "result")
    assert row["type"] == "lab.ferritin" and row["value"] == 48


def test_a_lab_code_no_marker_lists_is_kept_under_its_own_code(tmp_path):
    obs = {"resourceType": "Observation", "status": "final", "effectiveDateTime": "2025-02-01",
           "category": [{"coding": [{"code": "laboratory"}]}],
           "code": {"coding": [{"system": "http://loinc.org", "code": "32167-9"}], "text": "Clarity of Urine"},
           "valueQuantity": {"value": 1, "unit": "{score}"}}
    [row] = _rows(fhir.import_fhir(_bundle(tmp_path, obs)), "result")
    assert row["type"] == "lab.loinc.32167-9" and row["value"] == 1


def test_the_issuer_is_an_organisation_never_a_clinicians_own_name(tmp_path):
    org = {"resourceType": "Organization", "id": "o1", "name": "Riverside Labs"}
    by_person = _vital("8867-4", 60, "/min", performer=[{"reference": "Practitioner/p1", "display": "Dr. Jane Smith"}])
    by_org = _vital("8867-4", 61, "/min", when="2025-06-03T08:30:00-04:00",
                    performer=[{"reference": "Practitioner/p1", "display": "Dr. Jane Smith"}, {"reference": "Organization/o1"}])
    rows = sorted(_rows(fhir.import_fhir(_bundle(tmp_path, by_org, org, by_person)), "sample"), key=lambda r: r["value"])
    assert [r["source"] for r in rows] == ["fhir", "fhir.riverside_labs"]


def test_a_file_with_more_than_one_person_is_refused(tmp_path):
    two = [{"resourceType": "Patient", "id": "a"}, {"resourceType": "Patient", "id": "b"}, _vital("8867-4", 60, "/min")]
    with pytest.raises(ValueError, match="more than one person"):
        fhir.import_fhir(_bundle(tmp_path, *two))


def test_a_file_that_isnt_fhir_says_so(tmp_path):
    for body in ('{"rows": []}', "not json at all"):
        (tmp_path / "x.json").write_text(body)
        with pytest.raises(ValueError, match="No FHIR health records"):
            fhir.import_fhir(tmp_path / "x.json")


def test_the_live_sync_reads_a_servers_resources_through_the_same_mapping():
    synced = sync.normalize("fhir", {"resources": _resources()})
    imported = fhir.import_fhir(SYNTHEA)
    for shape in ("sample", "result"):
        assert sorted(map(str, _rows(synced, shape))) == sorted(map(str, _rows(imported, shape)))
    assert synced.warnings == imported.warnings


def test_importing_the_same_record_twice_adds_nothing_the_second_time(tmp_path):
    store = Store(tmp_path)
    at = datetime(2026, 12, 11, tzinfo=timezone.utc)
    first = store.commit("r", fhir.import_fhir(SYNTHEA).tables, "first", at=at)
    second = store.commit("r", fhir.import_fhir(SYNTHEA).tables, "second", at=at, allow_empty=False)
    assert second == first
    again = store.commit("r", sync.normalize("fhir", {"resources": _resources()}).tables, "synced", at=at, allow_empty=False)
    assert again == first, "a server sync of the same record is the same rows"
    assert store.read(first, "sample").num_rows == 18 and store.read(first, "result").num_rows == 39


def test_every_vital_reads_back_the_type_whose_code_the_export_writes():
    mapped = {t: (e.get("loinc") or {}).get("code") for t, e in spec.mappings()["types"].items()}
    for code, kind in fhir.vitals().items():
        if mapped.get(kind) == code:
            continue
        assert code in fhir.MORE_VITALS, (code, kind)
    assert {"weight", "hr", "bp.systolic", "bp.diastolic", "spo2", "glucose", "body_temp", "resp_rate"} <= set(fhir.vitals().values())
