"""One worksheet of an .xlsx workbook, a row at a time: `sheet_rows(path, sheet)` yields each non-empty row's cell texts and
never holds the sheet. It reads a study's workbook pinned by sha256 (population.py) and a member's own MacroFactor export
in that member's import job. These caps are hygiene against a damaged or odd file, not a barrier against one built to break it."""

from __future__ import annotations

import posixpath
import re
import struct
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from xml.parsers import expat

MAX_ROWS = 250_000  # rows, empty ones and those a row number skips over included
MAX_CELLS = 1_024  # cells in one row, and the last column a cell may name
MAX_TEXT = 32_767  # characters in one cell, a spreadsheet program's own limit
MAX_STRINGS = 200_000  # shared strings, which are the one table kept whole
MAX_SHEET_BYTES = 16_000_000  # the worksheet part, unpacked
MAX_DEPTH = 16  # elements open at once, in any part
MAX_STRINGS_BYTES = 16_000_000  # the shared strings part, unpacked
MAX_SMALL_BYTES = 1_000_000  # the workbook and its relationships, unpacked
MAX_PARTS = 1_000  # entries in the archive's index
MAX_INDEX_BYTES = 1_000_000  # the archive's index itself, which zipfile reads whole
CHUNK = 16_384

_EOCD = b"PK\x05\x06"
_ZIP64_LOCATOR = b"PK\x06\x07"
_PACKINGS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
_PACKING_NAMES = {zipfile.ZIP_BZIP2: "bzip2", zipfile.ZIP_LZMA: "LZMA"}
_COLUMN = re.compile(r"([A-Z]{1,3})(\d*)")


def _local(name: str) -> str:
    return name.rsplit(":", 1)[-1]


def _column(ref: str) -> int:
    """A cell reference's column, from 1 (`A`)."""
    m = _COLUMN.fullmatch(ref)
    if not m:
        raise ValueError(f"a cell names a position that isn’t one: {ref[:20]!r}")
    n = 0
    for ch in m.group(1):
        n = n * 26 + ord(ch) - 64
    return n


