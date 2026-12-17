"""Beat-to-beat intervals as hrv-analysis's RR-interval list, one per reading.

    from hrvanalysis import get_nn_intervals, get_time_domain_features
    from bodydata.to import hrvanalysis
    features = [get_time_domain_features(get_nn_intervals(w.data)) for w in hrvanalysis.windows(record)]

hrv-analysis 1.0.6 (imported as `hrvanalysis`) works on lists of milliseconds: its preprocessing functions
(`remove_outliers`, `remove_ectopic_beats`, `get_nn_intervals`) take `rr_intervals: List[float]`, with plausible
intervals bounded by `low_rri=300` and `high_rri=2000`, and its feature functions (`get_time_domain_features`,
`get_frequency_domain_features`...) take the `nn_intervals: List[float]` that preprocessing returns
(hrvanalysis/preprocessing.py and extract_features.py at 1.0.6; https://aura-healthcare.github.io/hrv-analysis/). So
each window holds the raw RR intervals, to clean as its README shows before extracting features.
"""

from __future__ import annotations

import sys

import pandas as pd

from ._beats import WINDOW_GAP, Window, require
from ._beats import windows as _windows

__all__ = ["windows", "Window"]


def windows(record, *, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[Window]:
    """One Window per reading, with `data` the reading's intervals in ms as a list of Python floats, in beat order.

    hrv-analysis needs Python 3.11 or later; a beat the device lost leaves its interval out of the list.
    """
    if sys.version_info < (3, 11):
        raise ImportError("hrv-analysis 1.0.6 and later need Python 3.11 or later; this is Python "
                          f"{sys.version_info.major}.{sys.version_info.minor}, so the hrvanalysis extra installs nothing here.")
    require("hrvanalysis", "hrvanalysis")

    def rr(rows: pd.DataFrame, first: pd.Timestamp) -> list[float]:
        return [float(v) for v in rows["value"]]

    return _windows(record, rr, source, gap)
