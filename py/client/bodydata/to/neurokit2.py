"""Beat-to-beat intervals as NeuroKit2's interval input, one per reading.

    import neurokit2 as nk
    from bodydata.to import neurokit2
    hrv = [nk.hrv_time(w.data) for w in neurokit2.windows(record)]

NeuroKit2 0.3.0's `hrv_time`, `hrv_frequency`, `hrv_nonlinear` and `hrv` document `peaks` as R-peak indices, or "a
dict containing the keys `RRI` and `RRI_Time` to directly pass the R-R intervals and their timestamps"
(neurokit2/hrv/hrv_time.py and hrv.py at v0.3.0; https://neuropsychology.github.io/NeuroKit/functions/hrv.html).
Its `intervals_sanitize` (neurokit2/hrv/intervals_utils.py) takes `RRI` "in milliseconds" and `RRI_Time` as the
"timestamps corresponding to intervals, in seconds"; left out, it would rebuild them as the running sum of the
intervals, so a lost beat would shift every later time. Here `RRI_Time` is each interval's later beat, in seconds from
the reading's first beat, which keeps a lost beat where it was and lets NeuroKit2 see the gap.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ._beats import WINDOW_GAP, Window, require
from ._beats import windows as _windows

__all__ = ["windows", "Window"]


def windows(record, *, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[Window]:
    """One Window per reading, with `data` = {"RRI": ms, "RRI_Time": seconds}, both float64 numpy arrays.

    `source="apple.apple_watch"` keeps one device; a reading ends where its source falls silent for longer than `gap`.
    """
    require("neurokit2", "neurokit2")

    def rri(rows: pd.DataFrame, first: pd.Timestamp) -> dict[str, np.ndarray]:
        times = (rows["t"] - first).dt.total_seconds().to_numpy(dtype="float64")
        return {"RRI": rows["value"].to_numpy(dtype="float64"), "RRI_Time": times}

    return _windows(record, rri, source, gap)