def _check_index(path: Path) -> None:
    """Refuses an archive whose index lists more parts, or is larger, than a workbook needs, before zipfile reads it."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 65_557))
        tail = f.read()
    at = tail.rfind(_EOCD)
    if at < 0 or at + 22 > len(tail):
        raise ValueError(f"{path.name} isn’t a spreadsheet: it isn’t a zip archive")
    count, index_size = struct.unpack_from("<HI", tail, at + 10)
    if at >= 20 and tail[at - 20:at - 16] == _ZIP64_LOCATOR:
        raise ValueError(f"{path.name} has a ZIP64 end record, which no workbook this size needs")
    if count == 0xFFFF or index_size == 0xFFFFFFFF:
        raise ValueError(f"{path.name} is a ZIP64 archive, which no workbook this size needs")
    if count > MAX_PARTS:
        raise ValueError(f"the archive lists more than {MAX_PARTS:,} parts")
    if index_size > MAX_INDEX_BYTES:
        raise ValueError(f"the archive’s index is larger than {MAX_INDEX_BYTES:,} bytes")


def _parser(start: Callable, end: Callable, text: Callable) -> expat.XMLParserType:
    p = expat.ParserCreate()
    p.buffer_text = True
    depth = [0]

    def refuse(*_args):
        raise ValueError("a part declares a DOCTYPE or an entity, which no workbook needs")

    def opened(name, attrs):
        depth[0] += 1
        if depth[0] > MAX_DEPTH:
            raise ValueError(f"a part has elements nested deeper than {MAX_DEPTH}")
        start(name, attrs)

    def closed(name):
        depth[0] -= 1
        end(name)

    p.StartDoctypeDeclHandler = refuse
    p.EntityDeclHandler = refuse
    p.ExternalEntityRefHandler = refuse
    p.StartElementHandler = opened
    p.EndElementHandler = closed
    p.CharacterDataHandler = text
    return p


class _Book:
    def __init__(self, path: Path):
        _check_index(path)
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError, EOFError, ValueError) as e:
            raise ValueError(f"{path.name} isn’t a spreadsheet: {e}") from None
        for info in self.zip.infolist():
            if info.compress_type not in _PACKINGS:
                self.zip.close()
                raise ValueError(f"{info.filename} is packed with {_PACKING_NAMES.get(info.compress_type, f'method {info.compress_type}')}, which no workbook needs")
        self.names = set(self.zip.namelist())

    def close(self) -> None:
        self.zip.close()

    def feed(self, part: str, parser: expat.XMLParserType, cap: int) -> Iterator[None]:
        """Unpacks `part` into `parser` a chunk at a time, yielding after each, and refuses it past `cap` bytes."""
        if part not in self.names:
            raise ValueError(f"the workbook has no {part}")
        info = self.zip.getinfo(part)
        if info.file_size > cap:
            raise ValueError(f"{part} unpacks to more than {cap:,} bytes")
        read = 0
        try:
            with self.zip.open(info) as f:
                while chunk := f.read(CHUNK):
                    read += len(chunk)
                    if read > cap:
                        raise ValueError(f"{part} unpacks to more than {cap:,} bytes")
                    parser.Parse(chunk, False)
                    yield
            parser.Parse(b"", True)
        except expat.ExpatError as e:
            raise ValueError(f"{part} isn’t well-formed XML: {expat.errors.messages[e.code]}") from None
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError, RuntimeError) as e:
            raise ValueError(f"{part} is damaged: {e}") from None

    def read_all(self, part: str, parser: expat.XMLParserType, cap: int) -> None:
        for _ in self.feed(part, parser, cap):
            pass

    def related(self, rels: str, base: str) -> dict[str, tuple[str, str]]:
        """A relationships part's targets by id, each as its part's name and the relationship's type."""
        out: dict[str, tuple[str, str]] = {}

        def start(name, attrs):
            if _local(name) == "Relationship" and attrs.get("Id") and attrs.get("Target"):
                target = attrs["Target"]
                path = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(base, target))
                out[attrs["Id"]] = (path, attrs.get("Type", ""))

        self.read_all(rels, _parser(start, lambda _n: None, lambda _t: None), MAX_SMALL_BYTES)
        return out

    def sheet_part(self, sheet: str | None) -> tuple[str, str | None]:
        """The named sheet's part, or the first sheet's, and the shared strings' part when the workbook has one."""
        if "xl/workbook.xml" not in self.names:
            raise ValueError("the archive has no xl/workbook.xml, so it isn’t a workbook")
        sheets: list[tuple[str, str]] = []

        def start(name, attrs):
            if _local(name) == "sheet":
                rid = next((v for k, v in attrs.items() if _local(k) == "id"), None)
                if rid and len(sheets) < MAX_PARTS:
                    sheets.append((attrs.get("name", ""), rid))

        self.read_all("xl/workbook.xml", _parser(start, lambda _n: None, lambda _t: None), MAX_SMALL_BYTES)
        rels = self.related("xl/_rels/workbook.xml.rels", "xl")
        chosen = next((rid for name, rid in sheets if sheet is None or name == sheet), None)
        if chosen is None or chosen not in rels:
            raise ValueError(f"the workbook has no sheet named {sheet!r}" if sheet is not None else "the workbook has no sheet")
        strings = next((path for path, kind in rels.values() if kind.endswith("/sharedStrings")), None)
        return rels[chosen][0], strings

    def shared_strings(self, part: str | None) -> list[str]:
        """Every shared string, a rich string's runs joined and its phonetic reading left out."""
        if part is None or part not in self.names:
            return []
        out: list[str] = []
        state = {"si": False, "t": False, "rph": 0}
        held: list[str] = []
        size = [0]

        def start(name, _attrs):
            tag = _local(name)
            if tag == "si":
                state["si"] = True
                held.clear()
                size[0] = 0
            elif tag == "rPh":
                state["rph"] += 1
            elif tag == "t" and state["si"] and not state["rph"]:
                state["t"] = True

        def end(name):
            tag = _local(name)
            if tag == "si":
                if len(out) >= MAX_STRINGS:
                    raise ValueError(f"the workbook holds more than {MAX_STRINGS:,} shared strings")
                out.append("".join(held))
                held.clear()
                state["si"] = False
            elif tag == "rPh":
                state["rph"] -= 1
            elif tag == "t":
                state["t"] = False

        def text(data):
            if state["t"]:
                size[0] += len(data)
                if size[0] > MAX_TEXT:
                    raise ValueError(f"a shared string is longer than {MAX_TEXT:,} characters")
                held.append(data)

        self.read_all(part, _parser(start, end, text), MAX_STRINGS_BYTES)
        return out


