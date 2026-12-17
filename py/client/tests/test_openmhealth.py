"""Open mHealth and IEEE 1752.1 data points, checked against the published JSON schemas at the commits the module
cites. The schemas are downloaded once into pytest's cache; without a network the check is skipped."""

from __future__ import annotations

import io
import json
import re
import tarfile
import urllib.request
from collections import Counter
from pathlib import Path

import pytest
from jsonschema import Draft7Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT4

import bodydata
from bodydata.to import openmhealth

IEEE_SHA = "b24bdef4fdc1ad89c36b3e6e7dec2e9744360c32"
OMH_SHA = "df386000a93a35c1d7f33a023f759e41202a7d3d"
ARCHIVES = {
    "ieee": (f"https://opensource.ieee.org/omh/1752/-/archive/{IEEE_SHA}/1752-{IEEE_SHA}.tar.gz", "/schemas/"),
    "omh": (f"https://github.com/openmhealth/schemas/archive/{OMH_SHA}.tar.gz", "/schema/omh/"),
}
OMH = "https://w3id.org/openmhealth/schemas/omh/"


def _download(cache: Path) -> dict[str, list[Path]]:
    found = {}
    for name, (url, inside) in ARCHIVES.items():
        folder = cache / name
        if not any(folder.glob("*.json")):
            folder.mkdir(parents=True, exist_ok=True)
            request = urllib.request.Request(url, headers={"User-Agent": "selftrials-tests"})
            with urllib.request.urlopen(request, timeout=60) as response:
                archive = tarfile.open(fileobj=io.BytesIO(response.read()))
            wanted = [m for m in archive.getmembers() if inside in m.name and m.name.endswith(".json")]
            for member in wanted:
                if member.isfile():
                    (folder / Path(member.name).name).write_bytes(archive.extractfile(member).read())
            for member in wanted:
                if member.issym():  # the "-1.x.json" names link to the newest 1.x file beside them
                    (folder / Path(member.name).name).write_bytes((folder / Path(member.linkname).name).read_bytes())
        found[name] = sorted(folder.glob("*.json"))
    return found


@pytest.fixture(scope="module")
def registry(request) -> Registry:
    cache = Path(request.config.cache.mkdir(f"omh-schemas-{IEEE_SHA[:7]}-{OMH_SHA[:7]}"))
    try:
        files = _download(cache)
    except OSError as e:
        pytest.skip(f"could not download the published schemas: {e}")
    pairs = []
    for path in files["ieee"]:
        resource = Resource.from_contents(json.loads(path.read_text()))
        unversioned = re.sub(r"-\d+\.\d+\.json$", ".json", path.name)
        pairs += [(openmhealth.IEEE + path.name, resource), (openmhealth.IEEE + unversioned, resource)]
    for path in files["omh"]:
        pairs.append((OMH + path.name, Resource.from_contents(json.loads(path.read_text()), default_specification=DRAFT4)))
    return Registry().with_resources(pairs)


@pytest.fixture(scope="module")
def exported(tmp_path_factory, adapter_record_tables):
    from conftest import write_record

    record = bodydata.open(write_record(tmp_path_factory.mktemp("omh") / "record.zip", adapter_record_tables))
    return record, openmhealth.points(record), openmhealth.skipped(record)


def _validator(registry: Registry, url: str) -> Draft7Validator:
    return Draft7Validator({"$ref": url}, registry=registry, format_checker=Draft7Validator.FORMAT_CHECKER)


def test_every_point_matches_its_published_schema(registry, exported):
    _, points, _ = exported
    data_point = _validator(registry, openmhealth.IEEE + "data-point-1.0.json")
    bodies: dict[str, Draft7Validator] = {}
    for point in points:
        sid = point["header"]["schema_id"]
        base = openmhealth.IEEE if sid["namespace"] == "ieee" else OMH
        url = f"{base}{sid['name']}-{sid['version']}.json"
        body = bodies.setdefault(url, _validator(registry, url))
        problems = [e.message for e in data_point.iter_errors(point)] + [e.message for e in body.iter_errors(point["body"])]
        assert not problems, (sid, point, problems)
    assert len(bodies) >= 12


