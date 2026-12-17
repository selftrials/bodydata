"""The paired-recording format: the writer, the reader, and a checker that refuses every malformed folder."""

from __future__ import annotations

import copy
import json
import os
import re
from datetime import date
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from jsonschema import Draft202012Validator

from bodydata import recording

T0 = 1_765_752_000_000  # 2025-12-14T22:40:00Z in unix milliseconds


def description() -> dict:
    return {
        "format_version": "0.2.0",
        "id": "test-night",
        "person": {"pseudonym": "N01", "sex": None, "age_band": "30-34"},
        "session": {"kind": "night", "start": "2025-12-14T22:40:00Z", "end": "2025-12-14T22:50:00Z", "tz_offset_min": -300},
        "devices": [
            {"id": "polar-h10", "model": "Polar H10", "firmware": "3.1.1", "worn": "chest", "role": "reference",
             "route": {"name": "Bluetooth to a phone", "tool": "PolarRecorder", "tool_version": "1.0"}},
            {"id": "ring", "model": "A ring", "firmware": None, "worn": "left index finger", "role": "device",
             "route": {"name": "the maker's app export", "tool": "the maker's app", "tool_version": None}},
        ],
        "reference": "polar-h10",
        "clocks": [{"id": "phone", "kind": "phone", "to_utc_ms": 0}, {"id": "ring", "kind": "device", "to_utc_ms": 0}],
        "consent": {"public": False, "basis": "own"},
        "streams": [
            {"id": "polar-h10.rr", "device": "polar-h10", "kind": "beat-intervals", "made_by": {"kind": "reference"},
             "unit": "ms", "clock": "phone"},
            {"id": "ring.hr", "device": "ring", "kind": "heart-rate", "made_by": {"kind": "as-sold"}, "unit": "bpm",
             "clock": "ring", "grain_s": 60, "stamp": "end", "status_ok": [1]},
            {"id": "ring.ppg", "device": "ring", "kind": "ppg", "made_by": {"kind": "as-sold"}, "unit": "channels",
             "clock": "ring", "rate_hz": 25, "channels": [{"name": "green", "unit": "adc", "light": "green"}, {"name": "ir", "unit": "adc", "light": "infrared"}]},
            {"id": "ring.hr-open", "device": "ring", "kind": "heart-rate", "unit": "bpm", "clock": "ring", "grain_s": 8,
             "stamp": "start", "made_by": {"kind": "algorithm", "name": "neurokit2", "version": "0.3.0", "from": ["ring.ppg"]}},
            {"id": "ring.stages", "device": "ring", "kind": "sleep-stage", "made_by": {"kind": "as-sold"}, "unit": "stage", "clock": "ring"},
        ],
    }


def tables() -> dict[str, pa.Table]:
    rr = np.full(600, 1000.0)
    ppg_t = T0 + np.arange(25 * 60) * 40
    return {
        "polar-h10.rr": pa.table({"t": recording.stamps(T0 + np.cumsum(rr).astype(np.int64)), "ms": rr}),
        "ring.hr": pa.table({"t": recording.stamps(T0 + 60_000 * np.arange(1, 11)), "value": [60.0] * 9 + [None],
                             "status": pa.array([1] * 9 + [0], pa.int32())}),
        "ring.ppg": pa.table({"t": recording.stamps(ppg_t), "green": np.sin(ppg_t / 1000.0), "ir": np.cos(ppg_t / 1000.0)}),
        "ring.hr-open": pa.table({"t": recording.stamps(T0 + 8000 * np.arange(10)), "value": np.full(10, 61.0)}),
        "ring.stages": pa.table({"t": recording.stamps([T0, T0 + 300_000]), "end": recording.stamps([T0 + 300_000, T0 + 600_000]),
                                 "stage": ["light", "deep"]}),
    }


@pytest.fixture
def written(tmp_path: Path) -> Path:
    return recording.write(tmp_path / "night", description(), tables())


def _rewrite(folder: Path, change) -> None:
    path = folder / recording.DESCRIPTION
    path.chmod(0o644)
    d = json.loads(path.read_text())
    change(d)
    path.write_text(json.dumps(d))


def _replace_table(folder: Path, stream: str, table: pa.Table) -> None:
    """Swap a stream's file and update its hash and rows, so only the table itself is wrong."""
    path = folder / "streams" / f"{stream}.parquet"
    path.chmod(0o644)
    pq.write_table(table, path)

    def change(d):
        for s in d["streams"]:
            if s["id"] == stream:
                s["sha256"], s["rows"] = recording.sha256(path), table.num_rows
        d["digest"] = recording.digest(d["streams"])
    _rewrite(folder, change)