class _Rows:
    """The worksheet's parser: each finished row waits in `done` until the reader takes it."""

    def __init__(self, strings: list[str]):
        self.strings = strings
        self.done: deque[list[str]] = deque()
        self.rows = 0
        self.row: dict[int, str] | None = None
        self.cells = 0
        self.at = 0
        self.cell: dict[str, str] | None = None
        self.text: list[str] = []
        self.size = 0
        self.taking = False
        self.inline = False
        self.phonetic = 0
        self.parser = _parser(self.start, self.end, self.chars)

    def start(self, name, attrs):
        tag = _local(name)
        if tag == "row":
            self.rows += 1
            numbered = attrs.get("r")
            if numbered is not None:
                if not numbered.isdigit():
                    raise ValueError(f"a row is numbered {numbered[:20]!r}")
                self.rows = max(self.rows, int(numbered))
            if self.rows > MAX_ROWS:
                raise ValueError(f"the sheet holds more than {MAX_ROWS:,} rows")
            self.row, self.cells, self.at = {}, 0, 0
        elif tag == "c" and self.row is not None:
            self.cells += 1
            if self.cells > MAX_CELLS:
                raise ValueError(f"a row holds more than {MAX_CELLS:,} cells")
            ref = attrs.get("r")
            self.at = _column(ref) if ref else self.at + 1
            if self.at > MAX_CELLS:
                raise ValueError(f"a cell lies past column {MAX_CELLS:,}")
            self.cell, self.text, self.size = attrs, [], 0
        elif tag == "rPh":
            self.phonetic += 1
        elif self.cell is not None and (tag == "v" or (tag == "t" and self.inline and not self.phonetic)):
            self.taking = True
        elif tag == "is":
            self.inline = True

    def chars(self, data):
        if self.taking:
            self.size += len(data)
            if self.size > MAX_TEXT:
                raise ValueError(f"a cell longer than {MAX_TEXT:,} characters")
            self.text.append(data)

    def end(self, name):
        tag = _local(name)
        if tag in ("v", "t"):
            self.taking = False
        elif tag == "rPh":
            self.phonetic -= 1
        elif tag == "is":
            self.inline = False
        elif tag == "c" and self.cell is not None and self.row is not None:
            value = self.value(self.cell.get("t", "n"), "".join(self.text))
            if value:
                self.row[self.at] = value
            self.cell, self.text = None, []
        elif tag == "row" and self.row is not None:
            if self.row:
                last = max(self.row)
                self.done.append([self.row.get(i, "") for i in range(1, last + 1)])
            self.row = None

    def value(self, kind: str, raw: str) -> str:
        if kind == "s":
            if not raw.strip().isdigit():
                return ""
            i = int(raw)
            if i >= len(self.strings):
                raise ValueError(f"a cell names shared string {i}, which the workbook doesn’t hold")
            return self.strings[i]
        if kind == "b":
            return {"1": "TRUE", "0": "FALSE"}.get(raw.strip(), raw)
        return raw


def sheet_rows(path: Path | str, sheet: str | None = None) -> Iterator[list[str]]:
    """Each non-empty row of the sheet named `sheet` (or the workbook's first), in order, its cells' texts from column A
    to its last cell, an empty cell as "". A number is its text as stored ("8.0399999999999991"), a true or false cell
    "TRUE" or "FALSE"."""
    path = Path(path)
    book = _Book(path)
    try:
        part, strings_part = book.sheet_part(sheet)
        rows = _Rows(book.shared_strings(strings_part))
        for _ in book.feed(part, rows.parser, MAX_SHEET_BYTES):
            while rows.done:
                yield rows.done.popleft()
        while rows.done:
            yield rows.done.popleft()
    finally:
        book.close()
