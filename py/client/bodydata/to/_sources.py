"""What the daily and glucose adapters share: which source counts when two report the same thing, and the check that
an adapter's library is installed.

The order is the site's own, held equal to it by tests/golden_sources.json, which the site's tests write: the vendors a
person put first for a type, in their order, then every other vendor in `sources` from schema/types.yaml, an unlisted
vendor last, and two streams of one vendor by name. A download does not carry a person's own order, so pass it as
`order={"glucose": ["dexcom"]}` to match what they set on the site.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterable, Mapping, Sequence

import pandas as pd

SourceOrder = Mapping[str, Sequence[str]]

# tests/test_spec.py holds this equal to `sources` in schema/types.yaml.
DEFAULT_ORDER: tuple[str, ...] = (
    "oura", "whoop", "garmin", "polar", "fitbit", "apple", "withings", "dexcom", "nightscout", "libre", "lingo", "bodyspec", "inbody",
    "omron", "openscale", "cronometer", "macrofactor", "hevy", "peloton", "activity_files", "manual",
)


def require(module: str, install: str) -> None:
    """Raise ImportError saying how to install `module` when it is missing, without importing it."""
    if importlib.util.find_spec(module) is None:
        raise ImportError(f"This adapter hands data to {module}, which is not installed. Install it with: {install}")


def ranked(sources: Iterable[str], type_: str, order: SourceOrder | None = None) -> dict[str, int]:
    """source -> its place for `type_`, 0 first."""
    listed = list((order or {}).get(type_, ()))

    def rank(source: str) -> tuple[int, str]:
        vendor = source.split(".", 1)[0]
        if vendor in listed:
            return listed.index(vendor), source
        base = DEFAULT_ORDER.index(vendor) if vendor in DEFAULT_ORDER else len(DEFAULT_ORDER)
        return len(listed) + base, source

    return {s: i for i, s in enumerate(sorted(set(sources), key=rank))}


def glucose(record, source: str | None = None, order: SourceOrder | None = None) -> pd.DataFrame:
    """The record's glucose samples, one source per local day and one reading per instant, sorted by time, with
    `local`: the wearer's wall-clock time, tz-naive. A sensor mirrored into Apple Health would otherwise count twice."""
    g = record.samples("glucose")
    if source is not None:
        g = g[g["source"] == source]
    if g.empty:
        held = sorted(set(record.samples("glucose")["source"]))
        raise ValueError(f"The record has no glucose readings from {source}; it has them from {held}." if source
                         else "The record has no glucose readings.")
    g = g.assign(local=(g["t"] + pd.to_timedelta(g["tz_offset_min"].astype("int64"), unit="min")).dt.tz_localize(None))
    place = g["source"].map(ranked(g["source"], "glucose", order))
    g = g[place == place.groupby(g["local"].dt.date).transform("min")]
    return g.sort_values("t", kind="stable").drop_duplicates("t").reset_index(drop=True)
