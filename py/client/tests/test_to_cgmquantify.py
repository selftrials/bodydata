"""bodydata.to.cgmquantify on a synthetic record: cgmquantify computes its summary and metrics from the frame."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from conftest import write_record
from selftrials_core import schema

import bodydata
from bodydata.to import cgmquantify

cgm = pytest.importorskip("cgmquantify")


def mirrored(tables: dict[str, pa.Table]) -> dict[str, pa.Table]:
    """Apple Health's copy of every Dexcom reading, two seconds later and rounded down, as its export carries it."""
    sample = tables["sample"]
    dexcom = sample.filter(pa.compute.equal(sample["type"], "glucose")).to_pylist()
    copy = schema.table("sample", [r | {"source": "apple", "t": r["t"] + timedelta(seconds=2), "value": r["value"] - 1}
                                   for r in dexcom])
    return tables | {"sample": pa.concat_tables([sample, copy.cast(schema.SHAPES["sample"])])}


def test_cgmquantify_summarises_the_frame(record_zip: Path):
    record = bodydata.open(record_zip)
    df = cgmquantify.frame(record)
    raw = record.samples("glucose")
    assert list(df.columns) == ["Time", "Glucose", "Day"] and len(df) == len(raw)
    assert df.index.equals(pd.RangeIndex(len(df))) and df["Time"].dt.tz is None and df["Time"].is_monotonic_increasing
    first = raw["t"].iloc[0] + pd.Timedelta(minutes=int(raw["tz_offset_min"].iloc[0]))
    assert df["Time"].iloc[0] == first.tz_localize(None) and df["Day"].iloc[0] == first.date()

    mean, median, low, high, q1, q3 = cgm.summary(df)
    values = raw["value"].to_numpy()
    assert (mean, median, low, high) == pytest.approx((values.mean(), np.median(values), values.min(), values.max()))
    assert q1 == pytest.approx(np.percentile(values, 25)) and q3 == pytest.approx(np.percentile(values, 75))
    assert cgm.GMI(df) == pytest.approx(3.31 + 0.02392 * values.mean())
    for metric in (cgm.interdaycv, cgm.TIR, cgm.MAGE, cgm.J_index, cgm.ADRR, cgm.MODD, cgm.eA1c):
        assert np.isfinite(metric(df.copy())), metric.__name__


def test_a_mirrored_sensor_counts_once(tmp_path: Path, tables):
    record = bodydata.open(write_record(tmp_path / "r.zip", mirrored(tables)))
    dexcom = record.samples("glucose").query("source == 'dexcom'")
    by_default = cgmquantify.frame(record)
    assert len(by_default) == len(dexcom)
    assert (by_default["Glucose"].to_numpy() == dexcom["value"].to_numpy() - 1).all()
    assert (cgmquantify.frame(record, order={"glucose": ["dexcom"]})["Glucose"].to_numpy() == dexcom["value"]).all()


def test_a_record_without_glucose_says_so(tmp_path: Path, tables):
    sample = tables["sample"].filter(pa.compute.not_equal(tables["sample"]["type"], "glucose"))
    record = bodydata.open(write_record(tmp_path / "r.zip", tables | {"sample": sample}))
    with pytest.raises(ValueError, match="no glucose readings"):
        cgmquantify.frame(record)
    with pytest.raises(ValueError, match="no glucose readings from libre"):
        cgmquantify.frame(bodydata.open(write_record(tmp_path / "s.zip", tables)), source="libre")
