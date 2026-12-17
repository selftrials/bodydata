"""The FHIR R4 Bundle, checked by fhir.resources' R4 (4.0.1) models."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from fhir.resources import __fhir_version__
from fhir.resources.bundle import Bundle

import bodydata
from bodydata.to import fhir


@pytest.fixture(scope="module")
def exported(tmp_path_factory, adapter_record_tables):
    from conftest import write_record

    record = bodydata.open(write_record(tmp_path_factory.mktemp("fhir") / "record.zip", adapter_record_tables))
    return record, fhir.bundle(record), fhir.skipped(record)


def _observations(bundle: dict, code: str) -> list[dict]:
    return [e["resource"] for e in bundle["entry"] if e["resource"]["code"]["coding"][0]["code"] == code]


def test_fhir_resources_reads_the_bundle_as_r4(exported):
    _, bundle, _ = exported
    assert __fhir_version__ == "4.0.1"
    parsed = Bundle.parse_obj(json.loads(json.dumps(bundle)))
    assert parsed.type == "collection"
    assert len(parsed.entry) == len(bundle["entry"]) > 10_000
    assert len({e.fullUrl for e in parsed.entry}) == len(parsed.entry)
    assert {e.resource.resource_type for e in parsed.entry} == {"Observation"}


def test_readings_carry_loinc_and_ucum(exported):
    record, bundle, _ = exported
    hr = _observations(bundle, "8867-4")
    assert len(hr) == len(record.samples("hr"))
    first = hr[0]
    assert first["code"]["coding"][0] == {"system": "http://loinc.org", "code": "8867-4", "display": "Heart rate"}
    assert first["valueQuantity"]["system"] == "http://unitsofmeasure.org" and first["valueQuantity"]["code"] == "/min"
    assert first["effectiveDateTime"].endswith("-05:00")
    assert first["category"][0]["coding"][0]["code"] == "vital-signs"
    assert first["device"] == {"display": "Apple Watch Series 9"}
    glucose = _observations(bundle, "99504-3")
    assert glucose and glucose[0]["valueQuantity"]["unit"] == "mg/dL"


def test_spans_and_days(exported):
    _, bundle, _ = exported
    deep = _observations(bundle, "93831-6")
    spans = [o for o in deep if "effectivePeriod" in o]
    days = [o for o in deep if "effectiveDateTime" in o]
    assert spans and days and spans[0]["valueQuantity"]["code"] == "s" and days[0]["valueQuantity"]["code"] == "min"
    assert len(days[0]["effectiveDateTime"]) == 10
    steps = _observations(bundle, "55423-8")
    assert steps[0]["valueQuantity"]["code"] == "{count}" and steps[0]["category"][0]["coding"][0]["code"] == "activity"


def test_lab_results(exported):
    _, bundle, skipped = exported
    hba1c = _observations(bundle, "4548-4")
    assert len(hba1c) == 1
    lab = hba1c[0]
    assert lab["category"][0]["coding"][0]["code"] == "laboratory"
    assert lab["valueQuantity"] == {"value": 5.4, "unit": "%", "system": "http://unitsofmeasure.org", "code": "%"}
    assert lab["referenceRange"][0]["low"]["value"] == 4.0 and lab["referenceRange"][0]["high"]["value"] == 5.6
    assert lab["effectiveDateTime"] == "2026-11-02T10:30:00-05:00"
    crp = _observations(bundle, "30522-7")[0]
    assert crp["valueQuantity"]["comparator"] == "<" and crp["valueQuantity"]["code"] == "mg/L"
    assert crp["effectiveDateTime"] == "2026-11-02"
    assert len(_observations(bundle, "1751-7")) == 2
    assert skipped["lab.other"] == 1


def test_types_without_loinc_are_skipped_and_counted(exported):
    record, bundle, skipped = exported
    assert skipped["sleep.stage.awake"] == len(record.intervals("sleep.stage.awake"))
    assert skipped["sleep.midpoint"] == len(record.daily("sleep.midpoint"))
    assert "hr" not in skipped
    codes = Counter(e["resource"]["code"]["coding"][0]["code"] for e in bundle["entry"])
    assert sum(codes.values()) + sum(skipped.values()) == (
        len(record.samples()) + len(record.intervals()) + len(record.daily()) + len(record.results()))


def test_types_narrow_the_bundle(exported):
    record, _, _ = exported
    only = fhir.bundle(record, types=["weight", "lab.hba1c"])
    assert Counter(e["resource"]["code"]["coding"][0]["code"] for e in only["entry"]) == {"29463-7": 1, "4548-4": 1}
    assert fhir.bundle(record, types=["weight"]) == fhir.bundle(record, types=["weight"])


def test_one_type_from_the_plain_record(record_zip: Path):
    bundle = fhir.bundle(bodydata.open(record_zip), types=["hr.resting"])
    Bundle.parse_obj(bundle)
    assert len(bundle["entry"]) == 29
