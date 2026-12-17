"""Readers for the files open recording tools write, giving streams and tables for bodydata.recording.write.

Only tools whose files were seen in a real sample have a reader; docs/paired-recording.md lists the samples and what
every other route still needs. Each reader returns a Read: the streams' entries (device, made_by and clock filled in),
their tables, and the clocks they name, to put into a recording's description beside its devices.
"""

from __future__ import annotations

import json
import os
from array import array
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .recording import RecordingError, conform, stamps

POLAR_EPOCH_MS = 946_684_800_000  # Polar's sensor clock counts nanoseconds from 2000-01-01


@dataclass
class Read:
    """A table is held in memory, or is a Parquet file (a spilled stream) that bodydata.recording.write moves in."""
    streams: list[dict] = field(default_factory=list)
    tables: dict[str, pa.Table | Path] = field(default_factory=dict)
    clocks: list[dict] = field(default_factory=list)

    def add(self, entry: dict, table: pa.Table | Path) -> None:
        self.streams.append(entry)
        self.tables[entry["id"]] = table


def polar_recorder(folder: str | os.PathLike, device: str, made_by: str = "reference") -> Read:
    """PolarRecorder (github.com/Boelensman1/PolarRecorder): the HR.jsonl and ECG.jsonl it writes for one device, one
    JSON object per notification with the phone's receipt time in unix ms. Other data types are not read: no real sample
    of them has been seen."""
    folder = Path(folder)
    out = Read(clocks=[{"id": f"{device}-phone", "kind": "phone", "to_utc_ms": 0,
                        "note": "The phone's time on receiving each notification, unix ms."}])
    hr_file, ecg_file = folder / "HR.jsonl", folder / "ECG.jsonl"
    if not hr_file.is_file() and not ecg_file.is_file():
        raise RecordingError(f"{folder} holds neither HR.jsonl nor ECG.jsonl from PolarRecorder")
    if hr_file.is_file():
        t, hr, bt, ms = array("q"), array("d"), array("q"), array("d")
        for row in _jsonl(hr_file, "HR"):
            at = row["phoneTimestamp"]
            for s in row["data"]:
                t.append(at)
                hr.append(float(s["hr"]))
                rrs = [int(x) for x in s.get("rrsMs") or []]
                end = at
                for rr in reversed(rrs):
                    bt.append(end)
                    ms.append(rr)
                    end -= rr
        order = np.argsort(np.frombuffer(bt, np.int64), kind="stable")
        out.add({"id": f"{device}.hr", "device": device, "kind": "heart-rate", "made_by": {"kind": made_by}, "unit": "bpm",
                 "clock": f"{device}-phone", "grain_s": 1, "stamp": "end",
                 "note": "Polar's heart rate, stamped when the phone received it; one second stamped at its end is assumed."},
                pa.table({"t": stamps(np.frombuffer(t, np.int64)), "value": np.frombuffer(hr)}))
        out.add({"id": f"{device}.rr", "device": device, "kind": "beat-intervals", "made_by": {"kind": made_by}, "unit": "ms",
                 "clock": f"{device}-phone",
                 "note": "Polar's beat intervals. A notification's last interval is stamped at its receipt and the rest end "
                         "to end before it, so every beat sits late by the notification's travel time."},
                pa.table({"t": stamps(np.frombuffer(bt, np.int64)[order]), "ms": np.frombuffer(ms)[order]}))
    if ecg_file.is_file():
        sensor, voltage, last, receipts = array("q"), array("d"), array("q"), array("q")
        for row in _jsonl(ecg_file, "ECG"):
            for s in row["data"]:
                sensor.append(s["timeStamp"])
                voltage.append(float(s["voltage"]))
            if row["data"]:
                last.append(row["data"][-1]["timeStamp"])
                receipts.append(row["phoneTimestamp"])
        sensor_ns = np.frombuffer(sensor, np.int64)
        offset = int(np.median(np.frombuffer(receipts, np.int64) - (np.frombuffer(last, np.int64) // 1_000_000 + POLAR_EPOCH_MS)))
        out.clocks.append({"id": f"{device}-sensor", "kind": "device", "to_utc_ms": offset,
                           "note": "The strap's own sample times, nanoseconds from 2000-01-01, moved onto the phone's clock "
                                   "by the median gap between each notification's receipt and its last sample."})
        order = np.argsort(sensor_ns, kind="stable")
        out.add({"id": f"{device}.ecg", "device": device, "kind": "ecg", "made_by": {"kind": made_by}, "unit": "uV",
                 "clock": f"{device}-sensor", "rate_hz": 130, "channels": [{"name": "ecg", "unit": "uV"}]},
                pa.table({"t": stamps(sensor_ns[order] // 1000 + (POLAR_EPOCH_MS + offset) * 1000, "us"), "ecg": np.frombuffer(voltage)[order]}))
    return out


def _jsonl(path: Path, kind: str) -> Iterator[dict]:
    """The file's rows one at a time, so a night of notifications is never held whole."""
    with path.open() as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                raise RecordingError(f"{path.name} line {n} is not JSON") from None
            if row.get("dataType") != kind or not isinstance(row.get("phoneTimestamp"), int) or not isinstance(row.get("data"), list):
                raise RecordingError(f"{path.name} line {n} is not a PolarRecorder {kind} line")
            yield row


# Polar Sensor Logger's headers as seen in real files: 2022 (a Verity Sense) and 2025 (an H10).
PSL = {
    "Phone timestamp;HR [bpm]": "hr",
    "Phone timestamp;HR [bpm];HRV [ms];Breathing interval [rpm];": "hr",
    "Phone timestamp;RR-interval [ms]": "rr",
    "Phone timestamp;sensor timestamp [ns];timestamp [ms];ecg [uV]": "ecg",
    "Phone timestamp;sensor timestamp [ns];X [mg];Y [mg];Z [mg]": "motion",
    "Phone timestamp;PP-interval [ms];error estimate [ms];blocker;contact;contact;hr [bpm]": "ppi",
    "Phone Data RX timestamp;PP-interval [ms];error estimate [ms];blocker;contact;contact;hr [bpm]": "ppi",
    "Phone timestamp;sensor timestamp [ns];channel 0;channel 1;channel 2;ambient": "ppg",
}


def polar_sensor_logger(files: list[str | os.PathLike], device: str, tz_offset_min: int, made_by: str = "reference",
                        spill: str | os.PathLike | None = None) -> Read:
    """Polar Sensor Logger's `;`-separated files (one per data type), told apart by their header line. Its phone
    times carry no zone, so the wearer's offset from UTC at the time is needed; every stream is stamped by the phone.
    With a `spill` folder, the sampled kinds (SPILLED) go there as Parquet a chunk at a time instead of into memory."""
    clock = f"{device}-phone"
    out = Read(clocks=[{"id": clock, "kind": "phone", "to_utc_ms": -tz_offset_min * 60_000,
                        "note": f"The phone's local time, with no zone in the file; {tz_offset_min} minutes from UTC as given."}])
    seen = set()
    for path in map(Path, files):
        with path.open() as f:
            header = next((ln.rstrip("\n").rstrip(";") for ln in f if ln.strip()), None)
            if header is None:
                continue
            kind = PSL.get(header) or PSL.get(header + ";")
            if kind is None:
                raise RecordingError(f"{path.name}: the header {header[:80]!r} is not one seen from Polar Sensor Logger")
            if kind in seen:
                raise RecordingError(f"{path.name}: a second {kind} file for {device}; give one file per data type")
            seen.add(kind)
            try:
                got = None
                if spill is not None and kind in SPILLED:
                    try:
                        got = _psl_spilled(f, kind, tz_offset_min, device, clock, made_by, Path(spill))
                    except _FarOutOfOrder:
                        f.seek(0)
                        next(ln for ln in f if ln.strip())
                if got is None:
                    t, cols = _psl_columns(f, PSL_COLUMNS[kind])
                    got = _psl_stream(kind, cols, t - tz_offset_min * 60_000, device, clock, made_by)
            except (ValueError, IndexError):
                raise RecordingError(f"{path.name}: a row does not read as the header says") from None
        out.add(*got)
    return out


# The columns each kind of file is read for, after the phone's time: "q" whole numbers, "d" decimals.
PSL_COLUMNS = {"hr": {1: "d"}, "rr": {1: "d"}, "ppi": {1: "d", 3: "d"}, "ecg": {1: "q", 3: "d"},
               "motion": {1: "q", 2: "d", 3: "d", 4: "d"}, "ppg": {1: "q", 2: "d", 3: "d", 4: "d", 5: "d"}}


def _psl_columns(lines: Iterable[str], wanted: dict[int, str]) -> tuple[np.ndarray, dict[int, np.ndarray]]:
    """The phone's times in ms and the wanted columns, read a line at a time into packed arrays: a night of light
    signal held as Python strings and lists takes over ten times its size on disk."""
    return next(_psl_chunks(lines, wanted, None), (np.zeros(0, np.int64), {k: np.zeros(0, np.int64 if c == "q" else float)
                                                                         for k, c in wanted.items()}))


def _psl_chunks(lines: Iterable[str], wanted: dict[int, str], rows: int | None) -> Iterator[tuple[np.ndarray, dict[int, np.ndarray]]]:
    """_psl_columns `rows` lines at a time, or all at once when rows is None."""
    while True:
        t, cols = array("q"), {k: array(code) for k, code in wanted.items()}
        parse = [(cols[k].append, k, int if code == "q" else float) for k, code in wanted.items()]
        for line in lines:
            line = line.rstrip("\n").rstrip(";")
            if not line.strip():
                continue
            r = line.split(";")
            t.append(_local_ms(r[0]))
            for add, k, kind in parse:
                add(kind(r[k]))
            if rows is not None and len(t) >= rows:
                break
        if not t:
            return
        yield np.frombuffer(t, np.int64), {k: np.frombuffer(a, np.int64 if wanted[k] == "q" else float) for k, a in cols.items()}
        if rows is None or len(t) < rows:
            return


SPILLED = ("ppg", "ecg", "motion")  # sampled many times a second: a night of them is hundreds of MB
CHUNK_ROWS = 1 << 18


class _FarOutOfOrder(Exception):
    """A row stamped before rows already written out, further back than one chunk."""


def _psl_spilled(lines: Iterable[str], kind: str, tz_offset_min: int, device: str, clock: str, made_by: str,
                 folder: Path) -> tuple[dict, Path]:
    """_psl_columns then _psl_stream a chunk at a time into a Parquet file, the same rows in the same order: rows are
    held back until no later row can sort before them, and a file out of order further back than that is read whole."""
    wanted, path = PSL_COLUMNS[kind], folder / f"{device}.{kind}.parquet"
    folder.mkdir(parents=True, exist_ok=True)
    entry = _psl_entry(kind, float("nan"), device, clock, made_by)
    held_t, held = np.zeros(0, np.int64), {k: np.zeros(0, float) for k in wanted if k != 1}
    settled, prev, steps, writer = None, None, {}, None
    try:
        for t, cols in _psl_chunks(lines, wanted, CHUNK_ROWS):
            t = t - tz_offset_min * 60_000
            sensor = cols[1] if prev is None else np.concatenate([[prev], cols[1]])
            prev = cols[1][-1]
            for step, n in zip(*np.unique(np.diff(sensor), return_counts=True)):
                steps[int(step)] = steps.get(int(step), 0) + int(n)
            cols = {k: c for k, c in cols.items() if k != 1}
            if settled is not None and t.min() < settled:
                raise _FarOutOfOrder
            all_t = np.concatenate([held_t, t])
            order = np.argsort(all_t, kind="stable")
            all_t, merged = all_t[order], {k: np.concatenate([held[k], c])[order] for k, c in cols.items()}
            cut = int(np.searchsorted(all_t, t.min(), "left"))
            if cut:
                writer = _spill(writer, path, entry, _psl_table(kind, {k: c[:cut] for k, c in merged.items()}, all_t[:cut]))
                settled = all_t[cut - 1]
            held_t, held = all_t[cut:], {k: c[cut:] for k, c in merged.items()}
        writer = _spill(writer, path, entry, _psl_table(kind, held, held_t))
    except BaseException:
        if writer is not None:
            writer.close()
        path.unlink(missing_ok=True)
        raise
    writer.close()
    return _psl_entry(kind, _rate_from_steps(steps, prev), device, clock, made_by), path


def _spill(writer: pq.ParquetWriter | None, path: Path, entry: dict, table: pa.Table) -> pq.ParquetWriter:
    table = conform(entry, table)
    if writer is None:
        writer = pq.ParquetWriter(path, table.schema, compression="zstd")
    writer.write_table(table)
    return writer


def _rate_from_steps(steps: dict[int, int], last: int | None) -> float:
    """_rate from a count of each step between sensor times instead of the times, to the same bit."""
    n = sum(steps.values())
    if not n:
        return _rate(np.array([] if last is None else [last], np.int64))
    values = sorted(steps)
    upto = np.cumsum([steps[v] for v in values])
    nth = lambda i: float(values[int(np.searchsorted(upto, i, "right"))])
    middle = nth(n // 2) if n % 2 else (nth(n // 2 - 1) + nth(n // 2)) / 2
    return round(1e9 / middle, 1)


def _local_ms(text: str) -> int:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is not None:
        raise ValueError("a zone in a phone timestamp")
    return round((moment - datetime(1970, 1, 1)).total_seconds() * 1000)


def _rate(sensor_ns: np.ndarray) -> float:
    return round(1e9 / float(np.median(np.diff(sensor_ns))), 1)


def _psl_stream(kind: str, cols: dict[int, np.ndarray], t: np.ndarray, device: str, clock: str, made_by: str) -> tuple[dict, pa.Table]:
    base = {"device": device, "made_by": {"kind": made_by}, "clock": clock}
    if kind == "hr":
        return ({**base, "id": f"{device}.hr", "kind": "heart-rate", "unit": "bpm", "grain_s": 1, "stamp": "end",
                 "note": "One second stamped at its end is assumed."}, pa.table({"t": stamps(t), "value": cols[1]}))
    if kind in ("rr", "ppi"):
        ms = cols[1]
        entry = {**base, "id": f"{device}.{kind}", "kind": "beat-intervals", "unit": "ms",
                 "note": "The logger stamps each interval at the beat that opens it; it is stamped here at the beat that "
                         "closes it, the logger's stamp plus the interval."}
        closes = t + ms.astype(np.int64)
        order = np.argsort(closes, kind="stable")
        table = {"t": stamps(closes[order]), "ms": ms[order]}
        if kind == "ppi":
            entry.update(status_ok=[0], note=entry["note"] + " status is Polar's blocker bit: 1 marks an unreliable interval.")
            table["status"] = pa.array(cols[3].astype(np.int32)[order])
        return entry, pa.table(table)
    order = np.argsort(t, kind="stable")
    return _psl_entry(kind, _rate(cols[1]), device, clock, made_by), _psl_table(kind, {k: c[order] for k, c in cols.items()}, t[order])


PPG_CHANNELS = ["ch0", "ch1", "ch2", "ambient"]


def _psl_entry(kind: str, rate: float, device: str, clock: str, made_by: str) -> dict:
    base = {"device": device, "made_by": {"kind": made_by}, "clock": clock}
    if kind == "ecg":
        return {**base, "id": f"{device}.ecg", "kind": "ecg", "unit": "uV", "rate_hz": rate, "channels": [{"name": "ecg", "unit": "uV"}]}
    if kind == "motion":
        return {**base, "id": f"{device}.motion", "kind": "motion", "unit": "mg", "rate_hz": rate}
    return {**base, "id": f"{device}.ppg", "kind": "ppg", "unit": "channels", "rate_hz": rate,
            "channels": [{"name": n, "unit": "adc", "light": "ambient" if n == "ambient" else None} for n in PPG_CHANNELS],
            "note": "Polar's three light channels and its ambient-light reading, as the logger names them. Polar's "
                    "documents do not say which colour the three are, so their light is null."}


def _psl_table(kind: str, cols: dict[int, np.ndarray], t: np.ndarray) -> pa.Table:
    """A sampled kind's rows, already in time order."""
    if kind == "ecg":
        return pa.table({"t": stamps(t), "ecg": cols[3]})
    if kind == "motion":
        return pa.table({"t": stamps(t), **{k: cols[i] for i, k in enumerate("xyz", 2)}})
    return pa.table({"t": stamps(t), **{n: cols[i] for i, n in enumerate(PPG_CHANNELS, 2)}})
