"""A paired recording: one person's night (or session) worn with several devices beside a reference, as one folder
that never changes once written. `recording.json` describes it; `streams/<id>.parquet` holds one table per stream.

    from bodydata import recording
    night = recording.open("recordings/p02")
    rr = night.stream("polar-h10.rr")          # t (UTC), ms

docs/paired-recording.md is the spec. The kinds and fixed lists come from schema/recording.yaml, copied beside this
file as recording_format.json. `python -m bodydata.recording check <folder>` runs the checker.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

_SPEC: dict[str, Any] = json.loads(Path(__file__).with_name("recording_format.json").read_text())
FORMAT: str = _SPEC["format"]
FORMAT_VERSION: str = _SPEC["format_version"]
VERSIONS: tuple[str, ...] = tuple(_SPEC["versions"])
# A description that names no version is written as 0.1.0, so converters made for 0.1 keep working until they move.
WRITES_BY_DEFAULT = "0.1.0"
DESCRIPTION = "recording.json"
STREAMS = "streams"
ORIGINALS = "originals"
LICENCE = {"id": "CC-BY-4.0", "url": "https://creativecommons.org/licenses/by/4.0/"}

STAMP = pa.timestamp("us", tz="UTC")
F64, STR, I32, DATE = pa.float64(), pa.string(), pa.int32(), pa.date32()
_ARROW = {"float64": F64, "timestamp": STAMP, "string": STR, "date": DATE}
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
STREAM_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\.[a-z0-9][a-z0-9-]{0,63}$")
CHANNEL = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# A pseudonym is a short code: a space or anything past 40 characters is refused, since names usually carry one.
PSEUDONYM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
# Each stage a sleep-stage stream may hold, and what it collapses to on four stages (n1 and n2 are light, n3 deep).
COLLAPSE: dict[str, str] = dict(_SPEC["stages"])
STAGES = tuple(COLLAPSE)
# Each rhythm a rhythm stream may hold, and its record type in types.yaml, rhythm.<this>.
RHYTHMS: dict[str, str] = dict(_SPEC["rhythms"])

# kind -> its columns beside `t` ("channels" when one per channel), those that may be empty, its units (None: each
# channel's own), its timing (grain, rate, beats, spans, events or records), its record type and the version it came in.
KINDS: dict[str, dict[str, Any]] = {
    name: {"columns": "channels" if k["columns"] == "channels" else {c: _ARROW[t] for c, t, _ in k["columns"]},
           "nullable": set() if k["columns"] == "channels" else {c for c, _, empty in k["columns"] if empty},
           "units": tuple(k["units"]) if k["units"] else None, "timing": k["timing"], "record": k["record"],
           "since": k["since"], "label": k["label"]}
    for name, k in _SPEC["kinds"].items()
}
RECORD_TYPES: dict[str, tuple[str, str]] = {t: (shape, unit) for t, (shape, unit) in _SPEC["record_types"].items()}
SITES, SIDES, FORM_FACTORS = tuple(_SPEC["sites"]), tuple(_SPEC["sides"]), tuple(_SPEC["form_factors"])
MADE_BY, ROLES, CLOCK_KINDS = tuple(_SPEC["made_by"]), tuple(_SPEC["roles"]), tuple(_SPEC["clock_kinds"])
CONSENT_BASES, SESSION_KINDS = tuple(_SPEC["consent_bases"]), tuple(_SPEC["session_kinds"])
_SITE_WORDS = {site: re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b")
               for site, words in _SPEC["site_words"].items()}


def _parse_version(text: object) -> tuple[int, ...]:
    return tuple(int(p) for p in str(text).split(".")) if re.fullmatch(r"\d+\.\d+\.\d+", str(text)) else (0, 0, 0)


V02 = _parse_version("0.2.0")


def placement_from_worn(worn: object) -> dict:
    """A placement worked out from `worn` words, the rule for a 0.1 recording: the one site whose words appear, else
    other; a side when only one is named."""
    words = str(worn or "").lower()
    sites = [site for site, pattern in _SITE_WORDS.items() if pattern.search(words)]
    sides = [side for side in SIDES if re.search(rf"\b{side}\b", words)]
    return {"site": sites[0] if len(sites) == 1 else "other", "side": sides[0] if len(sides) == 1 else None,
            "dominant": None}


def collapse(stage: str) -> str:
    """A stage on the four-stage scale consumer devices use: n1 and n2 become light, n3 deep."""
    return COLLAPSE[stage]


class RecordingError(ValueError):
    """A folder that is not a paired recording as the spec describes one; the message lists every problem."""


def open(folder: str | os.PathLike) -> Recording:
    """Open a recording folder, refusing it with every problem the checker finds."""
    rec = Recording(folder)
    rec.validate()
    return rec


class Recording:
    """A recording folder, read as it lies; call validate() (or use open()) before trusting it."""

    def __init__(self, folder: str | os.PathLike):
        self.folder = Path(folder)
        try:
            self.description: dict[str, Any] = json.loads((self.folder / DESCRIPTION).read_text())
        except FileNotFoundError:
            raise RecordingError(f"{self.folder} has no {DESCRIPTION}, so it is not a paired recording") from None
        except json.JSONDecodeError as e:
            raise RecordingError(f"{self.folder / DESCRIPTION} is not JSON: {e}") from None
        if not isinstance(self.description, dict):
            raise RecordingError(f"{self.folder / DESCRIPTION} does not hold a JSON object")

    def __repr__(self) -> str:
        d = self.description
        return f"<Recording {d.get('id')}: {len(d.get('devices') or [])} devices, {len(d.get('streams') or [])} streams>"

    @property
    def id(self) -> str:
        return self.description["id"]

    @property
    def version(self) -> tuple[int, ...]:
        return _parse_version(self.description.get("format_version"))

    @property
    def reference(self) -> dict:
        """The main reference device's entry; `references` may name others, one per measure."""
        return self.device(self.description["reference"])

    @property
    def references(self) -> dict[str, str]:
        """Measure -> the id of the reference device for it; empty when the recording names only `reference`."""
        return dict(self.description.get("references") or {})

    def reference_for(self, measure: str) -> dict:
        """The reference device for a measure: the one `references` names, else the main reference."""
        return self.device(self.references.get(measure, self.description["reference"]))

    def placement(self, device_id: str) -> dict | None:
        """Where a device sat: its own placement, else one worked out from `worn`; None for a reference made by people."""
        d = self.device(device_id)
        if isinstance(d.get("placement"), dict):
            return dict(d["placement"])
        return None if d.get("form_factor") == "annotation" else placement_from_worn(d.get("worn"))

    def form_factor(self, device_id: str) -> str | None:
        return self.device(device_id).get("form_factor")

    def device(self, device_id: str) -> dict:
        for d in self.description.get("devices") or []:
            if d.get("id") == device_id:
                return d
        raise KeyError(device_id)

    def streams(self, device: str | None = None, kind: str | None = None) -> list[dict]:
        """Stream entries, optionally for one device or of one kind, in the description's order."""
        return [s for s in self.description.get("streams") or []
                if (device is None or s.get("device") == device) and (kind is None or s.get("kind") == kind)]

    def entry(self, stream_id: str) -> dict:
        for s in self.description.get("streams") or []:
            if s.get("id") == stream_id:
                return s
        raise KeyError(stream_id)

    def table(self, stream_id: str) -> pa.Table:
        return pq.read_table(self.folder / self.entry(stream_id)["file"])

    def stream(self, stream_id: str) -> pd.DataFrame:
        """A stream as a pandas DataFrame: `t` as tz-aware UTC, then its kind's columns, then `status` if it has one."""
        return self.table(stream_id).to_pandas()

    def check(self) -> list[str]:
        return check(self.folder)

    def validate(self) -> None:
        if found := self.check():
            raise RecordingError(f"{self.folder} is not a valid paired recording:\n  - " + "\n  - ".join(found))


