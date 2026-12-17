"""Step counts as a one-minute activity recording for pyActigraphy, with the gaps masked rather than filled.

pyActigraphy 1.2.3 (https://github.com/ghammad/pyActigraphy, tag v1.2.3, 2026-10-09) reads a device it has no reader
for through `pyActigraphy.io.BaseRaw`, built from a pandas Series with a fixed-frequency index, as its tutorial "How
to read data from DataFrames" shows (docs/source/pyActigraphy-Pandas.ipynb). Invalid stretches go in `raw.mask`
(1 keeps an epoch, 0 drops it) and apply once `raw.mask_inactivity` is true (docs/source/pyActigraphy-Masking.ipynb);
masked hours are then left out of IS, IV and RA.

    from bodydata.to import pyactigraphy
    raw = pyactigraphy.raw(record)                    # pip install "bodydata[pyactigraphy]"
    raw.IS(), raw.IV(), raw.RA()

`frame(record)` gives the same minutes as the tutorial's DataFrame (`Activity`, `Non-wear`) with pandas alone.
pyActigraphy 1.2.2, the newest on PyPI, depends on `accelerometer`, which pins scikit-learn 1.0.1 and has no wheel
for recent Pythons; 1.2.3 drops it: pip install "pyActigraphy @ git+https://github.com/ghammad/pyActigraphy@v1.2.3".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from bodydata import Record

EPOCH = pd.Timedelta("60s")


def frame(record: Record, source: str | None = None, between: Literal["zero", "gap"] = "zero") -> pd.DataFrame:
    """Steps per local minute (`Activity`) and `Non-wear` (1 where the record has nothing), on a 60 s index.

    A step counter writes nothing while you are still, so by default (`between="zero"`) the minutes between `steps`
    intervals on a local day that has any count as 0; a day with none is a gap. `between="gap"` makes every minute
    outside an interval a gap. Gaps are NaN in `Activity`, never filled. Each interval's steps are spread evenly over
    the minutes it covers, in the wearer's local time.
    """
    if between not in ("zero", "gap"):
        raise ValueError(f'between must be "zero" or "gap", got {between!r}')
    steps = _steps(record, source)
    if steps.empty:
        index = pd.DatetimeIndex([], freq=EPOCH, name="time")
        return pd.DataFrame({"Activity": pd.Series(dtype="float64"), "Non-wear": pd.Series(dtype="float64")}, index=index)
    offset = pd.to_timedelta(steps["tz_offset_min"].astype("int64"), unit="min")
    start = steps["start"].dt.tz_convert("UTC").dt.tz_localize(None) + offset
    end = steps["end"].dt.tz_convert("UTC").dt.tz_localize(None) + offset
    first, last = start.min().floor("D"), end.max().floor("D") + pd.Timedelta(days=1)
    index = pd.date_range(first, last, freq=EPOCH, inclusive="left", name="time")
    activity = np.zeros(len(index))
    touched = np.zeros(len(index), dtype=bool)
    s = ((start - first) / EPOCH).to_numpy(dtype="float64")
    e = ((end - first) / EPOCH).to_numpy(dtype="float64")
    values = steps["value"].fillna(0).to_numpy(dtype="float64")
    for a, b, v in zip(s, e, values):
        lo = int(np.floor(a))
        if b <= a:
            activity[lo] += v
            touched[lo] = True
            continue
        hi = int(np.ceil(b))
        bins = np.arange(lo, hi)
        overlap = np.minimum(bins + 1, b) - np.maximum(bins, a)
        activity[lo:hi] += v * overlap / (b - a)
        touched[lo:hi] = True
    if between == "zero":
        days = (index - first).days.to_numpy()
        recorded_days = np.unique(days[touched])
        valid = np.isin(days, recorded_days)
    else:
        valid = touched
    return pd.DataFrame({"Activity": np.where(valid, activity, np.nan), "Non-wear": (~valid).astype("float64")},
                        index=index)


def raw(record: Record, source: str | None = None, between: Literal["zero", "gap"] = "zero",
        name: str | None = None):
    """A `pyActigraphy.io.BaseRaw` of `frame(record, source, between)`, with gaps in its mask and the mask applied."""
    try:
        from pyActigraphy.io import BaseRaw
    except ImportError:
        raise ImportError('bodydata.to.pyactigraphy.raw needs pyActigraphy: pip install "bodydata[pyactigraphy]"') from None
    data = frame(record, source, between)
    if data.empty:
        raise ValueError("The record has no steps intervals to make an activity recording from.")
    recording = BaseRaw(
        name=name or record.manifest.get("handle", "selftrials"),
        uuid=source or _steps(record, None)["source"].iloc[0],
        format="Pandas",
        axial_mode=None,
        start_time=data.index[0],
        period=data.index[-1] - data.index[0],
        frequency=data.index.freq,
        data=data["Activity"],
        light=None,
    )
    recording.mask = 1 - data["Non-wear"]
    recording.mask_inactivity = True
    return recording


def _steps(record: Record, source: str | None) -> pd.DataFrame:
    steps = record.intervals("steps")
    if source is not None:
        return steps[steps["source"] == source]
    counts = steps["source"].value_counts()
    if len(counts) > 1:
        listed = ", ".join(f"{s} ({n} intervals)" for s, n in counts.items())
        raise ValueError(f"The record has steps from several sources, which would count steps twice: {listed}. "
                         "Pass source= to pick one.")
    return steps
