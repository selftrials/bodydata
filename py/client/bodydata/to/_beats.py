"""What the heart-rate-variability adapters share: a record's beat-to-beat intervals cut into reading windows, and the
check that an adapter's library is installed.

An `hr.beat_interval` row is the time in milliseconds from one beat to the next, stamped at the later beat. The
importers write intervals only within one reading, so a reading is a run of rows from one source with no long silence
between them. Inside a reading an interval can be missing (a beat the device lost); the row after it then sits further
from the one before than its own length, which `RRI_Time` keeps for NeuroKit2 and the plain lists close up.
"""

from __future__ import annotations

import importlib.util
from typing import Any, NamedTuple

import pandas as pd

TYPE = "hr.beat_interval"
# Apple Watch readings are a minute long and at least minutes apart; a run of lost beats is a few seconds.
WINDOW_GAP = pd.Timedelta(seconds=30)


class Window(NamedTuple):
    """One reading: its first beat, its last beat, the source, and `data` in the library's own input."""

    start: pd.Timestamp
    end: pd.Timestamp
    source: str
    data: Any


def require(module: str, extra: str) -> None:
    """Raise ImportError naming the extra that installs `module` when it is missing, without importing it."""
    if importlib.util.find_spec(module) is None:
        raise ImportError(f"This adapter hands beat intervals to {module}, which is not installed. "
                          f'Install it with: pip install "bodydata[{extra}]"')


def readings(record, source: str | None = None, gap: pd.Timedelta = WINDOW_GAP) -> list[tuple[pd.Timestamp, str, pd.DataFrame]]:
    """(first beat, source, rows) per reading, in time order; rows hold `t` (the later beat, UTC) and `value` (ms)."""
    beats = record.samples(TYPE)
    if source is not None:
        beats = beats[beats["source"] == source]
    if beats.empty:
        whose = f" from {source}" if source is not None else ""
        raise ValueError(f"The record has no '{TYPE}' samples{whose}. Its sample types: {', '.join(record.types('sample'))}")
    beats = beats.sort_values(["source", "t"], kind="stable").reset_index(drop=True)
    new = (beats["source"] != beats["source"].shift()) | (beats["t"].diff() > gap)
    out = []
    for _, rows in beats.groupby(new.cumsum(), sort=False):
        first = rows["t"].iloc[0] - pd.to_timedelta(rows["value"].iloc[0], unit="ms")
        out.append((first, rows["source"].iloc[0], rows[["t", "value"]].reset_index(drop=True)))
    return sorted(out, key=lambda r: (r[0], r[1]))


def windows(record, make, source: str | None, gap: pd.Timedelta) -> list[Window]:
    """`make(rows, first beat)` turned into each reading's `data`."""
    return [Window(first, rows["t"].iloc[-1], src, make(rows, first)) for first, src, rows in readings(record, source, gap)]
