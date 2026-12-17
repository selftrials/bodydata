"""Glucose readings as cgmquantify's input frame.

    import cgmquantify as cgm
    from bodydata.to import cgmquantify
    df = cgmquantify.frame(record)
    mean, median, low, high, q1, q3 = cgm.summary(df)

cgmquantify's User Guide (https://github.com/brinnaebent/cgmquantify/wiki/User-Guide) asks for "a pandas dataframe
with 3 columns": `Time` (datetime), `Glucose` (mg/dL) and `Day` (date), laid out as its `importdexcom` returns them
in 0.5.2 (cgmquantify/__init__.py at commit 96815f4): a fresh integer index, `Time` tz-naive in the wearer's local
time, `Day` its date. Every release on PyPI (0.1 to 0.5) fails to build, so install 0.5.2 from GitHub.

Its time-in-range functions take `sr`, the minutes between readings, defaulting to Dexcom's 5; pass `sr=15` for a
FreeStyle Libre's history.
"""

from __future__ import annotations

import pandas as pd

from ._sources import SourceOrder, glucose, require

__all__ = ["frame", "INSTALL"]

INSTALL = 'pip install "cgmquantify @ git+https://github.com/brinnaebent/cgmquantify@96815f4d5fa6c6cf664bf73b64eaab4cfa1a071e"'


def frame(record, *, source: str | None = None, order: SourceOrder | None = None) -> pd.DataFrame:
    """`Time`, `Glucose`, `Day` from the record's glucose samples, in time order.

    One source a day, picked by the site's source order (see bodydata.to.prophet.frame for `source` and `order`),
    and one reading an instant, so a sensor that Apple Health also copied is not counted twice.
    """
    require("cgmquantify", INSTALL)
    g = glucose(record, source, order)
    return pd.DataFrame({"Time": g["local"], "Glucose": g["value"].astype("float64"), "Day": g["local"].dt.date})