def columns(entry: dict) -> dict[str, pa.DataType]:
    """The columns a stream's table must hold, in order: `t`, its kind's, then `status` when the entry names
    status_ok."""
    spec = KINDS[entry["kind"]]["columns"]
    out: dict[str, pa.DataType] = {"t": STAMP}
    if spec == "channels":
        out.update({c["name"]: F64 for c in entry.get("channels") or [] if isinstance(c, dict)})
    else:
        out.update(spec)
    if "status_ok" in entry:
        out["status"] = I32
    return out


def stamps(values: Any, unit: str = "ms") -> pa.Array:
    """Whole numbers since 1970 in UTC ("s", "ms", "us" or "ns") as the format's timestamp column."""
    return pc.cast(pa.array(values, pa.int64()).cast(pa.timestamp(unit, tz="UTC")), STAMP, safe=False)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def digest(entries: list[dict]) -> str:
    """The recording's digest: sha256 over its streams' sorted "sha256  file" lines, each ending in a newline."""
    lines = sorted(f"{s.get('sha256')}  {s.get('file')}\n" for s in entries)
    return "sha256:" + hashlib.sha256("".join(lines).encode()).hexdigest()


def _iso(t: pa.Scalar | datetime) -> str:
    value = t.as_py() if isinstance(t, pa.Scalar) else t
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.endswith("Z"):
        return None
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError:
        return None


def _schema(entry: dict) -> pa.Schema:
    return pa.schema([pa.field(n, k, nullable=n != "t") for n, k in columns(entry).items()])