def test_round_trip(written: Path):
    rec = recording.open(written)
    assert rec.id == "test-night" and rec.reference["model"] == "Polar H10"
    assert [s["id"] for s in rec.streams(device="ring", kind="heart-rate")] == ["ring.hr", "ring.hr-open"]
    hr = rec.stream("ring.hr")
    assert list(hr.columns) == ["t", "value", "status"] and str(hr["t"].dt.tz) == "UTC"
    assert hr["value"].isna().sum() == 1
    assert list(rec.stream("ring.ppg").columns) == ["t", "green", "ir"]
    entry = rec.entry("polar-h10.rr")
    assert entry["rows"] == 600 and entry["first"] == "2025-12-14T22:40:01.000000Z"
    assert rec.description["licence"]["id"] == "CC-BY-4.0" and rec.description["digest"].startswith("sha256:")
    assert not os.access(written / "streams" / "ring.hr.parquet", os.W_OK)
    assert recording.main(["check", str(written)]) == 0


def test_writer_never_touches_an_existing_folder(written: Path):
    with pytest.raises(recording.RecordingError, match="already exists"):
        recording.write(written, description(), tables())
    assert recording.check(written) == []


def test_writer_refuses_tables_that_do_not_match_the_streams(tmp_path: Path):
    t = tables()
    del t["ring.stages"]
    with pytest.raises(recording.RecordingError, match="exactly the streams"):
        recording.write(tmp_path / "a", description(), t)
    bad = tables()
    bad["ring.ppg"] = bad["ring.ppg"].drop(["ir"])
    with pytest.raises(recording.RecordingError, match="no 'ir' column"):
        recording.write(tmp_path / "b", description(), bad)
    assert not any(tmp_path.iterdir())


def test_writer_refuses_a_description_its_checker_would_refuse(tmp_path: Path):
    d = description()
    d["person"]["pseudonym"] = "Jane Doe"
    with pytest.raises(recording.RecordingError, match="pseudonym"):
        recording.write(tmp_path / "x", d, tables())
    assert not any(tmp_path.iterdir())


def test_description_matches_the_published_schema(written: Path):
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "recording.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    errors = list(Draft202012Validator(schema).iter_errors(json.loads((written / recording.DESCRIPTION).read_text())))
    assert errors == []
    kinds = schema["properties"]["streams"]["items"]["properties"]["kind"]["enum"]
    assert kinds == list(recording.KINDS)
    assert schema["properties"]["format"]["const"] == recording.FORMAT


BAD_DESCRIPTIONS = [
    ("pseudonym", lambda d: d["person"].update(pseudonym="Jane Doe")),
    ("format must be", lambda d: d.update(format="something-else")),
    ("format_version", lambda d: d.update(format_version="1.0.0")),
    ("session.start and session.end", lambda d: d["session"].update(end="2025-12-14T22:00:00Z")),
    ("exactly one device must have role reference", lambda d: d["devices"][1].update(role="reference")),
    ("at least one device beside it", lambda d: d.update(devices=d["devices"][:1])),
    ("firmware must be given", lambda d: d["devices"][1].pop("firmware")),
    ("route must name", lambda d: d["devices"][1].update(route={"name": "app"})),
    ("is not among the devices", lambda d: d["streams"][1].update(device="watch", id="watch.hr")),
    ("is not among the clocks", lambda d: d["streams"][1].update(clock="nowhere")),
    ("name the algorithm and its version", lambda d: d["streams"][3]["made_by"].pop("version")),
    ("list the streams it was worked out from", lambda d: d["streams"][3]["made_by"].update({"from": ["ring.nothing"]})),
    ("does not fit a device whose role is device", lambda d: d["streams"][1].update(made_by={"kind": "reference"})),
    ("does not fit a device whose role is reference", lambda d: d["streams"][0].update(made_by={"kind": "as-sold"})),
    ("grain_s must be", lambda d: d["streams"][1].pop("grain_s")),
    ("stamp must say", lambda d: d["streams"][1].update(stamp="middle")),
    ("rate_hz must be", lambda d: d["streams"][2].update(rate_hz=0)),
    ("channels must list", lambda d: d["streams"][2].update(channels=[])),
    ("unit must be one of", lambda d: d["streams"][1].update(unit="Hz")),
    ("kind must be one of", lambda d: d["streams"][1].update(kind="mood")),
    ("consent.public", lambda d: d["consent"].pop("public")),
    ("consent.basis", lambda d: d["consent"].update(basis="assumed")),
    ("licence.id", lambda d: d.update(licence={"id": ""})),
    ("digest does not match", lambda d: d.update(digest="sha256:" + "0" * 64)),
    ("first and last do not match", lambda d: d["streams"][0].update(first="2025-12-14T22:40:00.000000Z")),
    ("says 9 rows", lambda d: d["streams"][1].update(rows=9)),
]


