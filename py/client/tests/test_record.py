"""Reading a downloaded record zip: every shape, a missing one, lab results, and the spec version gate."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import SAMPLE, write_record, write_sample

import bodydata
from bodydata import SpecError


def test_glucose_in_three_lines(record_zip: Path, tables):
    record = bodydata.open(str(record_zip))
    glucose = record.samples("glucose")
    expected = tables["sample"].filter(pa.compute.equal(tables["sample"]["type"], "glucose"))
    assert len(glucose) == expected.num_rows > 100
    assert set(glucose["unit"]) == {"mg_dL"}
    assert str(glucose["t"].dtype) == "datetime64[us, UTC]"
    assert glucose["tz_offset_min"].dtype == pd.Int16Dtype()
    assert glucose["value"].tolist() == expected["value"].to_pylist()


def test_every_shape_reads(record_zip: Path, tables):
    with bodydata.open(record_zip) as record:
        record.validate()
        assert len(record.samples()) == tables["sample"].num_rows
        assert len(record.intervals()) == tables["interval"].num_rows
        assert len(record.daily()) == tables["daily"].num_rows
        assert len(record.annotations()) == tables["annotation"].num_rows
        deep = record.intervals("sleep.stage.deep")
        assert len(deep) and (deep["end"] > deep["start"]).all()
        assert str(deep["start"].dtype) == "datetime64[us, UTC]"
        steps = record.daily("steps.total")
        assert len(steps) and set(steps["type"]) == {"steps.total"}
        assert {"alcohol", "sick"} & set(record.annotations()["tag"])
        assert record.types("annotation") == sorted(set(tables["annotation"]["tag"].to_pylist()))
        assert not set(record.types("annotation")) & set(record.types())
        assert {"glucose", "hr", "steps.total", "sleep.stage.deep"} <= set(record.types())
        assert record.types("sample") == sorted(set(tables["sample"]["type"].to_pylist()))
        assert "maya" in repr(record)


def test_results_and_markers(record_zip: Path):
    record = bodydata.open(record_zip)
    results = record.results()
    assert list(results.columns)[:4] == ["date", "t", "tz_offset_min", "type"]
    assert len(results) == 3
    hba1c = record.results("lab.hba1c")
    assert hba1c["value"].tolist() == [5.4] and hba1c["unit"].tolist() == ["pct"]
    assert json.loads(hba1c["attrs"][0]) == {"name": "Hemoglobin A1c"}
    other = record.results("lab.other")
    assert other["text"].tolist() == ["Negative"] and pd.isna(other["tz_offset_min"][0])
    assert "lab.hba1c" in record.types("result")


def test_missing_shapes_give_empty_frames(tmp_path: Path, tables):
    path = write_record(tmp_path / "r.zip", {k: v for k, v in tables.items() if k not in ("interval", "result")})
    record = bodydata.open(path)
    record.validate()
    for frame, shape in ((record.intervals("sleep.session"), "interval"), (record.results(), "result")):
        assert frame.empty
        assert list(frame.columns) == [c for c, _, _ in bodydata.spec.SHAPES[shape]]
    assert str(record.intervals()["start"].dtype) == "datetime64[us, UTC]"
    assert record.types("interval") == []


@pytest.mark.parametrize(("version", "says"), [("2.0.0", "pip install -U bodydata"), ("0.9.0", "older")])
def test_wrong_major_version_is_refused(tmp_path: Path, tables, version: str, says: str):
    path = write_record(tmp_path / "r.zip", {"daily": tables["daily"]}, spec_version=version)
    with pytest.raises(SpecError, match=version) as e:
        bodydata.open(path)
    assert says in str(e.value)


def test_newer_minor_version_reads(tmp_path: Path, tables):
    path = write_record(tmp_path / "r.zip", {"daily": tables["daily"]}, spec_version="1.4.0")
    assert len(bodydata.open(path).daily()) == tables["daily"].num_rows


def test_not_a_record(tmp_path: Path):
    path = tmp_path / "other.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("hello.txt", "hi")
    with pytest.raises(SpecError, match="no manifest.json"):
        bodydata.open(path)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps({"files": {}}))
    with pytest.raises(SpecError, match="no readable spec_version"):
        bodydata.open(path)


def test_loose_types_read_but_fail_validation(tmp_path: Path, tables):
    sample = tables["sample"]
    loose = sample.set_column(0, "t", sample["t"].cast(pa.timestamp("ms"))).set_column(
        1, "tz_offset_min", sample["tz_offset_min"].cast(pa.int32()))
    record = bodydata.open(write_record(tmp_path / "r.zip", {"sample": loose}))
    frame = record.samples("glucose")
    assert str(frame["t"].dtype) == "datetime64[us, UTC]" and frame["tz_offset_min"].dtype == pd.Int16Dtype()
    assert frame["t"].iloc[0] == record_t0(tables)
    with pytest.raises(SpecError) as e:
        record.validate()
    assert "'t' must be timestamp[us, tz=UTC], got timestamp[ms]" in str(e.value)
    assert "'tz_offset_min' must be int16, got int32" in str(e.value)


def record_t0(tables) -> pd.Timestamp:
    sample = tables["sample"]
    return sample.filter(pa.compute.equal(sample["type"], "glucose"))["t"][0].as_py()


def test_validate_catches_manifest_drift(tmp_path: Path, tables):
    path = write_record(tmp_path / "r.zip", {"daily": tables["daily"], "interval": tables["interval"]})
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read("manifest.json"))
        daily = z.read("daily.parquet")
    manifest["files"]["daily"]["rows"] += 1
    manifest["files"]["sample"] = {"file": "sample.parquet", "rows": 1, "types": ["hr"]}
    rewritten = tmp_path / "drift.zip"
    with zipfile.ZipFile(rewritten, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("daily.parquet", daily)
        buf = io.BytesIO()
        pq.write_table(tables["interval"].drop_columns(["attrs"]), buf)
        z.writestr("interval.parquet", buf.getvalue())
    record = bodydata.open(rewritten)
    with pytest.raises(SpecError) as e:
        record.validate()
    message = str(e.value)
    assert "daily: manifest says" in message
    assert "sample: sample.parquet is missing" in message
    assert "interval: columns must be" in message
    with pytest.raises(SpecError, match="no 'attrs' column"):
        record.intervals()


def test_the_sample_record_is_the_made_up_month_the_tests_build(tmp_path: Path):
    """examples/sample-record.zip is written by write_sample; after the synthetic data changes, run tests/conftest.py."""
    fresh = write_sample(tmp_path / "sample.zip")
    with zipfile.ZipFile(SAMPLE) as shipped, zipfile.ZipFile(fresh) as made:
        assert sorted(shipped.namelist()) == sorted(made.namelist())
        assert json.loads(shipped.read("manifest.json")) == json.loads(made.read("manifest.json"))
        for name in made.namelist():
            if name.endswith(".parquet"):
                assert pq.read_table(io.BytesIO(shipped.read(name))).equals(pq.read_table(io.BytesIO(made.read(name)))), name
    bodydata.open(SAMPLE).validate()

