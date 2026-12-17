"""Glucose readings as a CSV in iglu's layout, for R.

    from bodydata.to import iglu
    iglu.write_csv(record, "glucose.csv")
    # then in R: library(iglu); all_metrics(read.csv("glucose.csv"), tz = "UTC")

iglu 4.2.2 (https://irinagain.github.io/iglu/, the `data` argument of every metric, and its "iglu" vignette) takes a
data frame with columns `id` (the subject), `time` (date and time of each reading) and `gl` (glucose in mg/dL). Its
check_data_time (R/utils.R) parses a text `time` as `%Y-%m-%d %H:%M:%S` in the zone `tz`. `time` here is the
wearer's wall-clock time with no zone, as a CGM's own export writes it; `tz = "UTC"` makes R take those clock times
as written, so a reading in a daylight-saving gap of R's own zone cannot fail to parse.
"""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd

from ._sources import SourceOrder, glucose

__all__ = ["frame", "write_csv"]


def frame(record, *, id: str | None = None, source: str | None = None, order: SourceOrder | None = None) -> pd.DataFrame:
    """`id`, `time`, `gl` from the record's glucose samples, in time order. `id` defaults to the record's handle.

    One source a day, picked by the site's source order (see bodydata.to.prophet.frame for `source` and `order`),
    and one reading an instant, so a sensor that Apple Health also copied is not counted twice.
    """
    g = glucose(record, source, order)
    subject = id if id is not None else str(record.manifest.get("handle") or "record")
    return pd.DataFrame({"id": subject, "time": g["local"].dt.strftime("%Y-%m-%d %H:%M:%S"), "gl": g["value"]})


def write_csv(record, path: str | os.PathLike, *, id: str | None = None, source: str | None = None,
              order: SourceOrder | None = None) -> Path:
    """Write `frame(record)` to `path` as a CSV with a header row and no index; returns the path."""
    path = Path(path)
    frame(record, id=id, source=source, order=order).to_csv(path, index=False)
    return path
