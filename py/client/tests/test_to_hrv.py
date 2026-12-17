"""The heart-rate-variability adapters, each run through its real library on a record carrying beat intervals.

Run with the libraries installed: uv run --group hrv pytest tests/test_to_hrv.py
"""

from __future__ import annotations

import importlib.util
import warnings
from datetime import datetime, timedelta, timezone

import numpy as np
import pyarrow as pa
import pytest
from conftest import write_record

import bodydata
from bodydata.spec import arrow_schema
from bodydata.to import _beats, heartpy, hrvanalysis, neurokit2, pyhrv, systole

START = datetime(2026, 11, 3, 6, 0, tzinfo=timezone.utc)


def _reading(rng, at: datetime, n: int, source: str, lost: int | None = None) -> tuple[list[dict], np.ndarray]:
    """n intervals from `at`, rounded to 10 ms as Apple's beat times are, with one lost beat's interval left out."""
    rr = np.round(rng.normal(950, 45, n), -1)
    ends = at + np.cumsum(rr) * timedelta(milliseconds=1)
    rows = [{"t": t, "tz_offset_min": -300, "type": "hr.beat_interval", "value": float(v), "unit": "ms", "source": source,
             "device": "Apple Watch (Watch7,4), software 11.1"} for i, (t, v) in enumerate(zip(ends, rr)) if i != lost]
    return rows, np.delete(rr, lost) if lost is not None else rr


@pytest.fixture(scope="module")
def record(tmp_path_factory):
    rng = np.random.default_rng(11)
    first, rr1 = _reading(rng, START, 62, "apple.apple_watch", lost=20)
    second, rr2 = _reading(rng, START + timedelta(hours=2), 58, "apple.apple_watch")
    polar, rr3 = _reading(rng, START + timedelta(minutes=30), 70, "polar")
    hr = {"t": START, "tz_offset_min": -300, "type": "hr", "value": 61.0, "unit": "bpm", "source": "apple.apple_watch", "device": None}
    table = pa.Table.from_pylist([hr, *first, *second, *polar], schema=arrow_schema("sample"))
    path = write_record(tmp_path_factory.mktemp("hrv") / "record.zip", {"sample": table}, spec_version="1.1.0")
    with bodydata.open(path) as r:
        r.validate()
        yield r, [rr1, rr3, rr2]


def test_readings_split_on_silence_and_source_never_across_them(record):
    r, expected = record
    found = _beats.readings(r)
    assert [(first.to_pydatetime(), src) for first, src, _ in found] == [
        (START, "apple.apple_watch"), (START + timedelta(minutes=30), "polar"), (START + timedelta(hours=2), "apple.apple_watch")]
    for (_, _, rows), rr in zip(found, expected):
        assert rows["value"].tolist() == rr.tolist()
    assert len(_beats.readings(r, source="polar")) == 1


def test_a_reader_built_for_1_0_reads_beat_intervals_from_a_1_1_record(record, monkeypatch, tmp_path):
    r, expected = record
    monkeypatch.setattr(bodydata, "SPEC_VERSION", "1.0.0")
    path = write_record(tmp_path / "r.zip", {"sample": pa.Table.from_pandas(r.samples(), preserve_index=False).cast(arrow_schema("sample"))}, spec_version="1.1.0")
    with bodydata.open(path) as older:
        older.validate()
        assert older.samples("hr.beat_interval")["value"].sum() == pytest.approx(sum(rr.sum() for rr in expected))


def test_a_record_without_beats_says_what_it_has(record):
    pytest.importorskip("heartpy")
    r, _ = record
    with pytest.raises(ValueError, match="no 'hr.beat_interval' samples from garmin. Its sample types: hr, hr.beat_interval"):
        heartpy.windows(r, source="garmin")


def test_a_missing_library_names_its_extra(monkeypatch, record):
    r, _ = record
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pyhrv" else real(name, *a))
    with pytest.raises(ImportError, match=r'pip install "bodydata\[pyhrv\]"'):
        pyhrv.windows(r)


def test_neurokit2_gets_rri_with_times_that_keep_the_lost_beat(record):
    nk = pytest.importorskip("neurokit2")
    r, expected = record
    ws = neurokit2.windows(r)
    first = ws[0].data
    assert set(first) == {"RRI", "RRI_Time"} and first["RRI"].dtype == first["RRI_Time"].dtype == np.float64
    assert first["RRI_Time"][0] * 1000 == pytest.approx(first["RRI"][0])
    unexplained = np.diff(first["RRI_Time"]) * 1000 - first["RRI"][1:]
    assert np.flatnonzero(np.abs(unexplained) > 1e-6).tolist() == [19] and unexplained[19] > 700
    for w, rr in zip(ws, expected):
        hrv = nk.hrv_time(w.data)
        assert hrv["HRV_SDNN"].iloc[0] == pytest.approx(np.std(rr, ddof=1))
        assert hrv["HRV_MeanNN"].iloc[0] == pytest.approx(rr.mean())


def test_heartpy_gets_an_ms_tachogram_per_reading(record):
    hp = pytest.importorskip("heartpy")
    r, expected = record
    for w, rr in zip(heartpy.windows(r), expected):
        assert w.data.dtype == np.float64
        _, measures = hp.process_rr(w.data, measures={}, working_data={})
        assert measures["sdnn"] == pytest.approx(np.std(rr))
        assert measures["bpm"] == pytest.approx(60_000 / rr.mean())


def test_hrvanalysis_gets_a_list_of_ms_to_clean_then_measure(record):
    ha = pytest.importorskip("hrvanalysis")
    r, expected = record
    for w, rr in zip(hrvanalysis.windows(r), expected):
        assert type(w.data) is list and all(type(v) is float for v in w.data)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            nn = ha.get_nn_intervals(w.data, verbose=False)
        assert ha.get_time_domain_features(w.data)["sdnn"] == pytest.approx(np.std(rr, ddof=1))
        assert len(nn) == len(rr)


def test_pyhrv_gets_nni_in_ms(record):
    td = pytest.importorskip("pyhrv.time_domain")
    r, expected = record
    for w, rr in zip(pyhrv.windows(r, source="apple.apple_watch"), [expected[0], expected[2]]):
        assert td.sdnn(nni=w.data)["sdnn"] == pytest.approx(np.std(rr, ddof=1))
        assert td.nni_parameters(nni=w.data)["nni_mean"] == pytest.approx(rr.mean())


def test_systole_gets_rr_ms_to_correct_then_measure(record):
    pytest.importorskip("systole")
    from systole.correction import correct_rr
    from systole.hrv import time_domain

    r, expected = record
    for w, rr in zip(systole.windows(r), expected):
        assert w.data.dtype == np.float64
        stats = time_domain(w.data).set_index("Metric")["Values"]
        assert stats["SDNN"] == pytest.approx(np.std(rr, ddof=1), abs=1e-6)
        assert stats["MeanRR"] == pytest.approx(rr.mean(), abs=1e-6)
        clean, found = correct_rr(w.data, verbose=False)
        assert len(found) == 5 and len(clean) == len(rr) - found[1] + found[0]