@pytest.mark.parametrize("reason,change", BAD_DESCRIPTIONS, ids=[r for r, _ in BAD_DESCRIPTIONS])
def test_checker_refuses_a_malformed_description(written: Path, reason: str, change):
    _rewrite(written, change)
    found = recording.check(written)
    assert any(reason in p for p in found), found
    with pytest.raises(recording.RecordingError):
        recording.open(written)


def test_checker_refuses_a_changed_stream_file(written: Path):
    path = written / "streams" / "ring.hr.parquet"
    path.chmod(0o644)
    with path.open("ab") as f:
        f.write(b"\0")
    found = recording.check(written)
    assert any("has changed since it was written" in p for p in found)
    assert recording.main(["check", str(written)]) == 1


def test_checker_refuses_missing_and_stray_files(written: Path):
    (written / "streams" / "ring.stages.parquet").unlink()
    (written / "streams" / "extra.parquet").write_bytes(b"")
    (written / "notes.txt").write_text("hi")
    found = recording.check(written)
    assert any("ring.stages.parquet is missing" in p for p in found)
    assert any("extra.parquet is not listed" in p for p in found)
    assert any("notes.txt does not belong" in p for p in found)


def test_checker_refuses_a_folder_with_no_description(tmp_path: Path):
    assert recording.check(tmp_path) == ["no recording.json"]
    (tmp_path / "recording.json").write_text("{not json")
    assert "is not JSON" in recording.check(tmp_path)[0]
    with pytest.raises(recording.RecordingError, match="not JSON"):
        recording.Recording(tmp_path)


BAD_TABLES = [
    ("columns must be", "ring.ppg", lambda t: t.drop(["ir"])),
    ("must be timestamp", "polar-h10.rr", lambda t: t.set_column(0, "t", pa.array(np.arange(t.num_rows), pa.int64()))),
    ("not in order", "polar-h10.rr", lambda t: t.take(np.arange(t.num_rows)[::-1])),
    ("empty values", "polar-h10.rr", lambda t: t.set_column(1, "ms", pa.array([None] * t.num_rows, pa.float64()))),
    ("infinite value", "ring.hr-open", lambda t: t.set_column(1, "value", pa.array([np.inf] * t.num_rows))),
    ("is not one of wake", "ring.stages", lambda t: t.set_column(2, "stage", pa.array(["light", "nap"]))),
    ("ends at or before it starts", "ring.stages", lambda t: t.set_column(1, "end", t["t"])),
]


@pytest.mark.parametrize("reason,stream,change", BAD_TABLES, ids=[r for r, _, _ in BAD_TABLES])
def test_checker_refuses_a_malformed_table(written: Path, reason: str, stream: str, change):
    rec = recording.Recording(written)
    _replace_table(written, stream, change(rec.table(stream)))
    found = recording.check(written)
    assert any(reason in p for p in found), found


@pytest.mark.parametrize("reason,stream,change", BAD_TABLES, ids=[r for r, _, _ in BAD_TABLES])
def test_checker_reading_a_few_rows_at_a_time_refuses_the_same(written: Path, reason: str, stream: str, change, monkeypatch):
    monkeypatch.setattr(recording, "BATCH_ROWS", 1)
    test_checker_refuses_a_malformed_table(written, reason, stream, change)


def test_checker_reading_a_few_rows_at_a_time_sees_across_its_batches(written: Path, monkeypatch):
    monkeypatch.setattr(recording, "BATCH_ROWS", 3)
    assert recording.check(written) == []
    rr = recording.Recording(written).table("polar-h10.rr")
    halves = np.r_[np.arange(3, rr.num_rows), np.arange(3)]  # each batch of three in order, the file not
    _replace_table(written, "polar-h10.rr", rr.take(halves))
    assert recording.check(written) == ["stream polar-h10.rr: the times are not in order"]
    _replace_table(written, "polar-h10.rr", rr.slice(1))
    assert recording.check(written) == ["stream polar-h10.rr: first and last do not match the file's times"]
    _rewrite(written, lambda d: next(s for s in d["streams"] if s["id"] == "polar-h10.rr").update(rows=1))
    assert recording.check(written)[0] == f"stream polar-h10.rr: the description says 1 rows, the file has {rr.num_rows - 1}"


