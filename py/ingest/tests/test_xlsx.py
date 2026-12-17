"""The workbook reader's hygiene. The gate on what it reads is the sha256 a study's registration pins (population.py
refuses any other file before this reader sees it); these caps and refusals only keep a damaged or odd file from
running long, and none of them is a barrier against a file built to break it."""

import io
import struct
import subprocess
import sys
import tracemalloc
import zipfile
from pathlib import Path

import pytest

from selftrials_ingest import xlsx
from selftrials_ingest.xlsx import sheet_rows

M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def workbook_parts(sheets: dict[str, str], strings: list[str] | None = None, rich: dict[int, list[str]] | None = None) -> dict[str, str]:
    """A workbook's parts as a spreadsheet program writes them: its sheets by name, and its shared strings."""
    listed = "".join(f'<sheet name="{name}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, name in enumerate(sheets))
    rels = "".join(f'<Relationship Id="rId{i + 1}" Type="{REL}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(sheets)))
    parts = {
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{M}" xmlns:r="{REL}"><sheets>{listed}</sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{PKG}">{rels}'
                                      f'<Relationship Id="rIdS" Type="{REL}/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
    }
    for i, body in enumerate(sheets.values()):
        parts[f"xl/worksheets/sheet{i + 1}.xml"] = f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{M}"><sheetData>{body}</sheetData></worksheet>'
    if strings is not None:
        items = []
        for i, s in enumerate(strings):
            runs = (rich or {}).get(i)
            items.append(f"<si>{''.join(f'<r><rPr><b/></rPr><t>{r}</t></r>' for r in runs)}<rPh><t>ignored</t></rPh></si>" if runs else f"<si><t>{s}</t></si>")
        parts["xl/sharedStrings.xml"] = f'<sst xmlns="{M}" count="{len(strings)}">{"".join(items)}</sst>'
    return parts


def write(path: Path, parts: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return path


def book(tmp_path: Path, body: str, strings: list[str] | None = None, **kw) -> Path:
    return write(tmp_path / "book.xlsx", workbook_parts({"Sheet1": body}, strings, **kw))


def c(ref: str, v: str, t: str | None = None) -> str:
    return f'<c r="{ref}"{f" t={chr(34)}{t}{chr(34)}" if t else ""}><v>{v}</v></c>'


# ── an ordinary workbook ──────────────────────────────────────────────────────────────────────────────────────────────


def test_reads_each_row_in_order_with_shared_inline_numeric_and_boolean_cells(tmp_path):
    body = (
        f'<row r="1">{c("A1", "0", "s")}{c("B1", "1", "s")}{c("C1", "2", "s")}</row>'
        f'<row r="2">{c("A2", "1000131")}{c("B2", "-28")}<c r="C2" t="inlineStr"><is><t>Box Breathing</t></is></c></row>'
        f'<row r="3">{c("A3", "1000131")}<c r="C3" t="b"><v>1</v></c><c r="D3"><f>SUM(A1)</f><v>8.0399999999999991</v></c></row>'
        '<row r="4"/>'
        f'<row r="5"><c><v>7</v></c><c t="str"><v>made by a formula</v></c><c r="E5" t="e"><v>#N/A</v></c></row>'
    )
    path = book(tmp_path, body, ["ScrSubjectID", "Days from  Round1 Day1", "Round 1 Exercise"])
    assert list(sheet_rows(path)) == [
        ["ScrSubjectID", "Days from  Round1 Day1", "Round 1 Exercise"],
        ["1000131", "-28", "Box Breathing"],
        ["1000131", "", "TRUE", "8.0399999999999991"],
        ["7", "made by a formula", "", "", "#N/A"],
    ]


def test_joins_the_runs_of_a_rich_shared_string_and_skips_its_phonetic_reading(tmp_path):
    path = book(tmp_path, f'<row r="1">{c("A1", "0", "s")}</row>', ["Hours of Sleep"], rich={0: ["Hours ", "of Sleep"]})
    assert list(sheet_rows(path)) == [["Hours of Sleep"]]


def test_an_inline_string_also_drops_its_phonetic_reading(tmp_path):
    cell = '<c r="A1" t="inlineStr"><is><r><t>Box </t></r><r><t>Breathing</t></r><rPh sb="0" eb="1"><t>ignored</t></rPh></is></c>'
    assert list(sheet_rows(book(tmp_path, f'<row r="1">{cell}</row>'))) == [["Box Breathing"]]


def test_reads_the_sheet_it_is_asked_for_by_name_and_refuses_one_the_workbook_lacks(tmp_path):
    path = write(tmp_path / "two.xlsx", workbook_parts({"Notes": f'<row r="1">{c("A1", "1")}</row>', "Data": f'<row r="1">{c("A1", "2")}</row>'}))
    assert list(sheet_rows(path)) == [["1"]]
    assert list(sheet_rows(path, "Data")) == [["2"]]
    with pytest.raises(ValueError, match="no sheet named 'Missing'"):
        list(sheet_rows(path, "Missing"))


def test_yields_a_row_before_it_has_read_the_rest_of_the_sheet(tmp_path):
    rows = "".join(f'<row r="{i}">{c(f"A{i}", str(i))}</row>' for i in range(1, 2_001))
    path = book(tmp_path, rows + "<row><c><v>unclosed")
    got = sheet_rows(path)
    assert next(got) == ["1"]
    with pytest.raises(ValueError, match="isn’t well-formed"):
        list(got)


# ── what it refuses ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_refuses_a_file_that_is_not_a_workbook(tmp_path):
    (tmp_path / "words.xlsx").write_text("not a zip at all")
    with pytest.raises(ValueError, match="isn’t a spreadsheet"):
        list(sheet_rows(tmp_path / "words.xlsx"))
    no_book = write(tmp_path / "empty.xlsx", {"docProps/app.xml": "<x/>"})
    with pytest.raises(ValueError, match="has no xl/workbook.xml"):
        list(sheet_rows(no_book))


@pytest.mark.parametrize("method, named", [(zipfile.ZIP_BZIP2, "bzip2"), (zipfile.ZIP_LZMA, "LZMA")])
def test_refuses_a_part_packed_any_way_but_stored_or_deflated_before_unpacking_any(tmp_path, method, named):
    # The index says 1,000 bytes, and bzip2 or LZMA would unpack far more before any cap could look.
    path = tmp_path / "lie.xlsx"
    with zipfile.ZipFile(path, "w", method) as z:
        for name, data in workbook_parts({"Sheet1": ""}).items():
            z.writestr(name, data)
        with z.open("xl/worksheets/sheet2.xml", "w") as f:
            f.write(b"<worksheet>" + b" " * 8_000_000 + b"</worksheet>")
    lied = bytearray(path.read_bytes())
    cd = lied.rfind(b"PK\x01\x02")
    struct.pack_into("<I", lied, cd + 24, 1_000)
    path.write_bytes(bytes(lied))
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match=f"packed with {named}"):
            list(sheet_rows(path))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000


@pytest.mark.parametrize("part", ["xl/worksheets/sheet1.xml", "xl/sharedStrings.xml", "xl/workbook.xml"])
def test_refuses_nesting_deeper_than_sixteen_in_any_part(tmp_path, part):
    parts = workbook_parts({"Sheet1": f'<row r="1">{c("A1", "0", "s")}</row>'}, ["a"])
    nested = "<a>" * 17 + "</a>" * 17
    parts[part] = parts[part].replace("</sheetData>", nested + "</sheetData>").replace("</sst>", nested + "</sst>").replace("</workbook>", nested + "</workbook>")
    with pytest.raises(ValueError, match="nested deeper than 16"):
        list(sheet_rows(write(tmp_path / "deep.xlsx", parts)))
    deep_cell = f'<row r="1"><c r="A1">{"<a>" * 100_000}{"</a>" * 100_000}<v>1</v></c></row>'
    with pytest.raises(ValueError, match="nested deeper than 16"):
        list(sheet_rows(book(tmp_path, deep_cell)))


def test_refuses_an_archive_with_a_zip64_end_record(tmp_path):
    # Past 65,535 parts zipfile writes a ZIP64 end record; the plain one then claims three parts and a 200-byte index,
    # which the ZIP64 record overrides.
    path = tmp_path / "zip64.xlsx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for name, data in workbook_parts({"Sheet1": f'<row>{c("A1", "1")}</row>'}).items():
            z.writestr(name, data)
        for i in range(65_536):
            z.writestr(f"p/{i}", b"")
    data = bytearray(path.read_bytes())
    end = data.rfind(b"PK\x05\x06")
    assert data[end - 20:end - 16] == b"PK\x06\x07"
    struct.pack_into("<HHI", data, end + 8, 3, 3, 200)
    path.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="ZIP64"):
        list(sheet_rows(path))


def test_refuses_a_doctype_or_entity_in_any_part(tmp_path):
    bomb = '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
    parts = workbook_parts({"Sheet1": f'<row r="1">{c("A1", "1")}</row>'})
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace('?>', "?>" + bomb, 1)
    with pytest.raises(ValueError, match="declares a DOCTYPE"):
        list(sheet_rows(write(tmp_path / "bomb.xlsx", parts)))


def test_refuses_rows_past_the_cap_counting_empty_ones_and_a_row_numbered_past_it(tmp_path, monkeypatch):
    monkeypatch.setattr(xlsx, "MAX_ROWS", 50)
    with pytest.raises(ValueError, match="more than 50 rows"):
        list(sheet_rows(book(tmp_path, "<row/>" * 51)))
    assert list(sheet_rows(book(tmp_path, "<row/>" * 49 + f"<row>{c('A50', '1')}</row>"))) == [["1"]]
    with pytest.raises(ValueError, match="more than 50 rows"):
        list(sheet_rows(book(tmp_path, f'<row r="51">{c("A51", "1")}</row>')))


def test_refuses_a_row_of_too_many_cells_or_a_cell_past_the_last_column(tmp_path, monkeypatch):
    monkeypatch.setattr(xlsx, "MAX_CELLS", 10)
    with pytest.raises(ValueError, match="more than 10 cells"):
        list(sheet_rows(book(tmp_path, "<row>" + "<c><v>1</v></c>" * 11 + "</row>")))
    with pytest.raises(ValueError, match="past column 10"):
        list(sheet_rows(book(tmp_path, f'<row>{c("K1", "1")}</row>')))
    assert list(sheet_rows(book(tmp_path, f'<row>{c("J1", "1")}</row>'))) == [[""] * 9 + ["1"]]


def test_refuses_a_cell_longer_than_a_spreadsheet_allows(tmp_path):
    with pytest.raises(ValueError, match="cell longer than 32,767 characters"):
        list(sheet_rows(book(tmp_path, f'<row><c t="inlineStr"><is><t>{"x" * 32_768}</t></is></c></row>')))


def test_refuses_a_shared_string_the_table_doesnt_hold_and_more_strings_than_the_cap(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="shared string 3"):
        list(sheet_rows(book(tmp_path, f'<row>{c("A1", "3", "s")}</row>', ["a", "b"])))
    monkeypatch.setattr(xlsx, "MAX_STRINGS", 2)
    with pytest.raises(ValueError, match="more than 2 shared strings"):
        list(sheet_rows(book(tmp_path, f'<row>{c("A1", "0", "s")}</row>', ["a", "b", "c"])))


def test_refuses_a_part_that_says_or_turns_out_to_unpack_past_its_cap(tmp_path, monkeypatch):
    path = book(tmp_path, "".join(f'<row r="{i}">{c(f"A{i}", "123456789")}</row>' for i in range(1, 3_000)))
    monkeypatch.setattr(xlsx, "MAX_SHEET_BYTES", 50_000)
    with pytest.raises(ValueError, match="unpacks to more than 50,000 bytes"):
        list(sheet_rows(path))
    # An index that understates a part's size is never trusted past it: the part reads as damaged.
    lied = bytearray(path.read_bytes())
    name = b"xl/worksheets/sheet1.xml"
    entry = next(i for i in range(len(lied)) if lied[i:i + 4] == b"PK\x01\x02" and lied[i + 46:i + 46 + len(name)] == name)
    lied[entry + 24:entry + 28] = (1_000).to_bytes(4, "little")
    (tmp_path / "lied.xlsx").write_bytes(bytes(lied))
    with pytest.raises(ValueError, match="damaged"):
        list(sheet_rows(tmp_path / "lied.xlsx"))


def test_refuses_an_archive_whose_index_lists_more_parts_than_a_workbook_needs(tmp_path, monkeypatch):
    monkeypatch.setattr(xlsx, "MAX_PARTS", 5)
    parts: dict[str, str | bytes] = {**workbook_parts({"Sheet1": f'<row>{c("A1", "1")}</row>'}), **{f"xl/media/{i}.png": b"" for i in range(5)}}
    with pytest.raises(ValueError, match="more than 5 parts"):
        list(sheet_rows(write(tmp_path / "many.xlsx", parts)))


def test_a_broken_compressed_stream_raises_its_own_value_error(tmp_path):
    # review3/merge/xlsx_zlib.py: forty bytes of the sheet's deflate stream flipped.
    body = '<row><c><v>1</v></c></row>' * 2000
    data = bytearray(io.BytesIO(book(tmp_path, body).read_bytes()).getvalue())
    i = data.find(b"xl/worksheets/sheet1.xml") + len("xl/worksheets/sheet1.xml") + 5
    for k in range(i, i + 40):
        data[k] ^= 0xFF
    (tmp_path / "broken.xlsx").write_bytes(bytes(data))
    with pytest.raises(ValueError, match="sheet1.xml is damaged|sheet1.xml isn’t well-formed"):
        list(sheet_rows(tmp_path / "broken.xlsx"))


# ── the three hostile workbooks earlier reviews built, with a memory ceiling ─────────────────────────────────────────

WIDE = '<row><c r="AMJ1"><v>1</v></c></row>'


def hostile(path: Path, before: str, repeat: str, times: int, after: str = "") -> Path:
    """A one-sheet workbook whose sheet is `before`, then `repeat` written `times` times, then `after`, streamed to disk
    so building it holds none of it in memory."""
    parts = workbook_parts({"a": ""})
    head, tail = parts.pop("xl/worksheets/sheet1.xml").split("</sheetData>")[0], "</sheetData></worksheet>"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
        with z.open("xl/worksheets/sheet1.xml", "w") as f:
            f.write((head + before).encode())
            block = (repeat * 10_000).encode()
            for _ in range(times // 10_000):
                f.write(block)
            f.write((repeat * (times % 10_000) + after + tail).encode())
    return path


HOSTILE = {
    "probe": lambda p, n: hostile(p, WIDE, "<row/>", n),
    "empty rows": lambda p, n: hostile(p, "", "<row/>", n, WIDE),
    "narrow rows": lambda p, n: hostile(p, "", "<row><c><v>1</v></c></row>", n, WIDE),
}

CHILD = """
import resource, sys, tracemalloc
from selftrials_ingest.xlsx import sheet_rows
scale = 1 if sys.platform == "darwin" else 1024
start = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
tracemalloc.start()
rows, widest, said = 0, 0, "read"
try:
    for row in sheet_rows(sys.argv[1]):
        rows += 1
        widest = max(widest, len(row))
except ValueError as e:
    said = f"ValueError: {e}"
traced = tracemalloc.get_traced_memory()[1]
grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale - start
print(rows, widest, grown, traced, said, sep="\\t")
"""
# posix_spawn (close_fds=False) gives the child a peak of its own rather than the forked parent's.
GROWTH_CEILING = 16_000_000
TRACED_CEILING = 2_000_000


def read_in_child(path: Path) -> tuple[int, int, int, int, str]:
    out = subprocess.run([sys.executable, "-I", "-c", CHILD, str(path)], capture_output=True, text=True, timeout=300, check=True, close_fds=False)
    rows, widest, grown, traced, said = out.stdout.strip().split("\t")
    return int(rows), int(widest), int(grown), int(traced), said


# Each past the row cap and under the sheet's unpacked cap, so the row cap is what stops it.
PAST_THE_CAP = {"probe": 1_000_000, "empty rows": 1_000_000, "narrow rows": 300_000}


@pytest.mark.parametrize("kind", HOSTILE)
def test_the_row_cap_stops_a_reviews_hostile_workbook_with_little_memory(tmp_path, kind):
    path = HOSTILE[kind](tmp_path / "hostile.xlsx", PAST_THE_CAP[kind])
    rows, widest, grown, traced, said = read_in_child(path)
    assert said == f"ValueError: the sheet holds more than {xlsx.MAX_ROWS:,} rows", said
    assert grown < GROWTH_CEILING, f"{kind}: the peak grew {grown / 1e6:.1f} MB"
    assert traced < TRACED_CEILING, f"{kind}: held {traced / 1e6:.2f} MB at once"


@pytest.mark.parametrize("kind", HOSTILE)
def test_under_the_caps_a_reviews_hostile_workbook_reads_to_its_end_with_little_memory(tmp_path, kind):
    path = HOSTILE[kind](tmp_path / "hostile.xlsx", xlsx.MAX_ROWS - 1)
    rows, widest, grown, traced, said = read_in_child(path)
    assert said == "read"
    assert widest == 1024
    assert grown < GROWTH_CEILING, f"{kind}: the peak grew {grown / 1e6:.1f} MB"
    assert traced < TRACED_CEILING, f"{kind}: held {traced / 1e6:.2f} MB at once"


def test_a_sheet_whose_index_says_it_unpacks_past_sixteen_mb_is_refused_before_a_row_is_read(tmp_path):
    assert xlsx.MAX_SHEET_BYTES == 16_000_000
    rows, _, grown, traced, said = read_in_child(HOSTILE["narrow rows"](tmp_path / "hostile.xlsx", 5_000_000))
    assert (rows, said) == (0, f"ValueError: xl/worksheets/sheet1.xml unpacks to more than {xlsx.MAX_SHEET_BYTES:,} bytes")
    assert grown < GROWTH_CEILING and traced < TRACED_CEILING


def test_each_row_is_let_go_once_yielded_so_a_long_sheet_is_never_held(tmp_path):
    path = HOSTILE["narrow rows"](tmp_path / "long.xlsx", 200_000)
    tracemalloc.start()
    try:
        count = sum(1 for _ in sheet_rows(path))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert count == 200_001
    assert peak < 4_000_000, f"peak {peak / 1e6:.1f} MB"
