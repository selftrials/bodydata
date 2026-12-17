"""Beat-to-beat intervals as HeartPy's peak-peak interval list, one per reading.

    import heartpy as hp
    from bodydata.to import heartpy
    measures = [hp.process_rr(w.data, measures={}, working_data={})[1] for w in heartpy.windows(record)]

HeartPy 1.2.7's `process_rr(rr_list, ...)` "takes and processes a list of peak-peak intervals (tachogram)" and
documents `rr_list` as a "1d array or list containing peak-peak intervals (in ms)", adding "This method assumes ms-based
tachogram" (heartpy/heartpy.py at 1.2.7; https://python-heart-rate-analysis-toolkit.readthedocs.io/en/latest/
heartpy.heartpy.html#heartpy.heartpy.process_rr). Its `measures` and `working_data` default to one shared dict, so
calls that leave them out overwrite one another's results: pass fresh ones, as above. HeartPy's `sdnn` is the
population standard deviation (numpy's default), where the other three libraries divide by n - 1.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ._beats import WINDOW_GAP, Window, require
from ._beats import windows as _windows

__all__ = ["windows", "Window"]


def windows(record, *, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[Window]:
    """One Window per reading, with `data` the reading's intervals in ms as a float64 numpy array, in beat order.

    A beat the device lost leaves its interval out; HeartPy's list has no times, so the neighbours close up around it.
    """
    require("heartpy", "heartpy")

    def rr(rows: pd.DataFrame, first: pd.Timestamp) -> np.ndarray:
        return rows["value"].to_numpy(dtype="float64")

    return _windows(record, rr, source, gap)
