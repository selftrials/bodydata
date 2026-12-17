"""A daily type as Prophet's input frame.

    from prophet import Prophet
    from bodydata.to import prophet
    m = Prophet().fit(prophet.frame(record, "hr.resting"))
    forecast = m.predict(m.make_future_dataframe(periods=30))

Prophet 1.6.0's quick start (https://facebook.github.io/prophet/docs/quick_start.html, docs/_docs/quick_start.md at
tag v1.6.0) says its input "is always a dataframe with two columns: `ds` and `y`", `ds` a date or timestamp and `y`
numeric; `Prophet.fit` refuses a `ds` with a timezone. A record's daily date is already the wearer's local calendar
date, so `ds` is that date at midnight with no zone, and `y` is the value in the type's canonical unit.
"""

from __future__ import annotations

import pandas as pd

from ._sources import SourceOrder, ranked, require

__all__ = ["frame"]


def frame(record, type: str, *, source: str | None = None, order: SourceOrder | None = None) -> pd.DataFrame:
    """`ds`, `y` for one daily type, such as `hr.resting` or `sleep.duration`, one row a day in date order.

    When two sources report the type on one day, the day takes the value of the one that ranks first in the source
    order the site uses: `order` (type -> the vendors put first, as set on the site), then the default order in
    schema/types.yaml. `source="oura"` takes only that source's values. A vendor's own score, such as
    `readiness.oura`, is its own type and never stands in for another vendor's.
    """
    require("prophet", 'pip install "bodydata[prophet]"')
    daily = record.daily(type)
    if source is not None:
        daily = daily[daily["source"] == source]
    if daily.empty:
        whose = f" from {source}" if source is not None else ""
        raise ValueError(f"The record has no daily '{type}'{whose}. Its daily types: {', '.join(record.types('daily'))}")
    place = daily["source"].map(ranked(daily["source"], type, order))
    daily = daily.assign(_place=place).sort_values(["date", "_place"]).drop_duplicates("date")
    return pd.DataFrame({"ds": pd.to_datetime(daily["date"]), "y": daily["value"].astype("float64")}).reset_index(drop=True)
