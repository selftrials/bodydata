import copy

import pytest

from selftrials_core import recording_format, schema, spec


def test_every_type_has_a_well_formed_mapping():
    assert spec.problems() == []


def test_spec_version_is_semver():
    assert spec.SEMVER.match(spec.spec_version())


def test_every_type_maps_something_or_says_why():
    for name, entry in spec.mappings()["types"].items():
        assert any(s in entry for s in spec.STANDARDS) or entry.get("none"), name


def test_labs_are_referenced_not_duplicated():
    assert not any(name.startswith("lab.") for name in spec.mappings()["types"])


@pytest.mark.parametrize("code, ok", [("8867-4", True), ("8867-5", False), ("112429-6", True), ("2339-0", True), ("2339", False)])
def test_loinc_check_digit(code, ok):
    assert (bool(spec.LOINC.match(code)) and spec._loinc_check_digit_ok(code)) == ok


def test_problems_catch_a_missing_entry_and_a_bad_code(monkeypatch):
    broken = {**spec.mappings(), "types": {**spec.mappings()["types"]}}
    del broken["types"]["hr"]
    broken["types"]["weight"] = {"loinc": {"code": "29463-8", "name": "Body weight"}, "healthkit": {"id": "BodyMass"}}
    broken["types"]["sleep.midpoint"] = {}
    monkeypatch.setattr(spec, "mappings", lambda: broken)
    found = spec.problems()
    assert "hr: no entry in mappings.yaml" in found
    assert "weight.loinc: '29463-8' is not a LOINC code" in found
    assert "weight.healthkit: 'BodyMass' is not a healthkit id" in found
    assert "sleep.midpoint: maps nothing and gives no reason under none" in found


def test_format_md_matches_the_yaml():
    path = schema.types_path().with_name(spec.FILE)
    assert path.read_text() == spec.render(), "schema/FORMAT.md is stale: run `uv run python -m selftrials_core.spec --write`"


def test_recording_yaml_is_sound():
    assert recording_format.problems() == []


def test_files_written_from_recording_yaml_match_it():
    for path, text in recording_format.rendered().items():
        assert path.read_text() == text, f"{path.name} is stale: run `uv run python -m selftrials_core.spec --write`"


def test_recording_problems_catch_a_bad_kind_and_a_missing_site(monkeypatch):
    broken = copy.deepcopy(recording_format.raw())
    broken["kinds"]["heart-rate"]["record"] = "no.such.type"
    broken["kinds"]["condition"]["columns"] = {"stage": "string"}
    broken["kinds"]["steps"]["timing"] = "sometimes"
    broken["sites"].append("elbow")
    monkeypatch.setattr(recording_format, "raw", lambda: broken)
    found = recording_format.problems()
    assert "kinds.heart-rate: record 'no.such.type' is not a type in types.yaml" in found
    assert "kinds.condition: a span kind's first column must be end" in found
    assert any(p.startswith("kinds.steps: timing 'sometimes'") for p in found)
    assert "mappings.yaml placement: no entry for site elbow" in found


def test_every_window_names_a_type_and_a_source():
    windows = schema._raw()["windows"]
    assert {"hrv.rmssd.nightly", "hr.resting", "hr.lowest.nightly"} <= set(windows)
    assert spec.problems() == []