def test_a_table_given_as_a_parquet_file_is_moved_in_as_it_is(tmp_path: Path):
    d, t = description(), tables()
    ppg = next(s for s in d["streams"] if s["id"] == "ring.ppg")
    spilled = tmp_path / "ppg.parquet"
    pq.write_table(recording.conform(ppg, t["ring.ppg"]), spilled, compression="zstd")
    folder = recording.write(tmp_path / "night", d, {**t, "ring.ppg": spilled})
    assert not spilled.exists() and recording.check(folder) == []
    whole = recording.Recording(recording.write(tmp_path / "plain", description(), tables()))
    rec = recording.Recording(folder)
    assert rec.table("ring.ppg").equals(whole.table("ring.ppg"))
    assert {k: rec.entry("ring.ppg")[k] for k in ("rows", "first", "last")} == {k: whole.entry("ring.ppg")[k] for k in ("rows", "first", "last")}
    pq.write_table(t["ring.ppg"].drop(["ir"]), spilled)
    with pytest.raises(recording.RecordingError, match="not in the stream's shape"):
        recording.write(tmp_path / "wrong", description(), {**tables(), "ring.ppg": spilled})


def test_checker_holds_kept_originals_to_their_hash(tmp_path: Path):
    d = description()
    d["source"] = {"originals": [{"path": "strap.csv", "sha256": "0" * 64}]}
    folder = recording.write(tmp_path / "night", d, tables())
    (folder / "originals").mkdir()
    (folder / "originals" / "strap.csv").write_text("t,ms\n")
    assert any("originals/strap.csv differs" in p for p in recording.check(folder))


# --- format 0.2: every new kind and field ---

