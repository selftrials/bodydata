"""Beat-to-beat intervals as Systole's RR-interval series, one per reading.

    from systole.correction import correct_rr
    from systole.hrv import time_domain
    from bodydata.to import systole
    hrv = [time_domain(correct_rr(w.data, verbose=False)[0]) for w in systole.windows(record)]

Systole 0.3.5 (installed as `systole-core`, imported as `systole`) takes "R-R interval time-series, peaks or peaks index
vectors. The default expected vector is R-R intervals in milliseconds" in `systole.hrv.time_domain`,
`frequency_domain` and `nonlinear_domain`, whose `input_type` defaults to `"rr_ms"`; `systole.correction.correct_rr`
takes "RR intervals (expressed in seconds or miliseconds)" with the same default, and returns the corrected series
with the counts of missed, extra, ectopic, short and long intervals it found, by Lipponen and Tarvainen's method
(systole/hrv.py and correction.py at v0.3.5). Its RR-correction example (docs/source/examples/Artefacts/
plot_RRCorrection.py) calls `correct_rr` and then the HRV functions on what it returns, so each window holds the raw
intervals.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ._beats import WINDOW_GAP, Window, require
from ._beats import windows as _windows

__all__ = ["windows", "Window"]


def windows(record, *, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[Window]:
    """One Window per reading, with `data` the reading's intervals in ms as a float64 numpy array, for `input_type="rr_ms"`.

    A beat the device lost leaves its interval out; Systole's series has no times, so the neighbours close up around it.
    """
    require("systole", "systole")

    def rr(rows: pd.DataFrame, first: pd.Timestamp) -> np.ndarray:
        return rows["value"].to_numpy(dtype="float64")

    return _windows(record, rr, source, gap)
