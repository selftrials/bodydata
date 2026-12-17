"""Steps as a one-minute recording, and pyActigraphy's rest-activity measures on it."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from conftest import write_record

import bodydata
from bodydata.to import pyactigraphy


def test_minutes_hold_every_step_in_local_time(adapter_zip: Path, adapter_record_tables):
    record = bodydata.open(adapter_zip)
    minutes = pyactigraphy.frame(record)
    steps = record.intervals("steps")
    assert minutes.index.freq == pd.Timedelta("60s")
    assert minutes["Activity"].sum() == pytest.approx(steps["value"].sum())
    assert minutes.index[0] == pd.Timestamp("2026-10-14 00:00")
    assert len(minutes) == 14 * 1440
    first = steps.sort_values("start").iloc[0]
    local = first["start"].tz_convert(None) - pd.Timedelta(minutes=300)
    assert local == pd.Timestamp("2026-10-14 07:00:30")
    assert minutes.loc["2026-10-14 07:00":"2026-10-14 07:04", "Activity"].sum() == pytest.approx(first["value"])
    assert minutes.loc["2026-10-14 07:00", "Activity"] == pytest.approx(first["value"] / 8)


def test_a_missing_day_is_a_gap_and_still_minutes_are_zero(adapter_zip: Path):
    minutes = pyactigraphy.frame(bodydata.open(adapter_zip))
    gap = minutes.loc["2026-10-23"]
    assert gap["Activity"].isna().all() and (gap["Non-wear"] == 1).all()
    night = minutes.loc["2026-10-14 01:00":"2026-10-14 05:00"]
    assert (night["Activity"] == 0).all() and (night["Non-wear"] == 0).all()
    assert minutes["Non-wear"].sum() == 1440


def test_between_gap_leaves_only_counted_minutes(adapter_zip: Path):
    minutes = pyactigraphy.frame(bodydata.open(adapter_zip), between="gap")
    assert minutes.loc["2026-10-14 01:00":"2026-10-14 05:00", "Activity"].isna().all()
    assert minutes["Activity"].notna().sum() > 0
    with pytest.raises(ValueError, match="between"):
        pyactigraphy.frame(bodydata.open(adapter_zip), between="fill")  # type: ignore[arg-type]


def test_two_sources_must_be_chosen_between(tmp_path: Path, adapter_record_tables):
    intervals = adapter_record_tables["interval"]
    steps = intervals.filter(pa.compute.equal(intervals["type"], "steps"))
    garmin = steps.set_column(steps.schema.get_field_index("source"), "source", pa.array(["garmin"] * steps.num_rows)).cast(steps.schema)
    tables = adapter_record_tables | {"interval": pa.concat_tables([intervals, garmin])}
    record = bodydata.open(write_record(tmp_path / "two.zip", tables))
    with pytest.raises(ValueError, match=r"apple \(\d+ intervals\), garmin"):
        pyactigraphy.frame(record)
    assert pyactigraphy.frame(record, source="garmin")["Activity"].sum() == pytest.approx(steps["value"].to_numpy().sum())


def test_pyactigraphy_measures_rest_and_activity(adapter_zip: Path):
    pytest.importorskip("pyActigraphy")
    raw = pyactigraphy.raw(bodydata.open(adapter_zip))
    assert raw.format == "Pandas" and raw.uuid == "apple" and raw.name == "maya"
    assert raw.mask_inactivity and raw.mask.loc["2026-10-23"].eq(0).all()
    assert raw.data.loc["2026-10-23"].isna().all()
    hourly = raw.resampled_data("1h")
    assert hourly.loc["2026-10-23"].isna().all() and hourly.notna().sum() == 13 * 24
    measures = {"IS": raw.IS(binarize=False), "IV": raw.IV(binarize=False), "RA": raw.RA(binarize=False)}
    assert all(np.isfinite(v) for v in measures.values()), measures
    assert 0.8 < measures["IS"] <= 1, measures
    assert 0 < measures["IV"] < 0.5, measures
    assert 0.9 < measures["RA"] <= 1, measures


def test_masking_changes_what_pyactigraphy_sees(adapter_zip: Path):
    pytest.importorskip("pyActigraphy")
    raw = pyactigraphy.raw(bodydata.open(adapter_zip))
    masked = raw.IS(binarize=False)
    raw.mask_inactivity = False
    assert raw.IS(binarize=False) != pytest.approx(masked)


def test_a_missing_pyactigraphy_names_the_extra(adapter_zip: Path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyActigraphy", None)
    monkeypatch.setitem(sys.modules, "pyActigraphy.io", None)
    with pytest.raises(ImportError, match=r'pip install "bodydata\[pyactigraphy\]"'):
        pyactigraphy.raw(bodydata.open(adapter_zip))
