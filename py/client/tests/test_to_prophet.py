"""bodydata.to.prophet on a synthetic record: Prophet fits and forecasts its frame, and the source order picks days."""

from __future__ import annotations

import math
from pathlib import Path

import pyarrow as pa
import pytest
from conftest import write_record
from selftrials_core import schema

import bodydata
from bodydata.to import _sources, prophet

Prophet = pytest.importorskip("prophet").Prophet


def _with_oura(tables: dict[str, pa.Table], days: int) -> dict[str, pa.Table]:
    """An Oura ring reporting resting heart rate 10 bpm above the watch's on the first `days` days."""
    apple = tables["daily"].filter(pa.compute.equal(tables["daily"]["type"], "hr.resting")).to_pylist()[:days]
    oura = schema.table("daily", [r | {"source": "oura", "value": r["value"] + 10} for r in apple])
    return tables | {"daily": pa.concat_tables([tables["daily"], oura.cast(schema.SHAPES["daily"])])}


def test_prophet_fits_and_forecasts(record_zip: Path):
    df = prophet.frame(bodydata.open(record_zip), "hr.resting")
    assert list(df.columns) == ["ds", "y"] and len(df) == 29
    assert df["ds"].dt.tz is None and df["ds"].is_monotonic_increasing and df["y"].dtype == "float64"
    m = Prophet(daily_seasonality=False, yearly_seasonality=False).fit(df)
    forecast = m.predict(m.make_future_dataframe(periods=7))
    assert len(forecast) == 36 and all(math.isfinite(v) for v in forecast["yhat"])


def test_each_day_takes_the_first_source_in_order(tmp_path: Path, tables):
    record = bodydata.open(write_record(tmp_path / "r.zip", _with_oura(tables, 5)))
    watch = prophet.frame(record, "hr.resting", source="apple")
    default = prophet.frame(record, "hr.resting")
    assert len(default) == 29
    assert (default["y"][:5] == watch["y"][:5] + 10).all() and (default["y"][5:] == watch["y"][5:]).all()
    assert prophet.frame(record, "hr.resting", order={"hr.resting": ["apple"]}).equals(watch)
    assert len(prophet.frame(record, "hr.resting", source="oura")) == 5


def test_a_missing_type_names_what_the_record_has(record_zip: Path):
    with pytest.raises(ValueError, match="no daily 'readiness.oura'.*hr.resting"):
        prophet.frame(bodydata.open(record_zip), "readiness.oura")


def test_a_missing_library_names_the_extra(record_zip: Path, monkeypatch):
    monkeypatch.setattr(_sources.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ImportError, match=r'bodydata\[prophet\]'):
        prophet.frame(bodydata.open(record_zip), "hr.resting")

