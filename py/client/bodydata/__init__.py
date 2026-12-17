"""Read a Body Data Standard record as pandas DataFrames: a downloaded zip, or a selftrials handle fetched with a token.

    import bodydata
    record = bodydata.open("record.zip")
    glucose = record.samples("glucose")
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import IO, Any

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .spec import SHAPES, SPEC_VERSION, SpecError, arrow_schema, problems

__version__ = "0.1.0"
__all__ = ["open", "Record", "SpecError", "DownloadError", "SPEC_VERSION", "DEFAULT_URL", "__version__"]

DEFAULT_URL = "https://selftrials.com"
_HANDLE = re.compile(r"@?([A-Za-z0-9][A-Za-z0-9._-]*)")


class DownloadError(OSError):
    """The record could not be fetched from the site."""


def open(source: str | os.PathLike, token: str | None = None, *, base_url: str | None = None) -> Record:
    """Open a record from a downloaded zip's path, a handle ("maya" or "@maya") or a URL.

    A handle or URL is fetched with `token` (else $SELFTRIALS_TOKEN) as a Bearer token, from `base_url`
    (else $SELFTRIALS_URL, else https://selftrials.com).
    """
    if isinstance(source, os.PathLike):
        return Record(zipfile.ZipFile(source), origin=os.fspath(source))
    if not isinstance(source, str):
        raise TypeError(f"source must be a path, handle or URL, not {type(source).__name__}")
    if source.startswith(("http://", "https://")):
        return _fetch(source, token)
    handle = _HANDLE.fullmatch(source)
    if handle and not source.endswith(".zip") and not Path(source).exists():
        base = (base_url or os.environ.get("SELFTRIALS_URL") or DEFAULT_URL).rstrip("/")
        return _fetch(f"{base}/{urllib.parse.quote(handle.group(1))}/data/record.zip", token)
    return Record(zipfile.ZipFile(source), origin=source)


def _fetch(url: str, token: str | None) -> Record:
    token = token or os.environ.get("SELFTRIALS_TOKEN")
    parts = urllib.parse.urlsplit(url)
    if token and parts.scheme != "https" and not _private(parts.hostname or ""):
        raise DownloadError(f"Refusing to send a token over plain http to {parts.hostname}; use an https address, "
                            "or a private one such as your own machine or tailnet.")
    request = urllib.request.Request(url, headers={"Accept": "application/zip", "User-Agent": f"selftrials-python/{__version__}"})
    if token:
        # Unredirected, so a redirect to another host (a storage link, say) never carries the token.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    body: IO[bytes] = tempfile.TemporaryFile()
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            shutil.copyfileobj(response, body)
        return Record(zipfile.ZipFile(body), origin=url)
    except urllib.error.HTTPError as e:
        body.close()
        final = e.geturl() or url
        if final != url:
            raise DownloadError(f"{url} redirected to {final}, which answered HTTP {e.code}; "
                                "the token is never sent on to a redirect.") from None
        raise DownloadError(_http_message(e.code, url, bool(token))) from None
    except urllib.error.URLError as e:
        body.close()
        raise DownloadError(f"Could not reach {url}: {e.reason}") from None
    except zipfile.BadZipFile:
        body.close()
        raise DownloadError(f"{url} did not return a record zip.") from None


def _private(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def _http_message(code: int, url: str, had_token: bool) -> str:
    if code == 401:
        return (f"{url} wants a token: pass token=... or set SELFTRIALS_TOKEN." if not had_token
                else f"{url} did not accept the token; it may have been revoked or mistyped.")
    if code == 403:
        return f"The token may not download {url}: it needs the download scope and must belong to the record's owner."
    if code == 429:
        return f"{url} allows only a few downloads an hour; try again later."
    if code == 404:
        return f"No record at {url}. Check the handle, or pass base_url for another site."
    return f"{url} answered HTTP {code}."


class Record:
    """One person's record. Every method returns a pandas DataFrame in the type's canonical unit, with timestamps
    as tz-aware UTC beside the local `tz_offset_min`. A shape the record has no file for gives an empty frame."""

    def __init__(self, archive: zipfile.ZipFile, origin: str = "record"):
        self._zip, self.origin = archive, origin
        self._tables: dict[str, pa.Table | None] = {}
        try:
            self.manifest: dict[str, Any] = json.loads(archive.read("manifest.json"))
        except KeyError:
            archive.close()
            raise SpecError(f"{origin} has no manifest.json, so it is not a Body Data Standard record.") from None
        try:
            _check_version(self.manifest.get("spec_version"), origin)
        except SpecError:
            archive.close()
            raise

    def __repr__(self) -> str:
        files = self.manifest.get("files") or {}
        rows = ", ".join(f"{shape} {f.get('rows', '?')}" for shape, f in files.items())
        return f"<bodydata.Record {self.manifest.get('handle', '?')} spec {self.manifest.get('spec_version')}: {rows}>"

    def __enter__(self) -> Record:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._zip.close()

    def types(self, shape: str | None = None) -> list[str]:
        """The types the record holds, from its manifest, optionally for one shape; for "annotation", its tags."""
        files = self.manifest.get("files") or {}
        wanted = [shape] if shape else [s for s in files if s != "annotation"]
        found = {t for s in wanted for t in (files.get(s) or {}).get("types") or []}
        return sorted(found)

    def samples(self, type: str | None = None) -> pd.DataFrame:
        """Point readings (`glucose`, `hr`, `weight`...): t, tz_offset_min, type, value, unit, source, device."""
        return self._frame("sample", type)

    def intervals(self, type: str | None = None) -> pd.DataFrame:
        """Spans with a start and an end (`sleep.stage.deep`, `workout`, `steps`...); attrs is a JSON string."""
        return self._frame("interval", type)

    def daily(self, type: str | None = None) -> pd.DataFrame:
        """One value a day per source (`sleep.duration`, `hr.resting`...); date is the local calendar date."""
        return self._frame("daily", type)

    def annotations(self) -> pd.DataFrame:
        """Tags a person logged for a day, such as `alcohol` or a protocol's adherence."""
        return self._frame("annotation")

    def results(self, marker: str | None = None) -> pd.DataFrame:
        """Lab results (`lab.hba1c`...). Only the record's owner with the labs permission gets them."""
        return self._frame("result", marker)

    def validate(self) -> None:
        """Raise SpecError listing every way the record's files differ from the spec; return None when they match."""
        files = self.manifest.get("files") or {}
        found = []
        for shape, entry in files.items():
            if shape not in SHAPES:
                found.append(f"manifest names an unknown shape '{shape}'")
                continue
            table = self._table(shape)
            if table is None:
                found.append(f"{shape}: {entry.get('file')} is missing from the zip")
                continue
            found += problems(shape, table)
            if entry.get("rows") is not None and entry["rows"] != table.num_rows:
                found.append(f"{shape}: manifest says {entry['rows']} rows, the file has {table.num_rows}")
            column = "tag" if shape == "annotation" else "type"
            if column in table.schema.names and entry.get("types") is not None:
                actual = set(pc.unique(table[column]).to_pylist())
                if actual != set(entry["types"]):
                    found.append(f"{shape}: manifest types {sorted(entry['types'])} differ from the file's {sorted(actual)}")
        if found:
            raise SpecError(f"{self.origin} does not match spec {SPEC_VERSION}:\n  - " + "\n  - ".join(found))

    def _table(self, shape: str) -> pa.Table | None:
        if shape not in self._tables:
            entry = (self.manifest.get("files") or {}).get(shape)
            name = entry.get("file", f"{shape}.parquet") if entry else None
            try:
                self._tables[shape] = pq.read_table(pa.BufferReader(self._zip.read(name))) if name else None
            except KeyError:
                self._tables[shape] = None
        return self._tables[shape]

    def _frame(self, shape: str, type: str | None = None) -> pd.DataFrame:
        table = self._table(shape)
        table = arrow_schema(shape, loose=True).empty_table() if table is None else _conform(shape, table, self.origin)
        if type is not None:
            table = table.filter(pc.equal(table["type"], type))
        return table.to_pandas(types_mapper=_PANDAS.get)


_PANDAS = {pa.int16(): pd.Int16Dtype()}


def _conform(shape: str, table: pa.Table, origin: str) -> pa.Table:
    """Cast each spec column to its spec type, so a file written with ms timestamps or int32 offsets still reads
    the same; a timestamp with no zone is taken as UTC. validate() still reports the difference."""
    columns, fields = [], []
    for field in arrow_schema(shape, loose=True):
        if field.name not in table.schema.names:
            raise SpecError(f"{origin}: {shape} has no '{field.name}' column; run validate() for every difference.")
        columns.append(table[field.name].cast(field.type))
        fields.append(field)
    for name in table.schema.names:
        if name not in arrow_schema(shape).names:
            columns.append(table[name])
            fields.append(table.schema.field(name))
    return pa.Table.from_arrays(columns, schema=pa.schema(fields))


def _check_version(found: object, origin: str) -> None:
    ours = int(SPEC_VERSION.split(".")[0])
    if not isinstance(found, str) or not re.fullmatch(r"\d+\.\d+\.\d+", found):
        raise SpecError(f"{origin} has no readable spec_version in its manifest (found {found!r}).")
    major = int(found.split(".")[0])
    if major > ours:
        raise SpecError(f"{origin} is in Body Data Standard {found}, newer than the {ours}.x this bodydata {__version__} "
                        f"reads. Upgrade it: pip install -U bodydata")
    if major < ours:
        raise SpecError(f"{origin} is in Body Data Standard {found}, older than the {ours}.x this bodydata {__version__} "
                        f"reads. Download the record again, or install a bodydata release that reads {major}.x.")
