import struct
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from selftrials_core import schema

FIXTURES = Path(__file__).parent / "fixtures"
FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

# FIT base types: (code, struct format)
ENUM, UINT8, UINT16, SINT32, UINT32, UINT32Z = (0x00, "B"), (0x02, "B"), (0x84, "H"), (0x85, "i"), (0x86, "I"), (0x8C, "I")
_CRC_TABLE = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
              0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400]


def fit_crc(data: bytes, crc: int = 0) -> int:
    for byte in data:
        for nibble in (byte & 0xF, byte >> 4):
            tmp = _CRC_TABLE[crc & 0xF]
            crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC_TABLE[nibble]
    return crc


def fit_time(dt: datetime) -> int:
    return int((dt - FIT_EPOCH).total_seconds())


class FitWriter:
    """Minimal FIT encoder so tests exercise fitdecode against a spec-valid binary."""

    def __init__(self):
        self.body = bytearray()
        self.local = {}

    def message(self, global_num: int, fields: list[tuple[int, tuple[int, str], int]]):
        layout = tuple((num, base) for num, base, _ in fields)
        key = (global_num, layout)
        if key not in self.local:
            local_num = len(self.local)
            self.local[key] = local_num
            self.body += struct.pack("<BBBHB", 0x40 | local_num, 0, 0, global_num, len(fields))
            for num, (code, fmt) in layout:
                self.body += struct.pack("<BBB", num, struct.calcsize(fmt), code)
        self.body += struct.pack("<B", self.local[key])
        for _, (_, fmt), value in fields:
            self.body += struct.pack("<" + fmt, value)

    def to_bytes(self) -> bytes:
        header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(self.body), b".FIT")
        header += struct.pack("<H", fit_crc(header))
        data = header + bytes(self.body)
        return data + struct.pack("<H", fit_crc(data))


def semicircles(deg: float) -> int:
    return int(deg * (2**31 / 180))


def running_fit() -> bytes:
    """A 2026-01-05 run in New York (UTC-5): 5 HR records, 3 with GPS, one session."""
    start = datetime(2026, 1, 5, 17, 0, 0, tzinfo=timezone.utc)
    w = FitWriter()
    w.message(0, [(0, ENUM, 4), (1, UINT16, 1), (2, UINT16, 3113), (3, UINT32Z, 3412345678), (4, UINT32, fit_time(start))])
    for i, hr in enumerate([120, 125, 130, 135, 140]):
        ts = fit_time(start) + i
        if i < 3:
            w.message(20, [(253, UINT32, ts), (0, SINT32, semicircles(40.78 + i * 1e-4)),
                           (1, SINT32, semicircles(-73.96)), (3, UINT8, hr)])
        else:
            w.message(20, [(253, UINT32, ts), (3, UINT8, hr)])
    end = fit_time(start) + 1800
    w.message(18, [(253, UINT32, end), (2, UINT32, fit_time(start)), (5, ENUM, 1), (6, ENUM, 0),
                   (7, UINT32, 1800500), (8, UINT32, 1750000), (9, UINT32, 501234),
                   (11, UINT16, 410), (16, UINT8, 148), (17, UINT8, 171), (22, UINT16, 32)])
    w.message(34, [(253, UINT32, end), (0, UINT32, 1750000), (1, UINT16, 1), (2, ENUM, 0),
                   (3, ENUM, 26), (4, ENUM, 1), (5, UINT32, end - 5 * 3600)])
    return w.to_bytes()


def zip_dir(src: Path, dest: Path, prefix: str = "", extra: dict[str, bytes] | None = None) -> Path:
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(src.rglob("*")):
            if f.is_file():
                z.write(f, prefix + f.relative_to(src).as_posix())
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return dest


@pytest.fixture
def garmin_export(tmp_path: Path) -> Path:
    inner = tmp_path / "UploadedFiles_0-_Part1.zip"
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("runner@example.com_19283746501.fit", running_fit())
        z.writestr("runner@example.com_19283746502.gpx", "<gpx></gpx>")
    data = {
        "DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_0-_Part1.zip": inner.read_bytes(),
        "__MACOSX/DI_CONNECT/DI-Connect-Uploaded-Files/._UploadedFiles_0-_Part1.zip": b"\x00\x05\x16\x07 resource fork",
    }
    return zip_dir(FIXTURES / "garmin", tmp_path / "garmin_export.zip", extra=data)


def rows(result, shape: str, **match) -> list[dict]:
    """Rows of one shape whose columns equal every keyword given."""
    table = result.tables[shape]
    schema.validate(shape, table)
    return [r for r in table.to_pylist() if all(r[k] == v for k, v in match.items())]


def daily(result, source: str) -> dict[tuple[str, str], float]:
    return {(r["type"], r["date"].isoformat()): r["value"] for r in rows(result, "daily", source=source)}