def test_the_validator_does_reject(registry):
    body = _validator(registry, OMH + "heart-rate-3.0.json")
    assert list(body.iter_errors({"heart_rate": {"value": 60, "unit": "bpm"}, "effective_time_frame": {"date_time": "x"}}))


def test_points_per_schema(exported):
    record, points, _ = exported
    by_schema = Counter(p["header"]["schema_id"]["name"] for p in points)
    assert by_schema["heart-rate"] == len(record.samples("hr")) + len(record.daily("hr.resting"))
    assert by_schema["blood-glucose"] == len(record.samples("glucose"))
    assert by_schema["sleep-stage-summary"] == len(record.intervals("sleep.session"))
    assert by_schema["blood-pressure"] == 1 and by_schema["body-weight"] == 1
    assert by_schema["physical-activity"] == (len(record.intervals("steps")) + len(record.intervals("workout"))
                                              + len(record.daily("steps.total")))
    assert len({p["header"]["uuid"] for p in points}) == len(points)


def test_bodies_follow_the_mapping(exported):
    _, points, _ = exported
    first = {}
    for p in points:
        first.setdefault((p["header"]["schema_id"]["name"], tuple(sorted(p["body"]))), p)
    resting = next(p for (name, keys), p in first.items() if name == "heart-rate" and "temporal_relationship_to_physical_activity" in keys)
    assert resting["body"]["temporal_relationship_to_physical_activity"] == "at rest"
    assert resting["body"]["effective_time_frame"]["time_interval"]["start_date_time"].endswith("T00:00:00-05:00")
    steps = next(p for (name, keys), p in first.items() if name == "physical-activity" and "base_movement_quantity" in keys)
    assert steps["body"]["base_movement_quantity"]["unit"] == "steps" and steps["body"]["activity_name"] == "Steps"
    weight = next(p for (name, _), p in first.items() if name == "body-weight")
    assert weight["header"]["modality"] == "self-reported" and weight["body"]["body_weight"] == {"value": 71.2, "unit": "kg"}
    bp = next(p for (name, _), p in first.items() if name == "blood-pressure")
    assert bp["body"]["systolic_blood_pressure"]["value"] == 118 and bp["body"]["diastolic_blood_pressure"]["value"] == 76
    night = next(p for (name, _), p in first.items() if name == "sleep-stage-summary")
    summary, episodes = night["body"]["sleep_stage_summary"], night["body"]["sleep_stage_episodes"]
    asleep = sum(e for e in [summary.get(k, {}).get("value", 0) for k in ("rem_sleep_duration", "light_sleep_duration", "deep_sleep_duration")])
    assert summary["total_sleep_time"]["value"] == pytest.approx(asleep)
    assert {e["sleep_stage_state"] for e in episodes} == {"Awake", "Light_sleep", "Deep_sleep", "REM_sleep"}
    deep = next(p for (name, _), p in first.items() if name == "deep-sleep")
    assert deep["body"]["total_sleep_time"]["unit"] == "min"


def test_rows_no_schema_takes_are_counted(exported):
    record, _, skipped = exported
    assert skipped["hrv.sdnn"] == len(record.samples("hrv.sdnn"))
    assert skipped["sleep.midpoint"] == len(record.daily("sleep.midpoint"))
    assert skipped["bp.systolic"] == 1 and "bp.diastolic" not in skipped
    assert "hr" not in skipped and "sleep.stage.awake" not in skipped


def test_types_narrow_the_points(exported):
    record, _, _ = exported
    only = openmhealth.points(record, types=["weight", "sleep.stage.deep"])
    assert Counter(p["header"]["schema_id"]["name"] for p in only) == {"body-weight": 1, "sleep-stage-summary": 29}
    assert {e["sleep_stage_state"] for p in only for e in p["body"].get("sleep_stage_episodes", [])} == {"Deep_sleep"}
