"""Beat-to-beat intervals as pyhrv's NN-interval series, one per reading.

    import pyhrv.time_domain as td
    from bodydata.to import pyhrv
    sdnn = [td.sdnn(nni=w.data)["sdnn"] for w in pyhrv.windows(record)]

pyhrv 0.5.0's functions (`pyhrv.hrv`, `time_domain.sdnn`, `time_domain.rmssd`, `frequency_domain.welch_psd`...) take
`nni`, documented as "NN intervals in [ms] or [s]", or `rpeaks`; `nni` wins when both are given. Its
`utils.check_input` and `nn_format` turn the series into a numpy array and convert seconds to milliseconds by
magnitude (pyhrv/time_domain.py and utils.py at 0.5.0; https://pyhrv.readthedocs.io/en/latest/_pages/api/utils.html).
Each window gives `nni` in milliseconds, so nothing is guessed. pyhrv imports biosppy, whose 2.2.4 release imports
peakutils without declaring it, so the `pyhrv` extra installs peakutils too.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ._beats import WINDOW_GAP, Window, require
from ._beats import windows as _windows

__all__ = ["windows", "Window"]


def windows(record, *, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[Window]:
    """One Window per reading, with `data` the reading's intervals in ms as a float64 numpy array, for `nni=`.

    A beat the device lost leaves its interval out; pyhrv's series has no times, so the neighbours close up around it.
    """
    require("pyhrv", "pyhrv")

    def nni(rows: pd.DataFrame, first: pd.Timestamp) -> np.ndarray:
        return rows["value"].to_numpy(dtype="float64")

    return _windows(record, nni, source, gap)
