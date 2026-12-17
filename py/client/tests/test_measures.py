"""The measure contract: the registry, the view and its leakage wall, grids, answer checks and the loader, plus the
regression anchor that a view of a held GalaxyPPG recording gives the bench's prepared arrays to the bit."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from bodydata import measures, recording
from bodydata.measures import MEASURES, Refused

REPO = Path(__file__).resolve().parents[3]
ADAPTERS = REPO / "py" / "bench" / "adapters"
T0 = 1_765_752_000_000  # 2025-12-14T22:40:00Z in unix milliseconds
REF_SENTINEL, ANSWER_SENTINEL = 4321.5, 987.25


def _stream(sid, kind, made="as-sold", **kw):
    return {"id": sid, "device": sid.split(".")[0], "kind": kind, "made_by": {"kind": made}, "clock": sid.split(".")[0], **kw}


def description(extra_devices=(), references=None) -> dict:
    """A ten-minute night: a chest strap as the reference, a ring carrying every kind a view could be tempted by."""
    d = {
        "id": "wall-night",
        "person": {"pseudonym": "N01", "sex": None, "age_band": None},
        "session": {"kind": "night", "start": "2025-12-14T22:40:00Z", "end": "2025-12-14T22:50:00Z", "tz_offset_min": 0},
        "devices": [
            {"id": "strap", "model": "A chest strap", "firmware": None, "worn": "chest", "role": "reference",
             "route": {"name": "Bluetooth", "tool": "a logger", "tool_version": None}},
            {"id": "ring", "model": "A ring", "firmware": None, "worn": "left index finger", "role": "device",
             "form_factor": "ring", "placement": {"site": "finger", "side": "left", "dominant": False, "detail": "index"},
             "sensors": [{"id": "ppg1", "kind": "ppg", "model": "an optical front end", "maker": "a maker"}],
             "route": {"name": "the maker's app export", "tool": "the app", "tool_version": None}},
            *extra_devices,
        ],
        "reference": "strap",
        "clocks": [{"id": "strap", "kind": "phone", "to_utc_ms": 0}, {"id": "ring", "kind": "device", "to_utc_ms": 0},
                   {"id": "lab", "kind": "logger", "to_utc_ms": 0}],
        "consent": {"public": False, "basis": "own"},
        "streams": [
            _stream("strap.rr", "beat-intervals", "reference", unit="ms"),
            _stream("strap.ecg", "ecg", "reference", unit="uV", rate_hz=130, channels=[{"name": "ecg", "unit": "uV"}]),
            _stream("strap.motion", "motion", "reference", unit="mg", rate_hz=25),
            _stream("ring.ppg", "ppg", unit="channels", rate_hz=25, sensor="ppg1",
                    channels=[{"name": "ir", "unit": "adc", "light": "infrared"}, {"name": "green", "unit": "adc", "light": "green"}],
                    status_ok=[0]),
            _stream("ring.motion", "motion", unit="m/s2", rate_hz=25),
            _stream("ring.hr", "heart-rate", unit="bpm", grain_s=60, stamp="end"),
            _stream("ring.ibi", "beat-intervals", unit="ms"),
            _stream("ring.rmssd", "hrv-rmssd", unit="ms", grain_s=300, stamp="end"),
            _stream("ring.stages", "sleep-stage", unit="stage"),
            _stream("ring.spo2", "spo2", unit="%", grain_s=60, stamp="end"),
            _stream("ring.skin-temperature", "skin-temperature", unit="degC", grain_s=60, stamp="end"),
        ],
    }
    if references:
        d["references"] = references
    return d


def tables(extra=None) -> dict[str, pa.Table]:
    n = 25 * 600
    t = T0 + np.arange(n) * 40
    keep = (t < T0 + 100_000) | (t >= T0 + 102_000)  # a two-second hole at 100 s
    status = np.where(np.arange(n) % 1000 == 7, -1, 0).astype(np.int32)  # a bad reading every 40 s
    beats = T0 + np.cumsum(np.full(600, 1000)).astype(np.int64)
    minute = T0 + 60_000 * np.arange(1, 11)
    out = {
        "strap.rr": pa.table({"t": recording.stamps(beats), "ms": np.full(600, REF_SENTINEL)}),
        "strap.ecg": pa.table({"t": recording.stamps(T0 + (np.arange(130 * 60) * 1000) // 130), "ecg": np.full(130 * 60, REF_SENTINEL)}),
        "strap.motion": pa.table({"t": recording.stamps(t), **{k: np.full(n, REF_SENTINEL) for k in "xyz"}}),
        "ring.ppg": pa.table({"t": recording.stamps(t[keep]), "ir": np.sin(t[keep] / 1000.0), "green": (t[keep] - T0) / 1000.0,
                              "status": status[keep]}),
        "ring.motion": pa.table({"t": recording.stamps(t), "x": np.full(n, 9.80665), "y": np.zeros(n), "z": np.full(n, -4.903325)}),
        "ring.hr": pa.table({"t": recording.stamps(minute), "value": np.full(10, ANSWER_SENTINEL)}),
        "ring.ibi": pa.table({"t": recording.stamps(beats), "ms": np.full(600, 1000.0)}),
        "ring.rmssd": pa.table({"t": recording.stamps(T0 + 300_000 * np.arange(1, 3)), "value": np.full(2, ANSWER_SENTINEL)}),
        "ring.stages": pa.table({"t": recording.stamps([T0]), "end": recording.stamps([T0 + 600_000]), "stage": ["deep"]}),
        "ring.spo2": pa.table({"t": recording.stamps(minute), "value": np.full(10, ANSWER_SENTINEL / 10)}),
        "ring.skin-temperature": pa.table({"t": recording.stamps(minute), "value": np.full(10, 33.5)}),
    }
    return {**out, **(extra or {})}


@pytest.fixture
def night(tmp_path: Path) -> recording.Recording:
    return recording.open(recording.write(tmp_path / "night", description(), tables()))


def _everything(view: measures.View) -> str:
    return json.dumps(view.about) + "".join(repr(a.tolist()) for a in view.arrays.values())


# ---- the registry ----

def test_registry_names_and_kinds():
    for m in MEASURES.values():
        assert m.id == m.id.lower() and " " not in m.id
        assert m.grid in measures.GRIDS and m.answer in measures.ANSWERS
        assert not set(m.needs + m.reads) & set(m.gives), m.id
        assert (m.simple is not None) == (m.id in measures.SIMPLE) or m.id == "sleep-stages", m.id
        assert m.answer != "label" or m.labels
    assert {"heart-rate", "hrv", "sleep-wake", "sleep-stages", "steps", "breathing", "spo2", "skin-temperature"} <= set(MEASURES)


# ---- the view and its leakage wall ----

@pytest.mark.parametrize("measure", sorted(MEASURES))
def test_view_never_holds_the_reference_or_an_answer(night, measure):
    m = MEASURES[measure]
    if not any(s["kind"] in m.needs for s in night.streams(device="ring")):
        with pytest.raises(Refused, match="holds no stream"):
            measures.build_view(night, measure, "ring")
        return
    view = measures.build_view(night, measure)
    assert view.device["id"] == "ring"
    kinds = {s["kind"] for s in view.signals.values()}
    assert kinds <= set(m.needs + m.reads) and not kinds & set(m.gives)
    text = _everything(view)
    assert "strap" not in text and str(REF_SENTINEL) not in text and str(ANSWER_SENTINEL) not in text
    assert str(ANSWER_SENTINEL / 10) not in text or "spo2" in m.reads + m.needs
    assert "sleep-stage" not in kinds and "hrv-rmssd" not in kinds


def test_inputs_folder_holds_only_the_view_and_grid(night, tmp_path):
    folder = measures.write_inputs(tmp_path / "in" / night.id, measures.build_view(night, "heart-rate"),
                                   measures.grid_for(night, {"kind": "windows", "width_s": 8, "step_s": 2}))
    assert sorted(p.name for p in folder.iterdir()) == ["at.csv", "view.json", "view.npz"]
    with np.load(folder / "view.npz", allow_pickle=False) as z:
        assert all(z[k].dtype != object for k in z.files)
    assert "strap" not in (folder / "view.json").read_text()


def test_a_reference_is_refused_including_format_0_2_references(tmp_path):
    pulse = {"id": "oximeter", "model": "A finger oximeter", "firmware": None, "worn": "finger", "role": "reference",
             "route": {"name": "export", "tool": "a tool", "tool_version": None}}
    d = description([pulse], references={"heart-rate": "strap", "spo2": "oximeter"})
    d["streams"].append(_stream("oximeter.ppg", "ppg", "reference", unit="channels", rate_hz=25, clock="lab", channels=[{"name": "red", "unit": "adc"}]))
    d["streams"][-1]["clock"] = "lab"
    extra = {"oximeter.ppg": pa.table({"t": recording.stamps(T0 + np.arange(100) * 40), "red": np.full(100, REF_SENTINEL)})}
    rec = recording.Recording(recording.write(tmp_path / "r", d, tables(extra)))
    with pytest.raises(Refused, match="is a reference"):
        measures.build_view(rec, "heart-rate", "oximeter")
    with pytest.raises(Refused, match="is a reference"):
        measures.build_view(rec, "heart-rate", "strap")
    view = measures.build_view(rec, "spo2")
    assert view.device["id"] == "ring" and str(REF_SENTINEL) not in _everything(view)


def test_view_reads_format_0_2_fields_and_tolerates_0_1(night):
    view = measures.build_view(night, "heart-rate")
    assert view.placement == "finger" and view.device["form_factor"] == "ring"
    assert view.signals["ppg"]["sensor"] == "ppg1"
    assert [c["light"] for c in view.signals["ppg"]["channels"]] == ["infrared", "green"]
    assert view.signals["accel"]["unit"] == "g" and view.signals["accel"]["from_unit"] == "m/s2"


def test_view_of_a_format_0_1_recording(tmp_path):
    d = description()
    for x in d["devices"]:
        for k in ("form_factor", "placement", "sensors"):
            x.pop(k, None)
    for s in d["streams"]:
        s.pop("sensor", None)
    view = measures.build_view(recording.open(recording.write(tmp_path / "old", d, tables())), "heart-rate")
    assert view.placement is None and view.device["form_factor"] is None and "sensor" not in view.signals["ppg"]
    assert view.device["worn"] == "left index finger"


def test_even_grid_stamped_rows_gaps_and_units(night):
    view = measures.build_view(night, "heart-rate")
    t, cols = view.stamped("ppg")
    assert len(t) == 25 * 598 - 15 and t[0] == 0.0  # 50 samples in the hole, 15 with a bad status
    rate, even, gap = view.even("ppg")
    assert rate == 25 and len(even["green"]) == 25 * 600
    x = view.even_t("ppg")
    assert np.allclose(even["green"], np.clip(x, 0, t[-1]))  # the green channel is a straight line in time
    assert gap[x.searchsorted(101.0)] and not gap[x.searchsorted(99.0)] and not gap[-1]
    assert view.arrays["ppg.gaps"].tolist() == [[99.96, 102.0]]
    _, acc, _ = view.even("accel")
    assert acc["x"].dtype == np.float32 and acc["x"][0] == np.float32(1.0) and acc["z"][0] == np.float32(-0.5)
    assert view.arrays["accel.x"].dtype == np.float32 and view.arrays["ppg.green"].dtype == np.float64
    g = measures.Grid("windows", np.array([90.0, 96.0, 110.0, 594.0]), np.array([98.0, 104.0, 118.0, 602.0]))
    assert view.covered("ppg", g).tolist() == [True, False, True, False]


@pytest.mark.parametrize("polarity, measure, flipped", [("pulse-down", "heart-rate", True), ("pulse-up", "heart-rate", False),
                                                       ("unknown", "heart-rate", False), (None, "heart-rate", False),
                                                       ("pulse-down", "spo2", False)])
def test_pulse_down_light_is_turned_pulse_up(tmp_path, polarity, measure, flipped):
    d = description()
    if polarity:
        next(s for s in d["streams"] if s["id"] == "ring.ppg")["polarity"] = polarity
    rec = recording.open(recording.write(tmp_path / "light", d, tables()))
    plain = measures.build_view(recording.open(recording.write(tmp_path / "plain", description(), tables())), measure)
    view = measures.build_view(rec, measure)
    sign = -1 if flipped else 1
    for key in ("ppg.green", "ppg.ir", "ppg.even.green", "ppg.even.ir"):
        assert np.array_equal(view.arrays[key], sign * plain.arrays[key]), key
    sig = view.signals["ppg"]
    assert sig.get("polarity") == ("pulse-up" if flipped else polarity)
    assert sig.get("from_polarity") == ("pulse-down" if flipped else None)


def test_view_round_trips_through_its_files(night, tmp_path):
    view = measures.build_view(night, "sleep-wake")
    view.save(tmp_path / "v")
    back = measures.View.load(tmp_path / "v")
    assert back.about == json.loads(json.dumps(view.about))
    assert set(back.arrays) == set(view.arrays) and all(np.array_equal(back.arrays[k], view.arrays[k]) for k in view.arrays)


@pytest.mark.parametrize("rows", [13, 997, 25 * 600])
@pytest.mark.parametrize("polarity, measure", [(None, "heart-rate"), ("pulse-down", "heart-rate"), (None, "sleep-wake"), (None, "spo2")])
def test_a_view_written_a_chunk_at_a_time_is_the_view_to_the_bit(tmp_path, rows, polarity, measure):
    d = description()
    if polarity:
        next(s for s in d["streams"] if s["id"] == "ring.ppg")["polarity"] = polarity
    rec = recording.open(recording.write(tmp_path / "rec", d, tables()))
    whole = measures.build_view(rec, measure)
    back = measures.View.load(measures.write_view(rec, measure, None, tmp_path / "v", rows=rows))
    assert back.about == json.loads(json.dumps(whole.about))
    assert list(back.arrays) == list(whole.arrays)
    for k, a in whole.arrays.items():
        assert (back.arrays[k].dtype, back.arrays[k].shape, back.arrays[k].tobytes()) == (a.dtype, a.shape, a.tobytes()), k


def test_a_view_of_a_stream_with_no_good_rows_is_empty_and_all_gap(tmp_path):
    t = tables()
    t["ring.ppg"] = t["ring.ppg"].set_column(3, "status", pa.array(np.full(t["ring.ppg"].num_rows, -1, np.int32)))
    rec = recording.open(recording.write(tmp_path / "rec", description(), t))
    whole = measures.build_view(rec, "heart-rate")
    back = measures.View.load(measures.write_view(rec, "heart-rate", None, tmp_path / "v", rows=100))
    assert len(whole.arrays["ppg.t"]) == 0 and whole.arrays["ppg.even.gap"].all() and np.isnan(whole.arrays["ppg.even.ir"]).all()
    for k, a in whole.arrays.items():
        assert (back.arrays[k].dtype, back.arrays[k].shape, back.arrays[k].tobytes()) == (a.dtype, a.shape, a.tobytes()), k


# ---- grids ----

def test_windows_end_within_the_length_exactly():
    g = measures.windows(30.0, 8, 2)
    assert g.t.tolist() == [0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22] and g.end[-1] == 30
    assert len(measures.windows(0.9, 0.1, 0.1)) == 9  # (0.9 - 0.1) / 0.1 is 7.999... in floats
    assert len(measures.windows(7.9, 8, 2)) == 0
    e = measures.epochs(95.0)
    assert e.kind == "epochs" and e.t.tolist() == [0, 30, 60]


def test_grid_for_a_recording_and_its_file(night, tmp_path):
    w = measures.grid_for(night, {"kind": "windows", "width_s": 8, "step_s": 2})
    assert len(w) == (600 - 8) // 2 + 1
    assert measures.grid_for(night, {"kind": "nights"}).t.tolist() == [0.0]
    assert measures.grid_for(night, {"kind": "spans"}).end.tolist() == [600.0]
    with pytest.raises(Refused, match="no walk span"):
        measures.grid_for(night, {"kind": "spans", "condition": "walk"})
    with pytest.raises(Refused):
        measures.grid_for(night, {"kind": "fortnights"})
    measures.write_grid(tmp_path / "at.csv", measures.given("epochs", [0, 30, 60.5], 30))
    assert (tmp_path / "at.csv").read_text() == "t,end\n0,30\n30,60\n60.5,90.5\n"
    back = measures.read_grid(tmp_path / "at.csv", "epochs")
    assert back.t.tolist() == [0, 30, 60.5] and back.width() == 30


# ---- answer checks ----

@pytest.mark.parametrize("answer, want", [(5123, 5123), (np.int64(7), 7), ([1.0, 2.5], 2), (np.array([]), 0), ((0.5,), 1)])
def test_count_of_takes_counts_and_times(answer, want):
    assert measures.count_of(answer, "count_steps") == want


@pytest.mark.parametrize("answer, says", [(True, "a bool"), (-1, "below zero"), (5123.0, "whole number"), ("12", "a str"),
                                          ([[1.0, 2.0]], "shape"), ([1.0, float("nan")], "missing or endless"),
                                          (["a"], "other than numbers")])
def test_count_of_refuses_with_a_reason(answer, says):
    with pytest.raises(Refused, match=says):
        measures.count_of(answer, "count_steps")


def test_numbers_binaries_and_labels_are_checked():
    hr, sw, st = MEASURES["heart-rate"], MEASURES["sleep-wake"], MEASURES["sleep-stages"]
    assert np.isnan(measures.check(hr, [60, None, 70.5], 3, "f")[1])
    for bad, says in [([1, 2], "should give 3"), ([1, np.inf, 2], "endless"), ([1, -5, 2], "outside"), (["x", 1, 2], "other than numbers")]:
        with pytest.raises(Refused, match=says):
            measures.check(hr, bad, 3, "f")
    assert measures.check(sw, [True, 0, 1.0], 3, "f").tolist() == [1, 0, 1]
    with pytest.raises(Refused, match="0 or 1"):
        measures.check(sw, [0, 2, 1], 3, "f")
    assert measures.check(st, ["wake", "rem"], 2, "f") == ["wake", "rem"]
    with pytest.raises(Refused, match="one of wake"):
        measures.check(st, ["wake", "n2"], 2, "f")
    with pytest.raises(Refused, match="above 100|outside"):
        measures.check(MEASURES["spo2"], [101.0], 1, "f")


def test_sleep_stages_answer_in_the_declared_class_set():
    st = MEASURES["sleep-stages"]
    three = measures.answering(st, 3)
    assert measures.answering(st, None) is st and measures.answering(st, 4).labels == st.labels
    assert measures.check(three, ["wake", "nrem", None, "rem"], 4, "f") == ["wake", "nrem", None, "rem"]
    for m, got, says in [(three, ["wake", "light"], "'light' is a 4-class stage"), (st, ["nrem", "rem"], "'nrem' is a 3-class stage"),
                         (three, ["n2", "rem"], "one of wake, nrem, rem$")]:
        with pytest.raises(Refused, match=says):
            measures.check(m, got, 2, "f")
    for m, classes in [(st, 5), (MEASURES["activity"], 3)]:
        with pytest.raises(Refused, match="only on sleep-stages"):
            measures.answering(m, classes)


def test_unanswered_entries_follow_the_measure():
    hr = MEASURES["heart-rate"]
    got, empty = measures.settle(hr, np.array([np.nan, 60.0, np.nan, 70.0, np.nan]), "f")
    assert got.tolist() == [60, 60, 60, 70, 70] and empty == 3
    with pytest.raises(Refused, match="the method gave no heart rate for any window"):
        measures.settle(hr, np.array([np.nan, np.nan]), "f")
    with pytest.raises(Refused, match="needs one for each"):
        measures.settle(MEASURES["sleep-wake"], np.array([1.0, np.nan]), "f")
    got, empty = measures.settle(MEASURES["hrv"], np.array([30.0, np.nan]), "f")
    assert np.isnan(got[1]) and empty == 1
    got, empty = measures.settle(MEASURES["resting-hr"], np.array([np.nan]), "f")
    assert np.isnan(got[0]) and empty == 1


# ---- the loader ----

ALGORITHM = '''
import numpy as np

def heart_rate(ppg, accel, starts, hz, accel_hz):
    assert accel.shape == (len(ppg), 3) and hz == 25 and accel_hz == 25
    return np.where(starts < 16, np.nan, 60.0 + starts / 100)

def wide(ppg, accel, starts, hz, accel_hz, width=8):
    return np.full(len(starts), width * 10.0)

def sleep_view(view, at):
    t, cols = view.stamped("accel")
    return [int(cols["x"].mean() > 0.5)] * len(at)

def count_steps(t, x, y, z):
    assert t[1] == 0.01 and x.dtype == np.float64
    return list(t[::100])

def library_fails(view, at):
    import json
    return json.loads("{")

def own_bug(view, at):
    return 1 / 0

def refused(view, at):
    return "lots"
'''


@pytest.fixture
def inputs(night, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "algo.py").write_text(ALGORITHM)
    (tmp_path / "out").mkdir()

    def make(measure, at):
        folder = tmp_path / "in" / night.id
        measures.write_inputs(folder, measures.build_view(night, measure), measures.grid_for(night, at))
        return tmp_path / "in"
    return tmp_path, make


def test_loader_writes_the_bench_shapes(inputs):
    tmp, make = inputs
    said = []
    make("heart-rate", {"kind": "windows", "width_s": 8, "step_s": 2})
    assert measures.run(tmp / "in", tmp / "out", "heart-rate", "algo.py:heart_rate", "simple", tmp / "src", said.append) == []
    rows = (tmp / "out" / "wall-night.csv").read_text().splitlines()
    assert rows[:3] == ["t,value", "0,60.16", "2,60.16"] and rows[-1] == "592,65.92" and len(rows) == 1 + 297
    assert said == ["wall-night: 297 windows, 8 without an answer of their own, median 63.0 bpm"]
    assert not (tmp / "out" / "missed.json").exists()


def test_loader_steps_and_sleep_forms(inputs):
    tmp, make = inputs
    make("steps", {"kind": "spans"})
    measures.run(tmp / "in", tmp / "out", "steps", "algo.py:count_steps", "simple", tmp / "src", lambda s: None)
    assert (tmp / "out" / "wall-night.csv").read_text() == "t,value\n0,600\n"
    make("sleep-wake", {"kind": "epochs"})
    measures.run(tmp / "in", tmp / "out", "sleep-wake", "algo.py:sleep_view", "view", tmp / "src", lambda s: None)
    assert (tmp / "out" / "wall-night.csv").read_text() == "t,value\n" + "".join(f"{30 * i},1\n" for i in range(20))


def test_width_must_be_taken_or_eight(inputs):
    tmp, make = inputs
    make("heart-rate", {"kind": "windows", "width_s": 60, "step_s": 60})
    with pytest.raises(Refused, match="8-second windows only"):
        measures.run(tmp / "in", tmp / "out", "heart-rate", "algo.py:heart_rate", "simple", tmp / "src", lambda s: None)
    measures.run(tmp / "in", tmp / "out", "heart-rate", "algo.py:wide", "simple", tmp / "src", lambda s: None)
    assert (tmp / "out" / "wall-night.csv").read_text().splitlines()[1] == "0,600.00"


def test_missed_person_rule(inputs):
    tmp, make = inputs
    make("sleep-wake", {"kind": "epochs"})
    missed = measures.run(tmp / "in", tmp / "out", "sleep-wake", "algo.py:library_fails", "view", tmp / "src", lambda s: None)
    assert [m["person"] for m in missed] == ["wall-night"] and "JSONDecodeError" in missed[0]["reason"]
    about = tmp / "in" / "wall-night" / "view.json"
    about.write_text(json.dumps({**json.loads(about.read_text()), "duration_s": 8 * 3600.0}))
    missed = measures.run(tmp / "in", tmp / "out", "sleep-wake", "algo.py:library_fails", "view", tmp / "src", lambda s: None)
    assert missed[0]["reason"].startswith("0.17 hours of recording: "), "the data the view holds, not the session's span"
    assert json.loads((tmp / "out" / "missed.json").read_text()) == missed and not (tmp / "out" / "wall-night.csv").exists()
    with pytest.raises(Refused, match="own_bug failed on wall-night: ZeroDivisionError"):
        measures.run(tmp / "in", tmp / "out", "sleep-wake", "algo.py:own_bug", "view", tmp / "src", lambda s: None)
    with pytest.raises(Refused, match="refused returned a str"):
        measures.run(tmp / "in", tmp / "out", "sleep-wake", "algo.py:refused", "view", tmp / "src", lambda s: None)
    for call, says in [("algo.py:nothing", "no function"), ("../algo.py:f", "plain relative"), ("nocolon", "module:function")]:
        with pytest.raises(Refused, match=says):
            measures.run(tmp / "in", tmp / "out", "sleep-wake", call, "view", tmp / "src", lambda s: None)
    with pytest.raises(Refused, match=r"is called as fn\(view, at\)$"):
        measures.run(tmp / "in", tmp / "out", "spo2", "algo.py:heart_rate", "simple", tmp / "src", lambda s: None)


def test_command_line_builds_and_runs(night, tmp_path, capsys):
    (tmp_path / "algo.py").write_text(ALGORITHM)
    (tmp_path / "out").mkdir()
    at = json.dumps({"kind": "windows", "width_s": 8, "step_s": 2})
    assert measures.main(["view", str(night.folder), str(tmp_path / "in" / "n1"), "--measure", "heart-rate", "--at", at]) == 0
    assert measures.main(["run", "--in", str(tmp_path / "in"), "--out", str(tmp_path / "out"), "--measure", "heart-rate",
                          "--call", "algo.py:heart_rate", "--form", "simple", "--src", str(tmp_path)]) == 0
    assert "n1: 297 windows" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="no function"):
        measures.main(["run", "--in", str(tmp_path / "in"), "--out", str(tmp_path / "out"), "--measure", "heart-rate",
                       "--call", "algo.py:none", "--src", str(tmp_path)])


def test_command_line_takes_the_class_set(night, tmp_path):
    (tmp_path / "algo.py").write_text("def three(view, at):\n    return ['nrem'] * len(at)\n")
    (tmp_path / "out").mkdir()
    measures.main(["view", str(night.folder), str(tmp_path / "in" / "n1"), "--measure", "sleep-stages", "--at", '{"kind": "epochs"}'])
    args = ["run", "--in", str(tmp_path / "in"), "--out", str(tmp_path / "out"), "--measure", "sleep-stages",
            "--call", "algo.py:three", "--src", str(tmp_path)]
    with pytest.raises(SystemExit, match="'nrem' is a 3-class stage"):
        measures.main(args)
    assert measures.main([*args, "--classes", "3"]) == 0
    assert (tmp_path / "out" / "n1.csv").read_text().splitlines()[:2] == ["t,value", "0,nrem"]


def _bench_module(name):
    if not (ADAPTERS / f"{name}.py").is_file():
        pytest.skip(f"py/bench/adapters/{name}.py is not in this checkout")
    sys.path.insert(0, str(ADAPTERS))
    try:
        return __import__(name)
    finally:
        sys.path.remove(str(ADAPTERS))


def test_steps_grid_is_steps_plain_on_grid():
    steps_plain = _bench_module("steps_plain")
    rng = np.random.default_rng(1)
    t = np.cumsum(rng.uniform(0.005, 0.015, 3000))
    xyz = rng.normal(size=(3000, 3)).astype(np.float32).astype(np.float64)
    a, b = measures.steps_grid(t, xyz), steps_plain.on_grid(t, xyz)
    assert np.array_equal(a[0], b[0]) and np.array_equal(a[1], b[1])