def full_description() -> dict:
    """A lab night that uses every kind and field format 0.2 adds."""
    dev = lambda i, model, role, ff, worn, **more: {  # noqa: E731
        "id": i, "model": model, "firmware": None, "role": role, "form_factor": ff, "worn": worn,
        "route": {"name": "the maker's export", "tool": "a reader", "tool_version": "1.0"}, **more}
    s = lambda i, kind, unit, made="as-sold", **more: {  # noqa: E731
        "id": i, "device": i.split(".")[0], "kind": kind, "unit": unit, "made_by": {"kind": made}, "clock": "lab", **more}
    return {
        "format_version": "0.2.0", "id": "full-night",
        "person": {"pseudonym": "L07", "sex": "female", "age_band": "40-44", "dominant_hand": "right"},
        "session": {"kind": "night", "start": "2025-12-14T22:40:00Z", "end": "2025-12-14T22:50:00Z", "tz_offset_min": 60,
                    "setting": "lab", "protocol": "https://example.org/protocols/lab-night-v2"},
        "devices": [
            dev("polar-h10", "Polar H10", "reference", "chest-strap", "chest", placement={"site": "chest", "side": None, "dominant": None}),
            dev("psg", "A lab's polysomnograph", "reference", "research-logger", "scalp electrodes, nasal cannula, chest belt",
                placement={"site": "head", "detail": "C3-M2 and C4-M1, cannula and belt"},
                sensors=[{"id": "eeg", "kind": "eeg"}, {"id": "cannula", "kind": "respiration", "model": "nasal pressure"}]),
            {"id": "video", "model": "Two observers counting video", "firmware": None, "role": "reference",
             "form_factor": "annotation", "route": {"name": "annotated", "tool": "a counting sheet", "tool_version": None}},
            dev("cart", "A metabolic cart", "reference", "research-logger", "face mask", placement={"site": "head", "detail": "mask"},
                sensors=[{"id": "gas", "kind": "gas-analyser", "maker": "a maker"}]),
            dev("ring", "A ring", "device", "ring", "left index finger",
                placement={"site": "finger", "side": "left", "dominant": False, "detail": "index finger"},
                sensors=[{"id": "ppg-inner", "kind": "ppg", "model": "an optical front end"}, {"id": "imu", "kind": "imu"}]),
            dev("watch", "A watch", "device", "watch", "right wrist", placement={"site": "wrist", "side": "right", "dominant": True},
                sensors=[{"id": "eda", "kind": "eda"}]),
            dev("phone", "The person's phone", "device", "clip", "not worn: a rating app"),
        ],
        "reference": "polar-h10",
        "references": {"heart-rate": "polar-h10", "sleep-stages": "psg", "steps": "video", "energy": "cart"},
        "clocks": [{"id": "lab", "kind": "logger", "to_utc_ms": 0}],
        "consent": {"public": False, "basis": "own"},
        "streams": [
            s("polar-h10.rr", "beat-intervals", "ms", "reference"),
            s("psg.stages", "sleep-stage", "stage", "reference", scored_by={"kind": "psg", "rules": "AASM 2.6", "scorers": 2}),
            s("psg.eeg", "eeg", "uV", "reference", rate_hz=256, sensor="eeg", processing="raw", channels=[{"name": "c3_m2", "unit": "uV"}]),
            s("psg.flow", "breathing", "channels", "reference", rate_hz=32, sensor="cannula", channels=[{"name": "pressure", "unit": "cmH2O"}]),
            s("psg.events", "respiratory-event", "event", "reference"),
            s("psg.rhythm", "rhythm", "rhythm", "reference"),
            s("video.steps", "step-events", "step", "reference"),
            s("video.condition", "condition", "condition", "reference"),
            s("cart.gas", "gas-exchange", "mL/min", "reference", sensor="gas"),
            s("ring.ppg", "ppg", "channels", rate_hz=25, even=True, sensor="ppg-inner", processing="raw", polarity="pulse-down",
              channels=[{"name": "green", "unit": "adc", "light": "green", "wavelength_nm": 526, "led": 1, "photodiode": "pd1"},
                        {"name": "ir", "unit": "adc", "light": "infrared", "led": 2, "photodiode": "pd1"},
                        {"name": "dark", "unit": "adc", "light": "ambient"}]),
            s("ring.motion", "motion", "g", rate_hz=25, sensor="imu", range_g=8,
              axes="x runs along the finger toward the tip, z points out of the skin"),
            s("ring.gyro", "gyro", "deg/s", rate_hz=25, sensor="imu", axes="as ring.motion"),
            s("ring.steps", "steps", "count", grain_s=60, stamp="end"),
            s("ring.resp", "resp-rate", "breaths/min", grain_s=60, stamp="end"),
            s("ring.energy", "energy", "kcal", grain_s=60, stamp="end", part="total"),
            s("ring.stages", "sleep-stage", "stage"),
            s("ring.record", "record", "record"),
            s("watch.eda", "eda", "uS", rate_hz=4, sensor="eda", processing="device-filtered"),
            s("watch.label", "label", "label", vocabulary="the dataset's protocol phases"),
            s("phone.rating", "rating", "level", question="How rested do you feel?", scale={"min": 1, "max": 5}),
        ],
    }


def _at(*ms: int) -> pa.Array:
    return recording.stamps([T0 + m for m in ms])


