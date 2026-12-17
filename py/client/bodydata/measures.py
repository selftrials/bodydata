"""One algorithm contract per measure: write a function once and it runs on every dataset and form factor whose
recordings carry the signals it reads, called the same way in the playground, a local try, the bench and /v1.

    from bodydata import measures, recording
    rec = recording.open("recordings/galaxyppg-2025-p02")
    view = measures.build_view(rec, "heart-rate", device="samsung-galaxy-watch-5")
    at = measures.grid_for(rec, {"kind": "windows", "width_s": 8, "step_s": 2})
    measures.write_inputs("in/galaxyppg-2025-p02", view, at)

Then, inside an image, with numpy alone:

    python measures.py run --in /in --out /out --measure heart-rate --call ppg_hr:neurokit --form simple

An algorithm is `fn(view, at)`, answering once per grid entry, or the measure's simple form (`simple` below). Every
answer is checked by the measure's rules, and `/out/<name>.csv` and `missed.json` keep the bench's shapes. This file
imports numpy alone, so an image copies it in whole; only building a view reads a recording, with pyarrow, on the host.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import inspect
import json
import numbers
import os
import sys
import traceback
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import numpy as np

VIEW_FORMAT, VIEW_VERSION = "bodydata-view", "0.1.0"
ARRAYS, ABOUT, GRID, MISSED = "view.npz", "view.json", "at.csv", "missed.json"
GAP_S = 0.5  # a longer stretch between two stamped samples is a gap, the rule galaxyppg.py and recordings.py both use
EPOCH_S = 30.0
STEPS_RATE = 100  # count_steps gets readings on this grid, as bench/CONTRIBUTING.md and the playground promise
TO_G = {"g": 1.0, "mg": 1000.0, "m/s2": 9.80665, "g/64": 64.0}  # divisors, so m/s2 matches galaxyppg.py to the bit
EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

SIGNALS = {"ppg": "ppg", "motion": "accel", "ecg": "ecg", "gyro": "gyro", "eda": "eda", "eeg": "eeg",
           "resp-waveform": "resp", "skin-temperature": "temp"}
WORKED_OUT = {"beat-intervals": "beats", "heart-rate": "hr", "spo2": "spo2"}
DEVICE_KEYS = ("id", "model", "maker", "form_factor", "placement", "worn", "sensors")
STREAM_KEYS = ("kind", "unit", "rate_hz", "even", "sensor", "processing", "polarity", "range_g", "axes", "grain_s", "stamp")
GRIDS = ("windows", "epochs", "spans", "nights")
ANSWERS = ("number", "binary", "label", "count", "times")
STAGES = ("wake", "light", "deep", "rem")
CLASSES = {4: STAGES, 3: ("wake", "nrem", "rem")}
ACTIVITIES = ("sleep", "rest", "sedentary", "walk", "run", "cycle", "stairs", "household")


@dataclass(frozen=True)
class Measure:
    """What a measure's answer is, on which grid, from which recording kinds. `gives` are the kinds that are its own
    answer, never put in its view; `missing` says what a NaN answer becomes: fill (the nearest answer before it),
    refuse (the run fails) or nan (kept for the scorer)."""

    id: str
    says: str
    grid: str
    answer: str
    unit: str
    needs: tuple[str, ...]
    reads: tuple[str, ...] = ()
    gives: tuple[str, ...] = ()
    simple: str | None = None
    missing: str = "nan"
    low: float | None = None
    high: float | None = None
    labels: tuple[str, ...] = ()
    person: tuple[str, ...] = ()  # the person's fields its view carries, for methods that scale by body size


_M = [
    Measure("heart-rate", "heart rate in each window", "windows", "number", "bpm", ("ppg",), ("motion",),
            ("heart-rate", "beat-intervals"), "heart_rate(ppg, accel, starts, hz, accel_hz, width=8)", "fill", low=0),
    Measure("resting-hr", "the night's lowest sustained heart rate", "nights", "number", "bpm", ("ppg", "beat-intervals"),
            ("motion",), ("heart-rate", "record"), low=0),
    Measure("hrv", "RMSSD of the beat intervals in each window", "windows", "number", "ms", ("beat-intervals", "ppg", "ecg"),
            ("motion",), ("hrv-rmssd", "record"), "rmssd(beat_t, beat_ms, starts, width)", low=0),
    Measure("beats", "the time of each heartbeat in each span", "spans", "times", "s", ("ppg", "ecg"), ("motion",),
            ("beat-intervals", "heart-rate")),
    Measure("sleep-wake", "1 asleep or 0 awake in each epoch", "epochs", "binary", "asleep", ("motion",),
            ("ppg", "skin-temperature"), ("sleep-stage",), "sleep_wake(t, x, y, z, epochs)", "refuse"),
    Measure("sleep-stages", "wake, light, deep or rem in each epoch", "epochs", "label", "stage",
            ("motion", "ppg", "beat-intervals", "eeg", "ecg"), ("skin-temperature", "resp-waveform"), ("sleep-stage",),
            "sleep_stages(view, epochs)", "refuse", labels=STAGES),
    Measure("breathing", "breaths a minute in each window", "windows", "number", "breaths/min",
            ("ppg", "resp-waveform", "ecg", "beat-intervals"), ("motion",), ("resp-rate", "record"), low=0),
    Measure("spo2", "blood oxygen saturation in each window", "windows", "number", "%", ("ppg",), ("motion",),
            ("spo2", "record"), low=0, high=100),
    Measure("apnea", "breathing disturbances an hour of sleep, each night", "nights", "number", "events/h",
            ("spo2", "ppg", "beat-intervals"), ("motion", "resp-waveform"), ("record",), low=0),
    Measure("skin-temperature", "the night's skin temperature less the person's own baseline", "nights", "number",
            "degC", ("skin-temperature",), (), ("record",)),
    Measure("steps", "steps in each span", "spans", "count", "steps", ("motion",), ("gyro",), ("steps", "step-events"),
            "count_steps(t, x, y, z)", "refuse"),
    Measure("cadence", "steps a minute in each window", "windows", "number", "steps/min", ("motion",), ("gyro",),
            ("steps", "step-events"), low=0),
    Measure("activity", "what the person was doing in each window", "windows", "label", "activity", ("motion",),
            ("gyro", "ppg"), ("condition",), labels=ACTIVITIES),
    Measure("active-minutes", "minutes of moderate or harder activity in each span", "spans", "number", "min",
            ("motion",), ("ppg", "gyro"), ("record", "energy"), low=0, person=("sex", "age_band", "mass_kg")),
    Measure("energy", "energy spent in each window", "windows", "number", "kcal", ("motion",),
            ("ppg", "gyro", "beat-intervals"), ("energy", "record"), low=0,
            person=("sex", "age_band", "mass_kg")),
    Measure("vo2max", "VO2max from the span", "spans", "number", "ml/kg/min", ("ppg", "motion"), ("beat-intervals",),
            ("record",), low=0),
    Measure("training-load", "Banister's training impulse (TRIMP) over each span, from heart rate", "spans", "number",
            "TRIMP", ("ppg", "beat-intervals"), ("motion",), ("heart-rate", "record"), low=0, person=("sex", "age_band")),
    Measure("hr-recovery", "how far heart rate falls in the minute after the span's exercise ends", "spans", "number",
            "bpm", ("ppg",), ("motion",), ("heart-rate", "beat-intervals", "record")),
    Measure("af", "1 where the rhythm in the window is atrial fibrillation, else 0", "windows", "binary", "af",
            ("beat-intervals", "ecg", "ppg"), ("motion",), ("record",)),
    Measure("stress", "how stressed the person is in each span, higher for more", "spans", "number", "score",
            ("eda", "ppg"), ("motion", "skin-temperature"), ("record",)),
]
MEASURES: dict[str, Measure] = {m.id: m for m in _M}
for _m in _M:
    assert _m.grid in GRIDS and _m.answer in ANSWERS and not set(_m.needs + _m.reads) & set(_m.gives), _m.id
    assert set(_m.needs + _m.reads) <= set(SIGNALS) | set(WORKED_OUT), _m.id


class Refused(Exception):
    """An answer the measure's rules refuse, or inputs it can't be run on: the run stops with this one line."""


class NotAnswered(Exception):
    """The method's own code raised for one recording; it is listed in missed.json and the run goes on."""