def conform(entry: dict, data: pa.Table | pd.DataFrame) -> pa.Table:
    """A stream's table with exactly the columns, types and order its entry needs, as write stores it."""
    table = data if isinstance(data, pa.Table) else pa.Table.from_pandas(data, preserve_index=False)
    want = columns(entry)
    missing = [c for c in want if c not in table.column_names]
    if missing:
        raise RecordingError(f"stream {entry['id']}: the table has no {missing[0]!r} column")
    arrays = []
    for name, kind in want.items():
        col = table[name]
        if pa.types.is_timestamp(col.type) and col.type.tz is None:
            col = pc.assume_timezone(col, "UTC")
        arrays.append(pc.cast(col, kind))
    return pa.Table.from_arrays(arrays, schema=_schema(entry))


def _fill_placement(devices: list) -> list:
    return [{**x, "placement": placement_from_worn(x.get("worn"))}
            if isinstance(x, dict) and "placement" not in x and x.get("form_factor") != "annotation" else x
            for x in devices]


def write(folder: str | os.PathLike, description: dict, tables: dict[str, pa.Table | pd.DataFrame | Path],
          writer: dict | None = None) -> Path:
    """Write a new recording folder and return its path; an existing folder is never touched.

    `description` is everything the spec asks for but the fields the writer fills: each stream's file, rows, sha256,
    first and last, and the recording's format, digest, written_at and written_by (`writer`, a name and version, with
    this package's version beside it). `tables` maps each stream id to its table. It is written in the format version
    the description names, else the newest; from 0.2.0 a device with no placement gets one worked out from `worn`.
    A table given as a path is a Parquet file already in the stream's shape (conform's), moved in rather than copied.
    Files are written to a temporary folder, checked, made read-only and only then moved into place."""
    folder = Path(folder)
    if folder.exists():
        raise RecordingError(f"{folder} already exists; a recording is never rewritten, so write a new one")
    entries = description.get("streams") or []
    if sorted(s.get("id") for s in entries) != sorted(tables):
        raise RecordingError("the tables given must be exactly the streams the description lists")
    tmp = folder.with_name(f".{folder.name}.{uuid.uuid4().hex[:8]}.tmp")
    (tmp / STREAMS).mkdir(parents=True)
    try:
        version = description.get("format_version", WRITES_BY_DEFAULT)
        if version not in VERSIONS:
            raise RecordingError(f"format_version {version!r} is not one this writer writes ({', '.join(VERSIONS)})")
        out = {**description, "format": FORMAT, "format_version": version}
        out.setdefault("licence", dict(LICENCE))
        if _parse_version(version) >= V02 and isinstance(out.get("devices"), list):
            out["devices"] = _fill_placement(out["devices"])
        filled = []
        for entry in entries:
            if entry.get("kind") not in KINDS or not STREAM_ID.match(str(entry.get("id"))):
                raise RecordingError(f"stream {entry.get('id')!r}: not a stream id of a known kind")
            name = f"{STREAMS}/{entry['id']}.parquet"
            data = tables[entry["id"]]
            if isinstance(data, (str, os.PathLike)):
                rows, first, last = _adopt(entry, Path(data), tmp / name)
            else:
                table = conform(entry, data)
                pq.write_table(table, tmp / name, compression="zstd")
                rows, t = table.num_rows, table["t"]
                first, last = (_iso(pc.min(t)), _iso(pc.max(t))) if rows else (None, None)
            filled.append({**entry, "file": name, "rows": rows, "sha256": sha256(tmp / name), "first": first, "last": last})
        out["streams"] = filled
        out["digest"] = digest(filled)
        out["written_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out["written_by"] = {**(writer or {"name": "bodydata", "version": _version()}), "bodydata": _version()}
        (tmp / DESCRIPTION).write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
        if found := check(tmp):
            raise RecordingError("the recording would not pass its own checker:\n  - " + "\n  - ".join(found))
        for f in [tmp / DESCRIPTION, *(tmp / STREAMS).iterdir()]:
            f.chmod(0o444)
        tmp.rename(folder)
    except BaseException:
        _remove(tmp)
        raise
    return folder


def _adopt(entry: dict, src: Path, dst: Path) -> tuple[int, str | None, str | None]:
    """Move a Parquet file in the stream's shape into place; its rows, first and last time, read a batch at a time."""
    got = pq.read_schema(src)
    if not got.equals(_schema(entry), check_metadata=False):
        raise RecordingError(f"stream {entry['id']}: {src.name} is not in the stream's shape: {got.names}")
    os.replace(src, dst)
    file, lo, hi = pq.ParquetFile(dst), None, None
    for b in file.iter_batches(batch_size=BATCH_ROWS, columns=["t"]):
        if b.num_rows:
            us = pc.cast(b["t"], pa.int64()).to_numpy()
            lo, hi = min(lo, int(us.min())) if lo is not None else int(us.min()), max(hi, int(us.max())) if hi is not None else int(us.max())
    if lo is None:
        return file.metadata.num_rows, None, None
    return file.metadata.num_rows, _iso(pa.scalar(lo, STAMP)), _iso(pa.scalar(hi, STAMP))


def _remove(path: Path) -> None:
    if not path.exists():
        return
    for f in sorted(path.rglob("*"), reverse=True):
        if f.is_dir():
            f.rmdir()
        else:
            f.chmod(0o644)
            f.unlink()
    path.rmdir()


def _version() -> str:
    from . import __version__
    return __version__


def check(folder: str | os.PathLike) -> list[str]:
    """Every way a folder differs from the spec, in plain words; empty when it is a valid paired recording."""
    folder = Path(folder)
    try:
        d = json.loads((folder / DESCRIPTION).read_text())
    except FileNotFoundError:
        return [f"no {DESCRIPTION}"]
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return [f"{DESCRIPTION} is not JSON: {e}"]
    if not isinstance(d, dict):
        return [f"{DESCRIPTION} does not hold a JSON object"]
    found = _check_description(d)
    if any(p.startswith("format") for p in found):
        return found
    found += _check_files(folder, d)
    return found


def _need(d: dict, key: str, kind: type | tuple, where: str, found: list[str]) -> Any:
    value = d.get(key)
    if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool:
        names = " or ".join(k.__name__ for k in (kind if isinstance(kind, tuple) else (kind,)))
        found.append(f"{where}{key} must be a {names.replace('str', 'text').replace('NoneType', 'null')}")
        return None
    return value


def _check_description(d: dict) -> list[str]:
    found: list[str] = []
    if d.get("format") != FORMAT:
        return [f"format must be {FORMAT!r}, not {d.get('format')!r}"]
    version = str(d.get("format_version", ""))
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or version.split(".")[0] != FORMAT_VERSION.split(".")[0]:
        return [f"format_version {version!r} is not one this reader takes ({FORMAT_VERSION.split('.')[0]}.x)"]
    newer = _parse_version(version) >= V02
    if not SLUG.match(str(d.get("id"))):
        found.append("id must be lowercase letters, digits and dashes")
    person = _need(d, "person", dict, "", found) or {}
    if not PSEUDONYM.match(str(person.get("pseudonym"))):
        found.append("person.pseudonym must be a short code (letters, digits, dot, dash, underscore; no spaces), never a name")
    if person.get("dominant_hand") not in (*_SPEC["hands"], None):
        found.append(f"person.dominant_hand must be one of {', '.join(_SPEC['hands'])}, or null")
    session = _need(d, "session", dict, "", found) or {}
    if session.get("kind") not in SESSION_KINDS:
        found.append(f"session.kind must be one of {', '.join(SESSION_KINDS)}")
    start, end = _parse_iso(session.get("start")), _parse_iso(session.get("end"))
    if not start or not end or end <= start:
        found.append("session.start and session.end must be UTC times like 2026-12-14T23:00:00Z, end after start")
    if not isinstance(session.get("tz_offset_min"), int) or isinstance(session.get("tz_offset_min"), bool):
        found.append("session.tz_offset_min must be a whole number of minutes")
    if "setting" in session and session["setting"] not in _SPEC["settings"]:
        found.append(f"session.setting must be one of {', '.join(_SPEC['settings'])}")
    if "protocol" in session and not _text(session["protocol"]):
        found.append("session.protocol must name the protocol, by an id or a URL")
    devices = _need(d, "devices", list, "", found) or []
    ids = [x.get("id") for x in devices if isinstance(x, dict)]
    if len(ids) != len(devices) or len(set(ids)) != len(ids):
        found.append("every device must be an object with an id of its own")
    for x in devices:
        if isinstance(x, dict):
            found += _check_device(x, newer)
    found += _check_references(d, devices)
    if len(devices) < 2:
        found.append("a recording needs the reference and at least one device beside it")
    clocks = _need(d, "clocks", list, "", found) or []
    clock_ids = [c.get("id") for c in clocks if isinstance(c, dict)]
    if len(set(clock_ids)) != len(clocks):
        found.append("every clock must be an object with an id of its own")
    for c in clocks:
        if isinstance(c, dict):
            where = f"clock {c.get('id')}: "
            if c.get("kind") not in CLOCK_KINDS:
                found.append(f"{where}kind must be one of {', '.join(CLOCK_KINDS)}")
            _need(c, "to_utc_ms", int, where, found)
    licence = _need(d, "licence", dict, "", found) or {}
    if not isinstance(licence.get("id"), str) or not licence["id"].strip():
        found.append("licence.id must name the licence, CC-BY-4.0 by default")
    consent = _need(d, "consent", dict, "", found) or {}
    if not isinstance(consent.get("public"), bool):
        found.append("consent.public must be true or false")
    if consent.get("basis") not in CONSENT_BASES:
        found.append(f"consent.basis must be one of {', '.join(CONSENT_BASES)}")
    streams = _need(d, "streams", list, "", found) or []
    sids = [s.get("id") for s in streams if isinstance(s, dict)]
    if len(sids) != len(streams) or len(set(sids)) != len(sids):
        found.append("every stream must be an object with an id of its own")
    by_id = {x.get("id"): x for x in devices if isinstance(x, dict)}
    for s in streams:
        if isinstance(s, dict):
            found += _check_stream(s, by_id, set(clock_ids), set(sids), version)
    return found


def _text(v: object) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _check_references(d: dict, devices: list) -> list[str]:
    roles = {x.get("id"): x.get("role") for x in devices if isinstance(x, dict)}
    refs = {i for i, role in roles.items() if role == "reference"}
    named = d.get("references")
    if named is None:
        if len(refs) != 1 or d.get("reference") not in refs:
            return ["exactly one device must have role reference, and reference must name it"]
        return []
    if not isinstance(named, dict) or not all(SLUG.match(str(k)) for k in named):
        return ["references must map each measure, in lowercase letters, digits and dashes, to a device"]
    found = [f"references.{m}: {v!r} is not a device whose role is reference" for m, v in named.items() if v not in refs]
    if d.get("reference") not in refs:
        found.append("reference must name a device whose role is reference")
    if refs - {d.get("reference"), *named.values()}:
        found.append("every device whose role is reference must be the reference or named in references")
    return found


def _check_device(x: dict, newer: bool) -> list[str]:
    found: list[str] = []
    where = f"device {x.get('id')}: "
    if not SLUG.match(str(x.get("id"))):
        found.append(f"{where}id must be lowercase letters, digits and dashes")
    annotation = x.get("form_factor") == "annotation"
    for key in ("model",) if annotation else ("model", "worn"):
        if not _text(x.get(key)):
            found.append(f"{where}{key} must be given")
    if "firmware" not in x or not isinstance(x["firmware"], (str, type(None))):
        found.append(f"{where}firmware must be given, as text or null when it is not known")
    if x.get("role") not in ROLES:
        found.append(f"{where}role must be one of {', '.join(ROLES)}")
    route = x.get("route")
    if not isinstance(route, dict) or not isinstance(route.get("name"), str) or not isinstance(route.get("tool"), str):
        found.append(f"{where}route must name the route its data came off by and the tool that fetched it")
    elif "tool_version" not in route or not isinstance(route["tool_version"], (str, type(None))):
        found.append(f"{where}route.tool_version must be given, as text or null when it is not known")
    elif annotation != (route["name"] == "annotated"):
        found.append(f"{where}a reference made by people has form_factor annotation and route name annotated, and only it")
    if "form_factor" in x and x["form_factor"] not in FORM_FACTORS:
        found.append(f"{where}form_factor must be one of {', '.join(FORM_FACTORS)}")
    placement = x.get("placement")
    if placement is None:
        if newer and not annotation:
            found.append(f"{where}placement must say where it was worn, from format 0.2.0")
    elif not isinstance(placement, dict) or placement.get("site") not in SITES:
        found.append(f"{where}placement.site must be one of {', '.join(SITES)}")
    else:
        if set(placement) - {"site", "side", "dominant", "detail"}:
            found.append(f"{where}placement holds only site, side, dominant and detail")
        if placement.get("side") not in (*SIDES, None):
            found.append(f"{where}placement.side must be left, right or null")
        if placement.get("dominant") not in (True, False, None):
            found.append(f"{where}placement.dominant must be true, false or null")
        if "detail" in placement and not isinstance(placement["detail"], str):
            found.append(f"{where}placement.detail must be words")
    sensors = x.get("sensors", [])
    sensor_ids = [s.get("id") for s in sensors if isinstance(s, dict)] if isinstance(sensors, list) else []
    if not isinstance(sensors, list) or len(sensor_ids) != len(sensors) or len(set(sensor_ids)) != len(sensor_ids) \
            or not all(SLUG.match(str(i)) for i in sensor_ids):
        found.append(f"{where}sensors must list each sensor once, with a lowercase id")
    else:
        bad = [s.get("kind") for s in sensors if s.get("kind") not in _SPEC["sensor_kinds"]]
        found += [f"{where}sensor kind {k!r} is not one of {', '.join(_SPEC['sensor_kinds'])}" for k in bad]
    return found


def _check_stream(s: dict, devices: dict, clocks: set, sids: set, version: str) -> list[str]:
    found: list[str] = []
    sid = s.get("id")
    where = f"stream {sid}: "
    if not STREAM_ID.match(str(sid)) or str(sid).split(".")[0] != s.get("device"):
        found.append(f"{where}id must be <device>.<name>, in lowercase letters, digits and dashes")
    kind = s.get("kind")
    if kind not in KINDS:
        return found + [f"{where}kind must be one of {', '.join(KINDS)}"]
    spec = KINDS[kind]
    if _parse_version(version) < _parse_version(spec["since"]):
        found.append(f"{where}kind {kind} arrived in format {spec['since']}, and this recording says {version}")
    newer = _parse_version(version) >= V02
    device = devices.get(s.get("device"))
    if device is None:
        found.append(f"{where}device {s.get('device')!r} is not among the devices")
    if s.get("clock") not in clocks:
        found.append(f"{where}clock {s.get('clock')!r} is not among the clocks")
    made = s.get("made_by")
    role = (device or {}).get("role")
    if not isinstance(made, dict) or made.get("kind") not in MADE_BY:
        found.append(f"{where}made_by.kind must be one of {', '.join(MADE_BY)}")
    elif made["kind"] == "algorithm":
        if not all(isinstance(made.get(k), str) and made[k] for k in ("name", "version")):
            found.append(f"{where}an algorithm's stream must name the algorithm and its version")
        if not isinstance(made.get("from"), list) or not made["from"] or not set(made["from"]) <= sids - {sid}:
            found.append(f"{where}an algorithm's stream must list the streams it was worked out from")
    elif (made["kind"] == "reference") != (role == "reference"):
        found.append(f"{where}made_by {made['kind']} does not fit a device whose role is {role}")
    if spec["units"] is not None and s.get("unit") not in spec["units"]:
        found.append(f"{where}unit must be one of {', '.join(spec['units'])}")
    if spec["columns"] == "channels":
        found += _check_channels(s, kind, spec, newer, where)
    timing = spec["timing"]
    if timing == "rate" and not _positive(s.get("rate_hz")):
        found.append(f"{where}rate_hz must be the nominal samples a second")
    if timing == "grain":
        if not _positive(s.get("grain_s")):
            found.append(f"{where}grain_s must be the seconds each value covers")
        if s.get("stamp") not in ("start", "end"):
            found.append(f"{where}stamp must say whether a value is stamped at the start or the end of what it covers")
    if "even" in s and (timing != "rate" or not isinstance(s["even"], bool)):
        found.append(f"{where}even must be true or false, on a sampled stream only")
    if "status_ok" in s and (not isinstance(s["status_ok"], list) or not all(isinstance(v, int) for v in s["status_ok"])):
        found.append(f"{where}status_ok must list the whole-number status codes that mark a good value")
    found += _check_stream_detail(s, kind, device or {}, newer, made, where)
    return found


def _check_channels(s: dict, kind: str, spec: dict, newer: bool, where: str) -> list[str]:
    found: list[str] = []
    chans = s.get("channels")
    names = [c.get("name") for c in chans if isinstance(c, dict)] if isinstance(chans, list) else []
    if not names or len(names) != len(chans) or len(set(names)) != len(names) or not all(CHANNEL.match(str(n)) for n in names):
        return [f"{where}channels must list each channel once with a lowercase name"]
    if any(n in ("t", "status") for n in names):
        found.append(f"{where}a channel may not be called t or status")
    if spec["units"] is None and not all(isinstance(c.get("unit"), str) for c in chans):
        found.append(f"{where}each channel must give its unit")
    if spec["units"] is None and s.get("unit") != "channels":
        found.append(f"{where}unit must be 'channels', with each channel's own unit beside it")
    for c in chans:
        if newer and "light" in c and c["light"] not in (*_SPEC["lights"], None):
            found.append(f"{where}channel {c['name']}: light must be one of {', '.join(_SPEC['lights'])}, or null")
        elif kind == "ppg" and newer and "light" not in c:
            found.append(f"{where}channel {c['name']}: light must say which light it reads, from format 0.2.0")
        if any(k in c and (isinstance(c[k], bool) or not isinstance(c[k], (str, int))) for k in ("led", "photodiode")):
            found.append(f"{where}channel {c['name']}: led and photodiode must be a name or a number")
    return found


def _check_stream_detail(s: dict, kind: str, device: dict, newer: bool, made: object, where: str) -> list[str]:
    found: list[str] = []
    sensors = {x.get("id") for x in device.get("sensors") or [] if isinstance(x, dict)}
    if "sensor" in s and s["sensor"] not in sensors:
        found.append(f"{where}sensor {s['sensor']!r} is not among its device's sensors")
    if "processing" in s and s["processing"] not in _SPEC["processing"]:
        found.append(f"{where}processing must be one of {', '.join(_SPEC['processing'])}")
    if "polarity" in s and (kind != "ppg" or s["polarity"] not in _SPEC["polarity"]):
        found.append(f"{where}polarity is for light streams, one of {', '.join(_SPEC['polarity'])}")
    if "range_g" in s and (kind != "motion" or not _positive(s["range_g"])):
        found.append(f"{where}range_g is for motion, the largest acceleration it reads in g")
    if "axes" in s and (kind not in ("motion", "gyro") or not _text(s["axes"])):
        found.append(f"{where}axes is for motion and gyro, a sentence giving the device's frame")
    scored = s.get("scored_by")
    if scored is not None and (kind != "sleep-stage" or not isinstance(scored, dict)
                               or scored.get("kind") not in _SPEC["scorers"]
                               or ("rules" in scored and not _text(scored["rules"]))
                               or ("scorers" in scored and not (isinstance(scored["scorers"], int) and scored["scorers"] >= 1))):
        found.append(f"{where}scored_by is for sleep stages: kind ({', '.join(_SPEC['scorers'])}), rules and how many scorers")
    elif scored is None and kind == "sleep-stage" and newer and isinstance(made, dict) and made.get("kind") == "reference":
        found.append(f"{where}a reference's sleep stages must say who scored them (scored_by), from format 0.2.0")
    if kind == "energy" and s.get("part") not in _SPEC["energy_parts"]:
        found.append(f"{where}part must say whether the energy is {' or '.join(_SPEC['energy_parts'])}")
    if kind == "label" and not _text(s.get("vocabulary")):
        found.append(f"{where}vocabulary must name the set its labels come from")
    if kind == "rating":
        scale = s.get("scale")
        if not _text(s.get("question")):
            found.append(f"{where}question must give the words the person was asked")
        if not isinstance(scale, dict) or not all(_number(scale.get(k)) for k in ("min", "max")) or scale["min"] >= scale["max"]:
            found.append(f"{where}scale must give the lowest and highest answer, min below max")
    return found


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _positive(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def _check_files(folder: Path, d: dict) -> list[str]:
    found: list[str] = []
    entries = [s for s in d.get("streams") or [] if isinstance(s, dict) and s.get("kind") in KINDS]
    listed = set()
    for s in entries:
        where = f"stream {s.get('id')}: "
        name = s.get("file")
        if name != f"{STREAMS}/{s.get('id')}.parquet":
            found.append(f"{where}file must be {STREAMS}/{s.get('id')}.parquet")
            continue
        listed.add(name)
        path = folder / name
        if not path.is_file():
            found.append(f"{where}{name} is missing")
            continue
        if sha256(path) != s.get("sha256"):
            found.append(f"{where}{name} has changed since it was written (its sha256 differs)")
        try:
            file = pq.ParquetFile(path)
            whole = file.read() if file.metadata.num_rows <= BATCH_ROWS else None
        except Exception as e:  # noqa: BLE001 - an unreadable file is a problem to report
            found.append(f"{where}{name} cannot be read as Parquet: {str(e).splitlines()[0]}")
            continue
        found += _check_table(s, whole) if whole is not None else _check_batches(s, file)
    present = {f"{STREAMS}/{p.name}" for p in (folder / STREAMS).iterdir()} if (folder / STREAMS).is_dir() else set()
    found += [f"{n} is not listed in {DESCRIPTION}" for n in sorted(present - listed)]
    extra = {p.name for p in folder.iterdir()} - {DESCRIPTION, STREAMS, ORIGINALS}
    found += [f"{n} does not belong in a recording folder" for n in sorted(extra)]
    for o in (d.get("source") or {}).get("originals") or []:
        path = folder / ORIGINALS / str(o.get("path", ""))
        if (folder / ORIGINALS).is_dir() and path.is_file() and sha256(path) != o.get("sha256"):
            found.append(f"{ORIGINALS}/{o.get('path')} differs from the sha256 the description gives")
    if entries and len(entries) == len(d.get("streams") or []) and d.get("digest") != digest(entries):
        found.append("digest does not match the streams' files")
    return found


BATCH_ROWS = 1 << 18


def _check_batches(s: dict, file: pq.ParquetFile) -> list[str]:
    """_check_table on BATCH_ROWS rows at a time of a file too long to hold (a night's light signal), with the rows,
    the order across batches and the first and last time checked over the whole file."""
    if found := _check_table({**s, "rows": 0}, file.schema_arrow.empty_table()):
        return found
    where, rows, lo, hi, prev, broken = f"stream {s.get('id')}: ", 0, None, None, None, False
    unordered, untimed = f"{where}the times are not in order", f"{where}a row has no time"
    for b in file.iter_batches(batch_size=BATCH_ROWS):
        table = pa.Table.from_batches([b])
        part, t = {**s, "rows": table.num_rows}, table["t"]
        if table.num_rows and not t.null_count:
            us = pc.cast(t, pa.int64()).to_numpy()
            part.update(first=_iso(pc.min(t)), last=_iso(pc.max(t)))
            broken |= prev is not None and us[0] < prev
            lo, hi, prev = min(lo, us.min()) if lo is not None else us.min(), max(hi, us.max()) if hi is not None else us.max(), us[-1]
        found += [f for f in _check_table(part, table) if f not in found]
        rows += table.num_rows
    if rows != s.get("rows"):
        found.insert(0, f"{where}the description says {s.get('rows')} rows, the file has {rows}")
    if untimed in found or unordered in found:
        return found
    if broken:
        return found + [unordered]
    if lo is not None and (s.get("first") != _iso(pa.scalar(int(lo), STAMP)) or s.get("last") != _iso(pa.scalar(int(hi), STAMP))):
        found.append(f"{where}first and last do not match the file's times")
    return found


def _check_table(s: dict, table: pa.Table) -> list[str]:
    where = f"stream {s.get('id')}: "
    try:
        want = columns(s)
    except (KeyError, TypeError):
        return []
    if table.column_names != list(want):
        return [f"{where}columns must be {list(want)}, the file has {table.column_names}"]
    found = [f"{where}column {n} must be {k}, the file has {table[n].type}" for n, k in want.items() if table[n].type != k]
    if found:
        return found
    if table.num_rows != s.get("rows"):
        found.append(f"{where}the description says {s.get('rows')} rows, the file has {table.num_rows}")
    t = table["t"]
    if t.null_count:
        found.append(f"{where}a row has no time")
    elif table.num_rows > 1 and (np.diff(pc.cast(t, pa.int64()).to_numpy()) < 0).any():
        found.append(f"{where}the times are not in order")
    elif table.num_rows and (s.get("first") != _iso(pc.min(t)) or s.get("last") != _iso(pc.max(t))):
        found.append(f"{where}first and last do not match the file's times")
    spec = KINDS[s["kind"]]
    if "status" not in want:
        nulls = [n for n in want if n != "t" and n not in spec["nullable"] and table[n].null_count]
        found += [f"{where}column {n} has empty values, which only a stream with status codes may have" for n in nulls]
    if spec["timing"] == "spans" and table.num_rows and pc.any(pc.less_equal(table["end"], table["t"])).as_py():
        found.append(f"{where}a span ends at or before it starts")
    for column, allowed in (("stage", STAGES), ("condition", _SPEC["conditions"]), ("event", _SPEC["respiratory_events"]),
                            ("rhythm", tuple(RHYTHMS))):
        if column in want and (bad := set(pc.unique(table[column]).to_pylist()) - set(allowed) - {None}):
            found.append(f"{where}{column} {sorted(map(str, bad))[0]!r} is not one of {', '.join(allowed)}")
    scale = s.get("scale")
    if s["kind"] == "rating" and isinstance(scale, dict) and table.num_rows:
        low, high = pc.min_max(table["value"]).values()
        if low.as_py() is not None and (low.as_py() < scale.get("min") or high.as_py() > scale.get("max")):
            found.append(f"{where}a rating falls outside the scale's {scale.get('min')} to {scale.get('max')}")
    if s["kind"] == "record":
        found += _check_records(table, where)
    for n, k in want.items():
        if k == F64 and table.num_rows and pc.any(pc.is_inf(table[n])).as_py():
            found.append(f"{where}column {n} holds an infinite value")
    return found


def _check_records(table: pa.Table, where: str) -> list[str]:
    """Each row's type is in types.yaml and is laid out by its shape: a sample at t; an interval from t to end; a daily
    value on its local date, with t when the device gave it."""
    rows = table.select(["t", "end", "date", "type", "value", "unit", "attrs"]).to_pylist()
    found: list[str] = []
    for i, r in enumerate(rows):
        at = f"{where}row {i} ({r['type']}): "
        if r["type"] not in RECORD_TYPES:
            found.append(f"{at}not a type in types.yaml")
            continue
        shape, unit = RECORD_TYPES[r["type"]]
        if r["unit"] != unit:
            found.append(f"{at}unit must be {unit}")
        if (r["end"] is not None) != (shape == "interval") or (r["date"] is not None) != (shape == "daily"):
            found.append(f"{at}" + {"sample": "a sample row has no end and no date", "interval": "an interval row has "
                                    "an end and no date", "daily": "a daily row has a date and no end"}[shape])
        elif shape == "interval" and r["end"] <= r["t"]:
            found.append(f"{at}ends at or before it starts")
        if r["value"] is None and shape != "interval":
            found.append(f"{at}only an interval may have no value")
        if r["attrs"] is not None and not isinstance(_json_or_none(r["attrs"]), dict):
            found.append(f"{at}attrs must be a JSON object")
        if len(found) >= 20:
            return found + [f"{where}and perhaps more rows after these"]
    return found


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2 or args[0] != "check":
        print("usage: python -m bodydata.recording check <folder> [<folder>...]", file=sys.stderr)
        return 2
    bad = 0
    for folder in args[1:]:
        found = check(folder)
        bad += bool(found)
        print(f"{folder}: " + ("a valid paired recording" if not found else "not valid:\n  - " + "\n  - ".join(found)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