def full_tables() -> dict[str, pa.Table]:
    n = 25 * 60
    t25 = T0 + np.arange(n) * 40
    wave = np.sin(t25 / 1000.0)
    day = pa.array([date(2025, 12, 15)], pa.date32())
    return {
        "polar-h10.rr": pa.table({"t": recording.stamps(T0 + 1000 * np.arange(1, 601)), "ms": np.full(600, 1000.0)}),
        "psg.stages": pa.table({"t": _at(0, 120_000, 240_000, 360_000), "end": _at(120_000, 240_000, 360_000, 600_000),
                                "stage": ["wake", "n1", "n2", "n3"]}),
        "psg.eeg": pa.table({"t": recording.stamps(T0 + np.arange(2560) * 1000 // 256), "c3_m2": np.zeros(2560)}),
        "psg.flow": pa.table({"t": recording.stamps(T0 + np.arange(320) * 1000 // 32), "pressure": np.zeros(320)}),
        "psg.events": pa.table({"t": _at(300_000), "end": _at(315_000), "event": ["hypopnea"]}),
        "psg.rhythm": pa.table({"t": _at(0, 200_000), "end": _at(200_000, 600_000), "rhythm": ["sinus", "atrial-fibrillation"],
                                "words": ["(N", "(AFIB"]}),
        "video.steps": pa.table({"t": _at(1000, 1550, 2100)}),
        "video.condition": pa.table({"t": _at(0, 300_000), "end": _at(300_000, 600_000), "condition": ["rest", "other"],
                                     "words": ["lying still", None]}),
        "cart.gas": pa.table({"t": _at(4000, 8000), "vo2": [250.0, 260.0], "vco2": [200.0, 210.0]}),
        "ring.ppg": pa.table({"t": recording.stamps(t25), "green": wave, "ir": wave, "dark": np.zeros(n)}),
        "ring.motion": pa.table({"t": recording.stamps(t25), "x": wave, "y": wave, "z": wave}),
        "ring.gyro": pa.table({"t": recording.stamps(t25), "x": wave, "y": wave, "z": wave}),
        "ring.steps": pa.table({"t": _at(60_000, 120_000), "value": [0.0, 12.0]}),
        "ring.resp": pa.table({"t": _at(60_000, 120_000), "value": [14.0, 15.0]}),
        "ring.energy": pa.table({"t": _at(60_000, 120_000), "value": [1.1, 1.2]}),
        "ring.stages": pa.table({"t": _at(0, 300_000), "end": _at(300_000, 600_000), "stage": ["light", "deep"]}),
        "ring.record": pa.table({
            "t": _at(0, 0, 60_000, 120_000),
            "end": pa.array([None, None, None, T0 + 180_000], pa.int64()).cast(pa.timestamp("ms", tz="UTC")),
            "date": pa.concat_arrays([day, day, pa.nulls(2, pa.date32())]),
            "type": ["hr.lowest.nightly", "readiness.oura", "hr", "rhythm.af"],
            "value": [48.0, 82.0, 55.0, None], "unit": ["bpm", "score", "bpm", "s"],
            "attrs": [None, json.dumps({"window": "the maker's own"}), None, None]}),
        "watch.eda": pa.table({"t": recording.stamps(T0 + np.arange(40) * 250), "value": np.full(40, 0.8)}),
        "watch.label": pa.table({"t": _at(0), "end": _at(600_000), "label": ["baseline"]}),
        "phone.rating": pa.table({"t": _at(590_000), "value": [4.0]}),
    }


@pytest.fixture
def full(tmp_path: Path) -> Path:
    return recording.write(tmp_path / "full", full_description(), full_tables())


def test_every_kind_round_trips(full: Path):
    rec = recording.open(full)
    assert rec.version == (0, 2, 0)
    used = {s["kind"] for s in rec.description["streams"]}
    assert used == set(recording.KINDS) - {"heart-rate", "hrv-rmssd", "ecg", "spo2", "skin-temperature"}
    assert rec.references["sleep-stages"] == "psg" and rec.reference_for("steps")["form_factor"] == "annotation"
    assert rec.reference_for("spo2")["id"] == "polar-h10"
    assert rec.placement("ring") == {"site": "finger", "side": "left", "dominant": False, "detail": "index finger"}
    assert rec.placement("phone") == {"site": "other", "side": None, "dominant": None}
    assert rec.form_factor("watch") == "watch" and rec.placement("video") is None
    assert [recording.collapse(s) for s in rec.stream("psg.stages")["stage"]] == ["wake", "light", "light", "deep"]
    rows = rec.stream("ring.record")
    assert list(rows.columns) == ["t", "end", "date", "type", "value", "unit", "attrs"] and rows["value"].isna().sum() == 1
    assert list(rec.stream("video.steps").columns) == ["t"]
    assert recording.main(["check", str(full)]) == 0


def test_a_full_recording_matches_the_published_schema(full: Path):
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "recording.schema.json").read_text())
    assert list(Draft202012Validator(schema).iter_errors(json.loads((full / recording.DESCRIPTION).read_text()))) == []


def test_a_description_with_no_version_is_written_as_0_1(tmp_path: Path):
    d = description()
    del d["format_version"]
    for ch in d["streams"][2]["channels"]:
        ch.pop("light")
    folder = recording.write(tmp_path / "old", d, tables())
    rec = recording.open(folder)
    assert rec.description["format_version"] == "0.1.0" and "placement" not in rec.device("ring")
    assert rec.placement("ring") == {"site": "finger", "side": "left", "dominant": None}
    assert rec.references == {} and rec.reference_for("heart-rate")["id"] == "polar-h10"


def test_a_0_2_writer_fills_placement_from_worn(written: Path):
    rec = recording.open(written)
    assert rec.device("polar-h10")["placement"] == {"site": "chest", "side": None, "dominant": None}


@pytest.mark.parametrize("worn,site,side", [
    ("chest", "chest", None), ("Chest", "chest", None), ("left index finger", "finger", "left"),
    ("Left upper arm", "upper-arm", "left"), ("wrist, side not given", "wrist", None), ("left wrist", "wrist", "left"),
    ("left and right wrist", "wrist", None), ("on the bedside table", "other", None), ("forearm", "forearm", None),
    ("finger and wrist", "other", None), ("lower back", "lower-back", None), (None, "other", None),
])
def test_placement_from_worn_words(worn, site, side):
    assert recording.placement_from_worn(worn) == {"site": site, "side": side, "dominant": None}


def _stream(d: dict, sid: str) -> dict:
    return next(s for s in d["streams"] if s["id"] == sid)


def _device(d: dict, did: str) -> dict:
    return next(x for x in d["devices"] if x["id"] == did)


BAD_02 = [
    ("person.dominant_hand", lambda d: d["person"].update(dominant_hand="both")),
    ("session.setting", lambda d: d["session"].update(setting="office")),
    ("session.protocol", lambda d: d["session"].update(protocol=" ")),
    ("placement.site must be one of", lambda d: _device(d, "ring").update(placement={"site": "toe"})),
    ("placement.side", lambda d: _device(d, "ring")["placement"].update(side="middle")),
    ("placement.dominant", lambda d: _device(d, "ring")["placement"].update(dominant="yes")),
    ("placement holds only", lambda d: _device(d, "ring")["placement"].update(colour="gold")),
    ("placement must say where it was worn", lambda d: _device(d, "watch").pop("placement")),
    ("form_factor must be one of", lambda d: _device(d, "ring").update(form_factor="necklace")),
    ("route name annotated", lambda d: _device(d, "video")["route"].update(name="the maker's export")),
    ("route name annotated", lambda d: _device(d, "ring")["route"].update(name="annotated")),
    ("worn must be given", lambda d: _device(d, "ring").pop("worn")),
    ("sensors must list each sensor once", lambda d: _device(d, "ring")["sensors"].append({"id": "imu", "kind": "imu"})),
    ("sensor kind 'camera'", lambda d: _device(d, "ring")["sensors"].append({"id": "cam", "kind": "camera"})),
    ("is not among its device's sensors", lambda d: _stream(d, "watch.eda").update(sensor="imu")),
    ("processing must be one of", lambda d: _stream(d, "ring.ppg").update(processing="smoothed")),
    ("polarity is for light streams", lambda d: _stream(d, "ring.motion").update(polarity="pulse-up")),
    ("polarity is for light streams", lambda d: _stream(d, "ring.ppg").update(polarity="upside-down")),
    ("range_g is for motion", lambda d: _stream(d, "ring.gyro").update(range_g=8)),
    ("range_g is for motion", lambda d: _stream(d, "ring.motion").update(range_g=-1)),
    ("axes is for motion and gyro", lambda d: _stream(d, "ring.motion").update(axes="")),
    ("axes is for motion and gyro", lambda d: _stream(d, "watch.eda").update(axes="x along the arm")),
    ("even must be true or false", lambda d: _stream(d, "ring.steps").update(even=True)),
    ("even must be true or false", lambda d: _stream(d, "ring.ppg").update(even="yes")),
    ("light must say which light", lambda d: _stream(d, "ring.ppg")["channels"][0].pop("light")),
    ("light must be one of", lambda d: _stream(d, "ring.ppg")["channels"][0].update(light="blue")),
    ("led and photodiode", lambda d: _stream(d, "ring.ppg")["channels"][0].update(led=[1, 2])),
    ("must say who scored them", lambda d: _stream(d, "psg.stages").pop("scored_by")),
    ("scored_by is for sleep stages", lambda d: _stream(d, "psg.stages").update(scored_by={"kind": "a tech"})),
    ("scored_by is for sleep stages", lambda d: _stream(d, "ring.steps").update(scored_by={"kind": "psg"})),
    ("part must say", lambda d: _stream(d, "ring.energy").pop("part")),
    ("vocabulary must name", lambda d: _stream(d, "watch.label").pop("vocabulary")),
    ("question must give", lambda d: _stream(d, "phone.rating").pop("question")),
    ("scale must give", lambda d: _stream(d, "phone.rating").update(scale={"min": 5, "max": 1})),
    ("unit must be one of", lambda d: _stream(d, "ring.gyro").update(unit="g")),
    ("references.steps", lambda d: d["references"].update(steps="ring")),
    ("must be the reference or named in references", lambda d: d["references"].pop("energy")),
    ("references must map each measure", lambda d: d["references"].update({"Heart Rate": "polar-h10"})),
    ("arrived in format 0.2.0", lambda d: d.update(format_version="0.1.0")),
]


@pytest.mark.parametrize("reason,change", BAD_02, ids=[f"{i}-{r}" for i, (r, _) in enumerate(BAD_02)])
def test_checker_refuses_a_malformed_0_2_description(full: Path, reason: str, change):
    _rewrite(full, change)
    found = recording.check(full)
    assert any(reason in p for p in found), found


SCHEMA_REFUSES = ["placement.site must be one of", "form_factor must be one of", "light must say which light",
                  "light must be one of", "must say who scored them", "part must say", "vocabulary must name",
                  "question must give", "placement must say where it was worn", "processing must be one of"]


@pytest.mark.parametrize("reason,change", [(r, c) for r, c in BAD_02 if r in SCHEMA_REFUSES], ids=SCHEMA_REFUSES)
def test_the_published_schema_refuses_what_it_can(full: Path, reason: str, change):
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "recording.schema.json").read_text())
    d = json.loads((full / recording.DESCRIPTION).read_text())
    change(d)
    assert list(Draft202012Validator(schema).iter_errors(d)), reason


def _record_table(t: pa.Table, **changes) -> pa.Table:
    for name, values in changes.items():
        t = t.set_column(t.column_names.index(name), name, pa.array(values, t[name].type))
    return t


BAD_02_TABLES = [
    ("condition 'napping'", "video.condition", lambda t: t.set_column(2, "condition", pa.array(["rest", "napping"]))),
    ("event 'snore'", "psg.events", lambda t: t.set_column(2, "event", pa.array(["snore"]))),
    ("rhythm 'afib'", "psg.rhythm", lambda t: t.set_column(2, "rhythm", pa.array(["sinus", "afib"]))),
    ("stage 'n4'", "psg.stages", lambda t: t.set_column(2, "stage", pa.array(["wake", "n1", "n2", "n4"]))),
    ("a span ends at or before it starts", "watch.label", lambda t: t.set_column(1, "end", t["t"])),
    ("outside the scale", "phone.rating", lambda t: t.set_column(1, "value", pa.array([7.0]))),
    ("not a type in types.yaml", "ring.record", lambda t: _record_table(t, type=["hr.lowest.nightly", "readiness.oura", "hr", "mood.ring"])),
    ("unit must be bpm", "ring.record", lambda t: _record_table(t, unit=["bpm", "score", "/min", "s"])),
    ("a daily row has a date and no end", "ring.record", lambda t: _record_table(t, date=[None, date(2025, 12, 15), None, None])),
    ("an interval row has an end", "ring.record", lambda t: _record_table(t, end=[None, None, None, None])),
    ("only an interval may have no value", "ring.record", lambda t: _record_table(t, value=[None, 82.0, 55.0, None])),
    ("attrs must be a JSON object", "ring.record", lambda t: _record_table(t, attrs=["[1]", None, None, None])),
    ("column type has empty values", "ring.record", lambda t: _record_table(t, type=["hr", None, "hr", "rhythm.af"])),
]


@pytest.mark.parametrize("reason,stream,change", BAD_02_TABLES, ids=[r for r, _, _ in BAD_02_TABLES])
def test_checker_refuses_a_malformed_0_2_table(full: Path, reason: str, stream: str, change):
    rec = recording.Recording(full)
    _replace_table(full, stream, change(rec.table(stream)))
    found = recording.check(full)
    assert any(reason in p for p in found), found


def test_the_shipped_tables_match_recording_yaml():
    path = Path(__file__).resolve().parents[3] / "schema" / "recording.yaml"
    if not path.exists():
        pytest.skip("schema/recording.yaml is not beside this package")
    raw = yaml.safe_load(path.read_text())
    assert recording.FORMAT_VERSION == raw["format_version"] and recording.VERSIONS == tuple(raw["versions"])
    assert list(recording.KINDS) == list(raw["kinds"]) and recording.COLLAPSE == raw["stages"]
    assert recording.SITES == tuple(raw["sites"]) and recording.FORM_FACTORS == tuple(raw["form_factors"])


def test_the_catalogues_kinds_are_form_factors():
    """web/lib/wearables.ts and the recording format share one vocabulary; its `reference` is a role, not a shape."""
    path = Path(__file__).resolve().parents[3] / "web" / "lib" / "wearables.ts"
    if not path.exists():
        pytest.skip("the site is not beside this package")
    kinds = re.search(r"export const KINDS = \[([^\]]*)\]", path.read_text()).group(1)
    assert set(re.findall(r'"([a-z-]+)"', kinds)) - {"reference"} <= set(recording.FORM_FACTORS)