def time_key(t: float) -> str:
    """A time as the bench writes and matches it (selftrials_bench.files.time_key): a whole number where it is one."""
    v = float(t)
    return str(int(v)) if v.is_integer() else repr(v)


def _first_line(e: BaseException) -> str:
    return (str(e).splitlines() or [""])[0]


# ---- grids ----

@dataclass(frozen=True)
class Grid:
    """What to answer on: entry i covers [t[i], end[i]) seconds from the view's origin."""

    kind: str
    t: np.ndarray
    end: np.ndarray

    def __len__(self) -> int:
        return len(self.t)

    def width(self) -> float | None:
        w = np.unique(self.end - self.t)
        return float(w[0]) if len(w) == 1 else None


def windows(length_s: float, width_s: float, step_s: float, start_s: float = 0.0) -> Grid:
    """Every window of width_s moved on by step_s from start_s that ends within length_s, the rule galaxyppg.py's
    window_starts and recordings.py follow; counted in exact fractions so a float never drops the last window."""
    w, s, a = Fraction(str(width_s)), Fraction(str(step_s)), Fraction(str(start_s))
    n = max(0, int((Fraction(length_s) - a - w) // s) + 1)
    t = np.array([float(a + s * i) for i in range(n)])
    return Grid("windows", t, t + float(w))


def epochs(length_s: float, width_s: float = EPOCH_S, start_s: float = 0.0) -> Grid:
    """Every 30-second epoch from start_s that ends within length_s."""
    g = windows(length_s, width_s, width_s, start_s)
    return Grid("epochs", g.t, g.end)


def spans(pairs: list[tuple[float, float]], kind: str = "spans") -> Grid:
    a = np.array([float(p[0]) for p in pairs])
    b = np.array([float(p[1]) for p in pairs])
    if np.any(b <= a):
        raise Refused("every span must end after it starts")
    return Grid(kind, a, b)


def given(kind: str, starts: Any, width_s: float) -> Grid:
    """A grid a dataset fixes itself, such as Walch's scored stretches: the starts it names, each width_s long."""
    t = np.asarray(starts, float)
    return Grid(kind, t, t + float(width_s))


def write_grid(path: str | os.PathLike, grid: Grid) -> None:
    Path(path).write_text("t,end\n" + "".join(f"{time_key(a)},{time_key(b)}\n" for a, b in zip(grid.t, grid.end)))


def read_grid(path: str | os.PathLike, kind: str) -> Grid:
    lines = Path(path).read_text().splitlines()
    if not lines or lines[0] != "t,end":
        raise Refused(f"{path}: the grid's header must be t,end")
    rows = [ln.split(",") for ln in lines[1:] if ln]
    try:
        t, end = (np.array([float(r[i]) for r in rows]) for i in (0, 1))
    except (ValueError, IndexError):
        raise Refused(f"{path}: every row must be two numbers, t and end") from None
    return Grid(kind, t, end)


# ---- the view ----

class View:
    """One device's signals from one recording: each as stamped and, where it has a nominal rate, on an even grid
    from the origin at that rate, gaps over GAP_S marked. Holds no reference and none of the measure's own answers."""

    def __init__(self, about: dict, arrays: dict[str, np.ndarray]):
        self.about, self.arrays = about, arrays

    def __repr__(self) -> str:
        return f"<View {self.about.get('recording')} {self.device.get('id')}: {', '.join(self.signals)}>"

    @property
    def signals(self) -> dict[str, dict]:
        return self.about["signals"]

    @property
    def device(self) -> dict:
        return self.about["device"]

    @property
    def duration_s(self) -> float:
        return float(self.about["duration_s"])

    @property
    def held_s(self) -> float:
        """From the first sample to the last across the view's signals; the session's span where it holds none."""
        ts = [t for t in (self.arrays[f"{n}.t"] for n in self.signals) if len(t)]
        return float(max(t.max() for t in ts) - min(t.min() for t in ts)) if ts else self.duration_s

    @property
    def person(self) -> dict:
        """The person's fields the measure's view carries (sex, age_band, mass_kg for energy); empty for most measures."""
        return self.about.get("person") or {}

    @property
    def placement(self) -> str | None:
        p = self.device.get("placement")
        return p.get("site") if isinstance(p, dict) else None

    def has(self, name: str) -> bool:
        return name in self.signals

    def channels(self, name: str) -> list[str]:
        return [c["name"] for c in self.signals[name]["channels"]]

    def stamped(self, name: str) -> tuple[np.ndarray, dict[str, np.ndarray]]:
        """Seconds from the origin as stamped (rows the stream's status marks bad left out), and each channel."""
        return self.arrays[f"{name}.t"], {c: self.arrays[f"{name}.{c}"] for c in self.channels(name)}

    def even(self, name: str) -> tuple[float, dict[str, np.ndarray], np.ndarray]:
        """The nominal rate, each channel on the even grid i / rate from the origin, and which grid points fall in a gap."""
        if f"{name}.even.gap" not in self.arrays:
            raise KeyError(f"{name} has no nominal rate, so no even grid")
        chans = {c: self.arrays[f"{name}.even.{c}"] for c in self.channels(name)}
        return float(self.signals[name]["rate_hz"]), chans, self.arrays[f"{name}.even.gap"]

    def even_t(self, name: str) -> np.ndarray:
        rate, chans, _ = self.even(name)
        return np.arange(len(next(iter(chans.values())))) / rate

    def covered(self, name: str, grid: Grid) -> np.ndarray:
        """Per grid entry, whether the signal's samples cover it with no gap over GAP_S: galaxyppg.py's gaps_touch, negated."""
        t = self.arrays[f"{name}.t"]
        if not len(t):
            return np.zeros(len(grid), bool)
        out = (grid.t >= t[0]) & (grid.end <= t[-1])
        for a, b in self.arrays[f"{name}.gaps"]:
            out &= ~((a < grid.end) & (b > grid.t))
        return out

    def save(self, folder: str | os.PathLike) -> None:
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(folder / ARRAYS, **self.arrays)
        (folder / ABOUT).write_text(json.dumps(self.about, indent=1, ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, folder: str | os.PathLike) -> View:
        folder = Path(folder)
        about = json.loads((folder / ABOUT).read_text())
        if about.get("format") != VIEW_FORMAT:
            raise Refused(f"{folder / ABOUT} is not a {VIEW_FORMAT}")
        with np.load(folder / ARRAYS, allow_pickle=False) as z:
            return cls(about, {k: z[k] for k in z.files})


def _us(text: str) -> int:
    """A format time like 2026-12-14T23:00:00.123456Z as whole microseconds since 1970, exactly."""
    return (datetime.fromisoformat(text.replace("Z", "+00:00")) - EPOCH_UTC) // timedelta(microseconds=1)


def references(description: dict) -> set[str]:
    """Every device that is a reference: format 0.1's one `reference`, and 0.2's `references` per measure."""
    refs = {d.get("id") for d in description.get("devices") or [] if d.get("role") == "reference"}
    refs.add(description.get("reference"))
    refs.update((description.get("references") or {}).values())
    return {r for r in refs if r}


def readable(measure: Measure, entry: dict, refs: set[str]) -> bool:
    """The leakage wall: a stream enters a view only if the measure reads its kind, its kind is none of the measure's
    own answers, and neither it nor its device is a reference."""
    kind = entry.get("kind")
    return (kind in measure.needs + measure.reads and kind not in measure.gives and entry.get("device") not in refs
            and (entry.get("made_by") or {}).get("kind") != "reference")


class _Rows:
    """A stream's rows, the good ones only: the whole table at once, or `rows` at a time from its Parquet file."""

    def __init__(self, rec: Any, entry: dict, rows: int | None):
        self.entry, self.rows = entry, rows
        if rows is None:
            self.table = rec.table(entry["id"])
            self.names = self.table.column_names
        else:
            import pyarrow.parquet as pq  # only a host building a view reads a recording
            self.file = pq.ParquetFile(Path(rec.folder) / entry["file"])
            self.names = self.file.schema_arrow.names

    def chunks(self, *chans: str) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        """Each chunk's stamps in µs and the named channels as float64 columns, rows the status marks bad left out."""
        status = ["status"] if "status_ok" in self.entry else []
        cols = ["t", *status, *chans]
        parts = [self.table.select(cols)] if self.rows is None else self.file.iter_batches(batch_size=self.rows, columns=cols)
        for part in parts:
            t_us = part["t"].cast("int64").to_numpy()
            ok = np.isin(part["status"].to_numpy(zero_copy_only=False), self.entry["status_ok"]) if status else np.ones(len(t_us), bool)
            values = np.column_stack([part[c].to_numpy(zero_copy_only=False).astype(np.float64) for c in chans]) if chans \
                else np.zeros((len(t_us), 0))
            yield t_us[ok], values[ok]


def _even_grid(chunks: Iterable[tuple[np.ndarray, np.ndarray]], origin_us: int, n: int, rate: float, unit: int,
               block: int) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Values on i / rate from the origin by straight lines between stamped samples (galaxyppg.py's wrist()), `block`
    points at a time from the samples that bracket them, so np.interp does galaxyppg.py's arithmetic to the bit. Times
    are whole milliseconds (unit 1000) where every stamp is; grid points inside a gap over GAP_S are marked."""
    r = Fraction(rate).limit_denominator(10 ** 6)
    src, xs, fs, first, done, width = iter(chunks), [], [], None, False, 0
    for i0 in range(0, n, block):
        x = (np.arange(i0, min(n, i0 + block), dtype=np.int64) * (10 ** 6 // unit)) / float(r)
        while not done and (not xs or xs[-1][-1] <= x[-1]):
            got = next(src, None)
            if got is None:
                done = True
                continue
            width = got[1].shape[1]
            if len(got[0]):
                xs.append(((got[0] - origin_us) // unit).astype(np.float64))
                fs.append(got[1])
        if not xs:
            yield np.full((len(x), width), np.nan), np.ones(len(x), bool)
            continue
        xp, fp = (np.concatenate(xs), np.concatenate(fs)) if len(xs) > 1 else (xs[0], fs[0])
        first = xp[0] if first is None else first
        out = np.column_stack([np.interp(x, xp, fp[:, j]) for j in range(fp.shape[1])]) if fp.shape[1] else np.zeros((len(x), 0))
        k = np.searchsorted(xp, x, "right") - 1
        inside = (k >= 0) & (k < len(xp) - 1)
        wide = np.zeros(len(x), bool)
        kk = np.clip(k, 0, max(len(xp) - 2, 0))
        if len(xp) > 1:
            wide = inside & (xp[kk + 1] - xp[kk] > GAP_S * 10 ** 6 / unit) & (x > xp[kk])
        keep = max(int(k[-1]), 0)
        xs, fs = [xp[keep:]], [fp[keep:]]
        yield out, (x < first) | (x > xp[-1]) | wide


def build_view(rec: Any, measure: str, device: str | None = None) -> View:
    """The view of one device of a recording (bodydata.recording.Recording) for one measure. With no device named,
    the one device holding a stream the measure needs; a reference is refused. Reads format 0.2's placement,
    form_factor and sensors where the recording has them and leaves them null where it doesn't (0.1)."""
    arrays: dict[str, np.ndarray] = {}

    def put(key: str, dtype: Any, shape: tuple, chunks: Iterable[np.ndarray]) -> None:
        parts = list(chunks)
        arrays[key] = (np.concatenate(parts) if len(parts) > 1 else parts[0]).astype(dtype) if parts else np.zeros(0, dtype)

    about = _view(rec, measure, device, put, None)
    return View(about, arrays)


def write_view(rec: Any, measure: str, device: str | None, folder: str | os.PathLike, rows: int = 1 << 18) -> Path:
    """build_view, then View.save, with no array held whole: each is read from the recording's Parquet `rows` at a
    time and written straight into view.npz, so a night of light signal takes the same memory as an hour of it."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / ARRAYS, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:

        def put(key: str, dtype: Any, shape: tuple, chunks: Iterable[np.ndarray]) -> None:
            with zf.open(f"{key}.npy", "w", force_zip64=True) as f:
                np.lib.format.write_array_header_1_0(f, {"descr": np.lib.format.dtype_to_descr(np.dtype(dtype)),
                                                         "fortran_order": False, "shape": shape})
                wrote = 0
                for c in chunks:
                    f.write(np.ascontiguousarray(c, dtype).tobytes())
                    wrote += len(c)
            if wrote != shape[0]:
                raise RuntimeError(f"{key}: {wrote} rows written where {shape[0]} were counted")

        about = _view(rec, measure, device, put, rows)
    (folder / ABOUT).write_text(json.dumps(about, indent=1, ensure_ascii=False) + "\n")
    return folder


def _view(rec: Any, measure: str, device: str | None, put: Callable[[str, Any, tuple, Iterable[np.ndarray]], None],
          rows: int | None) -> dict:
    """The view's about, with each array handed to `put` as its key, dtype, shape and chunks in order."""
    m = MEASURES[measure]
    d = rec.description
    refs = references(d)
    holding = [x["id"] for x in d.get("devices") or [] if x.get("id") not in refs
               and any(readable(m, s, refs) and s.get("kind") in m.needs for s in rec.streams(device=x["id"]))]
    if device is None:
        if len(holding) != 1:
            raise Refused(f"{rec.id}: name the device; {len(holding)} hold a stream {measure} needs ({', '.join(holding) or 'none'})")
        device = holding[0]
    if device in refs:
        raise Refused(f"{rec.id}: {device} is a reference, which an algorithm never reads")
    if device not in holding:
        raise Refused(f"{rec.id}: {device} holds no stream of a kind {measure} needs ({', '.join(m.needs)})")
    origin_us, end_us = _us(d["session"]["start"]), _us(d["session"]["end"])
    about: dict = {"format": VIEW_FORMAT, "version": VIEW_VERSION, "measure": measure, "recording": rec.id,
                   "origin": d["session"]["start"], "duration_s": (end_us - origin_us) / 1e6,
                   "session": {k: d["session"].get(k) for k in ("kind", "setting", "tz_offset_min")},
                   "device": {k: rec.device(device).get(k) for k in DEVICE_KEYS}, "signals": {}}
    if m.person:
        about["person"] = {k: (d.get("person") or {}).get(k) for k in m.person}
    for entry in rec.streams(device=device):
        if not readable(m, entry, refs) or entry["kind"] not in SIGNALS | WORKED_OUT:
            continue
        base = (SIGNALS | WORKED_OUT)[entry["kind"]]
        name = base if base not in about["signals"] else f"{base}-{sum(k.startswith(base) for k in about['signals']) + 1}"
        src = _Rows(rec, entry, rows)
        chans = [c for c in src.names if c not in ("t", "status")]
        sig = {"stream": entry["id"], **{k: entry[k] for k in STREAM_KEYS if k in entry}}
        sig["channels"] = [{"name": c, "unit": entry.get("unit")} for c in chans]
        for c in entry.get("channels") or []:
            if c.get("name") in chans:
                sig["channels"][chans.index(c["name"])] = dict(c)
        turn: Callable[[np.ndarray], np.ndarray] = lambda v: v
        if entry["kind"] == "motion":
            if entry.get("unit") not in TO_G:
                raise Refused(f"{entry['id']}: motion in {entry.get('unit')!r}, which the view can't turn into g")
            turn = lambda v, g=TO_G[entry["unit"]]: v / g
            sig.update(unit="g", from_unit=entry["unit"], channels=[{"name": c, "unit": "g"} for c in chans])
        # light the converter declares pulse-down is turned pulse-up, as beat finders expect; spo2 keeps the light's level
        if entry["kind"] == "ppg" and entry.get("polarity") == "pulse-down" and measure != "spo2":
            turn = lambda v: -v
            sig.update(polarity="pulse-up", from_polarity="pulse-down")
        dtype = np.float32 if entry["kind"] in ("motion", "gyro") else np.float64
        samples, whole_ms, gaps, last = 0, True, [], None
        for t_us, _ in src.chunks():
            if not len(t_us):
                continue
            sec = (t_us - origin_us) / 1e6
            whole_ms &= not np.any((t_us - origin_us) % 1000)
            joined = sec if last is None else np.concatenate([[last], sec])
            wide = np.flatnonzero(np.diff(joined) > GAP_S)
            gaps.append(np.column_stack([joined[wide], joined[wide + 1]]))
            samples, last = samples + len(t_us), sec[-1]
        gaps_s = np.concatenate(gaps).reshape(-1, 2) if gaps else np.zeros((0, 2))
        put(f"{name}.t", np.float64, (samples,), ((t_us - origin_us) / 1e6 for t_us, _ in src.chunks()))
        for c in chans:
            put(f"{name}.{c}", dtype, (samples,), (turn(v)[:, 0] for _, v in src.chunks(c)))
        put(f"{name}.gaps", np.float64, gaps_s.shape, [gaps_s])
        if entry.get("rate_hz"):
            rate = float(entry["rate_hz"])
            n = int(Fraction(end_us - origin_us) * Fraction(rate).limit_denominator(10 ** 6) // 10 ** 6)
            unit, block = 1000 if samples and whole_ms else 1, rows or max(n, 1)
            for c in chans:
                turned = ((t_us, turn(v)) for t_us, v in src.chunks(c))
                put(f"{name}.even.{c}", dtype, (n,), (out[:, 0] for out, _ in _even_grid(turned, origin_us, n, rate, unit, block)))
            put(f"{name}.even.gap", bool, (n,), (gap for _, gap in _even_grid(src.chunks(), origin_us, n, rate, unit, block)))
        sig.update(samples=samples, gaps=len(gaps_s))
        about["signals"][name] = sig
    return about


def _condition_spans(rec: Any, label: str, origin_us: int) -> list[tuple[float, float]]:
    """Spans of a format 0.2 condition stream labelled `label`, in seconds from the origin."""
    out = []
    for entry in rec.streams(kind="condition"):
        table = rec.table(entry["id"])
        col = next((c for c in ("condition", "label") if c in table.column_names), None)
        if col is None:
            continue
        t, end = (table[c].cast("int64").to_numpy() for c in ("t", "end"))
        for a, b, v in zip(t, end, table[col].to_pylist()):
            if v == label:
                out.append(((a - origin_us) / 1e6, (b - origin_us) / 1e6))
    return sorted(out)


def grid_for(rec: Any, at: dict) -> Grid:
    """A task's grid on one recording, from its description: {kind: windows, width_s, step_s[, start_s]},
    {kind: epochs[, width_s]}, {kind: spans[, condition]} (the whole session when no condition is named) or
    {kind: nights} (spans of the sleep condition, else the whole session of a night)."""
    d = rec.description
    origin_us = _us(d["session"]["start"])
    length = Fraction(_us(d["session"]["end"]) - origin_us, 10 ** 6)
    kind = at.get("kind")
    if kind == "windows":
        return windows(length, at["width_s"], at.get("step_s", at["width_s"]), at.get("start_s", 0.0))
    if kind == "epochs":
        return epochs(length, at.get("width_s", EPOCH_S), at.get("start_s", 0.0))
    if kind in ("spans", "nights"):
        label = at.get("condition", "sleep" if kind == "nights" else None)
        found = _condition_spans(rec, label, origin_us) if label else []
        if not found and (kind == "spans" and not label or kind == "nights" and d["session"].get("kind") == "night"):
            found = [(0.0, float(length))]
        if not found:
            raise Refused(f"{rec.id}: no {label} span to answer on")
        return spans(found, kind)
    raise Refused(f"a grid's kind is one of {', '.join(GRIDS)}, not {kind!r}")


def write_inputs(folder: str | os.PathLike, view: View, grid: Grid) -> Path:
    """One recording's input folder as an image reads it: view.npz, view.json and at.csv, nothing else."""
    folder = Path(folder)
    view.save(folder)
    write_grid(folder / GRID, grid)
    return folder


# ---- answers ----

def count_of(answer: Any, fn: str) -> int:
    """A count from a whole number of zero or more, or from a flat sequence of event times (bench steps_plain.steps_of)."""
    got = type(answer).__name__
    if isinstance(answer, (bool, np.bool_)):
        raise Refused(f"{fn} returned {answer!r}, a {got}; return a whole number or a list of times")
    if isinstance(answer, numbers.Integral):
        if answer < 0:
            raise Refused(f"{fn} returned {answer}; a count can't be below zero")
        return int(answer)
    if isinstance(answer, numbers.Real):
        raise Refused(f"{fn} returned {answer!r}, a {got}; return a whole number, for example int(round(steps))")
    return len(times_of(answer, fn))


def times_of(answer: Any, fn: str) -> np.ndarray:
    got = type(answer).__name__
    if not isinstance(answer, (list, tuple, np.ndarray)):
        raise Refused(f"{fn} returned a {got}; return a whole number or a list of times in seconds")
    try:
        times = np.asarray(answer, dtype=float)
    except (TypeError, ValueError):
        raise Refused(f"{fn} returned a {got} holding something other than numbers; return times in seconds") from None
    if times.ndim != 1:
        raise Refused(f"{fn} returned a {got} of shape {times.shape}; return one flat list of times in seconds")
    if not np.isfinite(times).all():
        raise Refused(f"{fn} returned a {got} with a missing or endless time; every time should be a number of seconds")
    return times


def check(m: Measure, answer: Any, n: int, fn: str) -> list | np.ndarray:
    """One answer per grid entry, refused with a line saying what came back and what the measure wants."""
    if m.answer == "count":
        if not isinstance(answer, (list, tuple, np.ndarray)) or len(answer) != n:
            raise Refused(f"{fn} should give {n} answers, one per span, each {m.says.split(' in ')[0]}")
        return [count_of(a, fn) for a in answer]
    if m.answer == "times":
        if not isinstance(answer, (list, tuple)) or len(answer) != n:
            raise Refused(f"{fn} should give {n} lists of times, one per span")
        return [times_of(a, fn) for a in answer]
    if m.answer == "label":
        got = list(answer) if isinstance(answer, (list, tuple, np.ndarray)) else None
        if got is None or len(got) != n:
            raise Refused(f"{fn} should give {n} labels, one per {m.grid[:-1]}")
        if bad := [a for a in got if not (a is None or isinstance(a, str) and a in m.labels)]:
            other = next((n for n, ls in CLASSES.items() if ls != m.labels and bad[0] in ls), None)
            mix = f"; {bad[0]!r} is a {other}-class stage, and one algorithm answers in one class set" \
                if other and m.labels in CLASSES.values() else ""
            raise Refused(f"{fn} gave {bad[0]!r}; each answer is one of {', '.join(m.labels)}{mix}")
        return got
    try:
        arr = np.array(answer, dtype=float, ndmin=1)
    except (TypeError, ValueError):
        raise Refused(f"{fn} returned a {type(answer).__name__} holding something other than numbers") from None
    if arr.shape != (n,):
        raise Refused(f"{fn} gave {arr.shape[0] if arr.ndim == 1 else arr.shape} answers; it should give {n}, one per {m.grid[:-1]}")
    if np.isinf(arr).any():
        raise Refused(f"{fn} gave an endless value; give a number, or NaN where it has no answer")
    fin = arr[np.isfinite(arr)]
    if m.answer == "binary" and not np.isin(fin, (0.0, 1.0)).all():
        raise Refused(f"{fn} gave {fin[~np.isin(fin, (0.0, 1.0))][0]!r}; each answer is 0 or 1 ({m.says})")
    if m.low is not None and (fin < m.low).any() or m.high is not None and (fin > m.high).any():
        raise Refused(f"{fn} gave {m.unit} outside {m.low} to {m.high}")
    return arr


def filled(values: np.ndarray) -> np.ndarray:
    """Each entry without an answer takes the nearest earlier answer; entries before the first take it (ppg_hr.filled)."""
    hr = np.asarray(values, float).copy()
    ok = np.flatnonzero(np.isfinite(hr))
    hr[: ok[0]] = hr[ok[0]]
    last = np.maximum.accumulate(np.where(np.isfinite(hr), np.arange(len(hr)), 0))
    return hr[last]


def settle(m: Measure, values: Any, fn: str) -> tuple[Any, int]:
    """Apply the measure's rule for entries left unanswered; returns the values and how many there were."""
    empty = [i for i, v in enumerate(values) if v is None or isinstance(v, float) and np.isnan(v)]
    if not empty:
        return values, 0
    if len(empty) == len(values) and m.missing != "nan":
        raise Refused(f"the method gave no {m.says.split(' in ')[0]} for any {m.grid[:-1]}")
    if m.missing == "refuse":
        raise Refused(f"{fn} left {len(empty)} of {len(values)} {m.grid} without an answer; {m.id} needs one for each")
    if m.missing == "fill":
        return filled(values), len(empty)
    return values, len(empty)


def _value(m: Measure, v: Any) -> str:
    if m.answer == "number":
        return "nan" if np.isnan(v) else f"{v:.2f}"
    if m.answer == "label":
        return "" if v is None else v
    return "nan" if isinstance(v, float) and np.isnan(v) else f"{int(v)}"


def write_answers(path: Path, m: Measure, grid: Grid, values: Any) -> None:
    if m.answer == "times":
        rows = [f"{time_key(a)},{e:.3f}\n" for a, ts in zip(grid.t, values) for e in ts]
    else:
        rows = [f"{time_key(a)},{_value(m, v)}\n" for a, v in zip(grid.t, values)]
    path.write_text("t,value\n" + "".join(rows))


# ---- simple forms: each turns a view and grid into a contributor's plain arrays, and the answers back ----

def _channel(view: View, name: str) -> str:
    """A light sensor's green channel where it has one, else its first."""
    chans = view.signals[name]["channels"]
    return next((c["name"] for c in chans if c.get("light") == "green"), chans[0]["name"])


def _whole(rate: float) -> float | int:
    return int(rate) if float(rate).is_integer() else rate


def _takes(fn: Callable, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is p.VAR_KEYWORD for p in params)


def _heart_rate(fn: Callable, view: View, at: Grid) -> Any:
    """ppg_hr.METHODS' shape: PPG on its even grid, acceleration in g on its own (zeros at the PPG's rate when the
    device has none, as recordings.py does), and window starts; 8-second windows unless fn takes `width`."""
    hz, ppg, _ = view.even("ppg")
    ppg = ppg[_channel(view, "ppg")]
    if view.has("accel"):
        acc_hz, acc, _ = view.even("accel")
        accel = np.column_stack([acc[c] for c in "xyz"])
    else:
        acc_hz, accel = hz, np.zeros((len(ppg), 3), np.float32)
    width = at.width()
    if _takes(fn, "width"):
        return fn(ppg, accel, at.t, _whole(hz), _whole(acc_hz), width=width)
    if width != 8.0:
        raise Refused(f"the function takes no width, so it answers 8-second windows only; these are {width} s")
    return fn(ppg, accel, at.t, _whole(hz), _whole(acc_hz))


def _rmssd(fn: Callable, view: View, at: Grid) -> Any:
    if not view.has("beats"):
        raise Refused("rmssd reads beat intervals, and this device has none in its view")
    t, cols = view.stamped("beats")
    return fn(t, cols["ms"], at.t, at.width())


def _sleep_wake(fn: Callable, view: View, at: Grid) -> Any:
    t, cols = view.stamped("accel")
    return fn(t, *(cols[c].astype(np.float64) for c in "xyz"), at.t)


def _sleep_stages(fn: Callable, view: View, at: Grid) -> Any:
    return fn(view, at.t)


def steps_grid(t: np.ndarray, xyz: np.ndarray, rate: int = STEPS_RATE) -> tuple[np.ndarray, np.ndarray]:
    """count_steps' input: from the first reading to the last on an even grid at `rate`, as float32 widened to float64
    and t from 0 (steps_plain.on_grid, held equal to it by a test)."""
    grid = t[0] + np.arange(int(np.floor((t[-1] - t[0]) * rate)) + 1) / rate
    values = np.column_stack([np.interp(grid, t, xyz[:, i]) for i in range(3)]).astype(np.float32).astype(np.float64)
    return np.arange(len(grid)) / rate, values


def _count_steps(fn: Callable, view: View, at: Grid) -> Any:
    t, cols = view.stamped("accel")
    xyz = np.column_stack([cols[c].astype(np.float64) for c in "xyz"])
    out = []
    for a, b in zip(at.t, at.end):
        keep = (t >= a) & (t <= b)
        if keep.sum() < 2:
            raise Refused(f"the span from {time_key(a)} s holds under two readings")
        tt, vv = steps_grid(t[keep], xyz[keep])
        out.append(count_of(fn(*(np.ascontiguousarray(v) for v in (tt, vv[:, 0], vv[:, 1], vv[:, 2]))), fn.__name__))
    return out


SIMPLE: dict[str, Callable] = {"heart-rate": _heart_rate, "hrv": _rmssd, "sleep-wake": _sleep_wake,
                               "sleep-stages": _sleep_stages, "steps": _count_steps}


# ---- the loader ----

def load_call(call: str, src: str | os.PathLike | None = None) -> Callable:
    """The function `module:function` names, a module on the path or `file.py` under src; `module:TABLE[key]` takes
    one entry of a table of functions, such as ppg_hr's METHODS."""
    target, _, name = call.rpartition(":")
    if not target or not name:
        raise Refused(f"a call is module:function or file.py:function, not {call!r}")
    if target.endswith(".py"):
        if os.path.isabs(target) or ".." in target.split("/"):
            raise Refused(f"{target} should be a plain relative path under the source folder")
        path = Path(src or ".") / target
        if not path.is_file():
            raise Refused(f"there is no {target} in the image's source folder")
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as e:  # noqa: BLE001 - the file's own error is reported as one line, never a crash here
            traceback.print_exc()
            raise Refused(f"{target} could not be loaded: {type(e).__name__}: {_first_line(e)}") from None
    else:
        if src:
            sys.path.insert(0, str(src))
        module = importlib.import_module(target)
    attr, _, key = name.partition("[")
    fn = getattr(module, attr, None)
    if key and isinstance(fn, dict):
        fn = fn.get(key.removesuffix("]"))
    if not callable(fn):
        raise Refused(f"{target} has no function {name}")
    return fn


def _home(fn: Callable) -> str:
    try:
        return inspect.getsourcefile(fn) or ""
    except TypeError:
        return ""


def own(fn: Callable, call: Callable, *args: Any) -> Any:
    """Calls `call`, which runs the algorithm `fn`. Raised from code under fn's own file with no frame of fn's file or
    of this one below it is the method's library, and becomes NotAnswered (zangle_sleep.own); the rest is a failure."""
    try:
        return call(*args)
    except (Refused, NotAnswered):
        raise
    except Exception as e:
        homes = {_home(fn), __file__}
        frames = traceback.extract_tb(e.__traceback__)[1:]
        i = 0
        while i < len(frames) and frames[i].filename in homes:
            i += 1
        below = frames[i:]
        if not below or any(f.filename in homes for f in below):
            raise
        at = below[-1]
        where = at.filename.split("site-packages/")[-1]
        raise NotAnswered(f"{type(e).__name__}: {_first_line(e)} ({where}, line {at.lineno})") from e


def answering(m: Measure, classes: int | None) -> Measure:
    """The measure as an algorithm declares it: `classes: 3` on sleep-stages answers wake, nrem or rem."""
    if classes is None:
        return m
    if m.labels != STAGES or classes not in CLASSES:
        raise Refused(f"classes is 3 or 4, and only on sleep-stages; {m.id} was given classes {classes!r}")
    return replace(m, labels=CLASSES[classes])


def run(inp: str | os.PathLike, out: str | os.PathLike, measure: str, call: str, form: str = "view",
        src: str | os.PathLike | None = None, say: Callable = lambda line: print(line, flush=True), *,
        classes: int | None = None) -> list[dict]:
    """Every recording folder under inp answered by one algorithm: /out/<name>.csv each, and missed.json listing the
    recordings its own code raised for. Returns the missed list."""
    m = MEASURES.get(measure)
    if m is None:
        raise Refused(f"no measure {measure!r}; the measures are {', '.join(MEASURES)}")
    m = answering(m, classes)
    if form not in ("view", "simple") or form == "simple" and measure not in SIMPLE:
        raise Refused(f"{measure} is called as fn(view, at)" + (f" or by its simple form, {m.simple}" if measure in SIMPLE else ""))
    fn = load_call(call, src)
    inp, out = Path(inp), Path(out)
    missed = []
    for name in sorted(p.name for p in inp.iterdir() if p.is_dir()):
        view, at = View.load(inp / name), read_grid(inp / name / GRID, m.grid)
        try:
            got = own(fn, SIMPLE[measure], fn, view, at) if form == "simple" else own(fn, fn, view, at)
            values, empty = settle(m, check(m, got, len(at), fn.__name__), fn.__name__)
        except (Refused, KeyboardInterrupt):
            raise
        except NotAnswered as e:
            traceback.print_exc()
            missed.append({"person": name, "reason": f"{view.held_s / 3600:.2f} hours of recording: {e}"})
            say(f"{name}: not answered: {e}")
            continue
        except Exception as e:
            traceback.print_exc()
            raise Refused(f"{fn.__name__} failed on {name}: {type(e).__name__}: {_first_line(e)}") from None
        write_answers(out / f"{name}.csv", m, at, values)
        noun = "windows" if m.grid == "windows" else m.grid
        tail = f", median {np.nanmedian(values):.1f} {m.unit}" if m.answer == "number" and len(values) else ""
        say(f"{name}: {len(at)} {noun}, {empty} without an answer of their own{tail}")
    if missed:
        (out / MISSED).write_text(json.dumps(missed, indent=1))
    return missed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="measures", description="Run an algorithm on views, or build a view from a recording.")
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="answer every view under --in into --out (inside an image)")
    r.add_argument("--in", dest="inp", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--measure", required=True, choices=sorted(MEASURES))
    r.add_argument("--call", required=True, help="module:function, or file.py:function under --src")
    r.add_argument("--form", default="view", choices=("view", "simple"))
    r.add_argument("--src", default=None)
    r.add_argument("--classes", type=int, default=None, help="3 for sleep stages answered as wake, nrem or rem")
    v = sub.add_parser("view", help="write a recording's view and grid as an image reads them (on the host)")
    v.add_argument("recording")
    v.add_argument("out")
    v.add_argument("--measure", required=True, choices=sorted(MEASURES))
    v.add_argument("--device")
    v.add_argument("--at", required=True, help='the grid as JSON, e.g. {"kind": "windows", "width_s": 8, "step_s": 2}')
    a = ap.parse_args(argv)
    if a.command == "run":
        try:
            run(a.inp, a.out, a.measure, a.call, a.form, a.src, classes=a.classes)
        except Refused as e:
            raise SystemExit(str(e)) from None
        return 0
    from bodydata import recording

    rec = recording.open(a.recording)
    try:
        view = build_view(rec, a.measure, a.device)
        grid = grid_for(rec, json.loads(a.at))
        folder = write_inputs(a.out, view, grid)
    except Refused as e:
        raise SystemExit(str(e)) from None
    held = ", ".join(f"{k} ({s['samples']} samples)" for k, s in view.signals.items())
    print(f"{folder}: {held}; {len(grid)} to answer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
