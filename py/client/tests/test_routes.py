"""Readers for recording tools' files, on tiny fixtures made in exactly the layout of real files those tools wrote."""

from __future__ import annotations

import tracemalloc
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from bodydata import recording, routes

FIXTURES = Path(__file__).parent / "fixtures" / "routes"
PSL = sorted((FIXTURES / "polar-sensor-logger").glob("*.txt"))


def ms(series) -> list[int]:
    return [int(t.timestamp() * 1000) for t in series]


def test_polar_recorder_places_each_notifications_intervals_back_from_its_receipt():
    got = routes.polar_recorder(FIXTURES / "polar-recorder", "polar-h10")
    rr = got.tables["polar-h10.rr"].to_pandas()
    t0 = 1789037914028
    assert rr["ms"].tolist() == [800, 790, 805, 810, 800]
    assert ms(rr["t"]) == [t0, t0 + 1000 - 805, t0 + 1000, t0 + 2000, t0 + 4000]
    hr = got.tables["polar-h10.hr"].to_pandas()
    assert hr["value"].tolist() == [75, 76, 77, 78, 79] and ms(hr["t"])[0] == t0


def test_polar_recorder_puts_the_straps_own_sample_times_on_the_phones_clock():
    got = routes.polar_recorder(FIXTURES / "polar-recorder", "polar-h10")
    sensor = next(c for c in got.clocks if c["id"] == "polar-h10-sensor")
    assert sensor["to_utc_ms"] == -7198700 + 40
    ecg = got.tables["polar-h10.ecg"].to_pandas()
    assert len(ecg) == 15 and ecg["t"].is_monotonic_increasing
    first = (842376095203688832 // 1000 + (routes.POLAR_EPOCH_MS + sensor["to_utc_ms"]) * 1000) // 1000
    assert ms(ecg["t"])[0] == first


def test_polar_sensor_logger_reads_both_header_variants_on_the_wearers_offset():
    got = routes.polar_sensor_logger(PSL, "polar-h10", tz_offset_min=60)
    ids = sorted(got.tables)
    assert ids == ["polar-h10.ecg", "polar-h10.hr", "polar-h10.motion", "polar-h10.ppg", "polar-h10.ppi", "polar-h10.rr"]
    assert got.clocks[0]["to_utc_ms"] == -3_600_000
    rr = got.tables["polar-h10.rr"].to_pandas()
    assert str(rr["t"].iloc[0]) == "2026-01-05 06:10:07.431000+00:00"  # 07:10:05.981 local, less an hour, plus 1450 ms
    assert got.tables["polar-h10.hr"].to_pandas()["value"].tolist() == [51, 50, 50]
    entries = {e["id"]: e for e in got.streams}
    assert entries["polar-h10.ecg"]["rate_hz"] == 130.0 and entries["polar-h10.motion"]["rate_hz"] == 100.0
    assert entries["polar-h10.ppg"]["rate_hz"] == pytest.approx(54.7, abs=0.1)
    assert got.tables["polar-h10.ppi"].to_pandas()["status"].tolist() == [1, 0, 0]


def test_polar_sensor_logger_refuses_a_header_it_has_never_seen(tmp_path: Path):
    odd = tmp_path / "odd.txt"
    odd.write_text("Phone timestamp;SpO2 [%]\n2026-01-05T07:10:05.981;97\n")
    with pytest.raises(recording.RecordingError, match="not one seen"):
        routes.polar_sensor_logger([odd], "polar-h10", tz_offset_min=0)
    twice = [PSL[0], PSL[0]]
    with pytest.raises(recording.RecordingError, match="a second"):
        routes.polar_sensor_logger(twice, "polar-h10", tz_offset_min=0)


def test_a_large_light_file_is_read_a_line_at_a_time_into_packed_columns(tmp_path: Path):
    big = tmp_path / "ppg.txt"
    with big.open("w") as f:
        f.write("Phone timestamp;sensor timestamp [ns];channel 0;channel 1;channel 2;ambient\n")
        for k in range(200_000):
            f.write(f"2026-01-05T22:{k // 135 // 60 % 60:02d}:{k // 135 % 60:02d}.{k % 135 * 7:03d};{820_000_000_000_000_000 + k * 7_407_407};"
                    f"{200000 + k % 97};{200017 + k % 89};{199969 + k % 83};{1200 + k % 7}\n")
        f.write("\n")
    tracemalloc.start()
    got = routes.polar_sensor_logger([big], "polar-verity-sense", tz_offset_min=0)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert got.tables["polar-verity-sense.ppg"].num_rows == 200_000
    assert got.streams[0]["rate_hz"] == 135.0
    # Held as lines and split rows, this file took over ten times its size; packed it stays under twice that.
    assert peak < 2 * big.stat().st_size, f"{peak / 1e6:.0f} MB for a {big.stat().st_size / 1e6:.0f} MB file"


PPG_HEADER = "Phone timestamp;sensor timestamp [ns];channel 0;channel 1;channel 2;ambient\n"


def _light(path: Path, order) -> Path:
    """Light rows in the given order of sample numbers, each sample's phone time a few ms apart and sometimes tied."""
    with path.open("w") as f:
        f.write(PPG_HEADER)
        for k in order:
            ms = 1000 * 60 + k // 2 * 7
            f.write(f"2026-01-05T22:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d};{820_000_000_000_000_000 + k * 7_407_407 + k % 3};"
                    f"{k};{k % 89};{-k};{k % 7}\n")
    return path


@pytest.mark.parametrize("shape", ["in order", "out of order within a chunk", "out of order further back than a chunk"])
def test_spilling_light_to_parquet_gives_the_rows_reading_it_whole_gives(tmp_path: Path, monkeypatch, shape):
    order = list(range(5000))
    if shape == "out of order within a chunk":
        for i in range(0, 4990, 37):
            order[i], order[i + 5] = order[i + 5], order[i]
    if shape == "out of order further back than a chunk":
        order.insert(4000, order.pop(10))
    path = _light(tmp_path / "ppg.txt", order)
    monkeypatch.setattr(routes, "CHUNK_ROWS", 64)
    whole = routes.polar_sensor_logger([path], "verity", tz_offset_min=60)
    spilled = routes.polar_sensor_logger([path], "verity", tz_offset_min=60, spill=tmp_path / "spill")
    table = spilled.tables["verity.ppg"]
    assert spilled.streams == whole.streams and not isinstance(whole.tables["verity.ppg"], Path)
    if shape == "out of order further back than a chunk":
        assert not isinstance(table, Path) and not list((tmp_path / "spill").glob("*"))
        table = recording.conform(spilled.streams[0], table)
    else:
        table = pq.read_table(table)
    assert table.equals(recording.conform(whole.streams[0], whole.tables["verity.ppg"]))


def test_a_spilled_night_of_light_is_read_in_bounded_memory(tmp_path: Path, monkeypatch):
    path = _light(tmp_path / "ppg.txt", range(200_000))
    monkeypatch.setattr(routes, "CHUNK_ROWS", 10_000)
    tracemalloc.start()
    got = routes.polar_sensor_logger([path], "verity", tz_offset_min=0, spill=tmp_path / "spill")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert pq.ParquetFile(got.tables["verity.ppg"]).metadata.num_rows == 200_000
    assert peak < path.stat().st_size / 4, f"{peak / 1e6:.1f} MB for a {path.stat().st_size / 1e6:.0f} MB file"


def test_a_row_that_breaks_the_header_is_refused_wherever_it_falls(tmp_path: Path):
    bad = tmp_path / "rr.txt"
    bad.write_text("Phone timestamp;RR-interval [ms]\n2026-01-05T07:10:05.981;900\n2026-01-05T07:10:06.881;nine\n")
    with pytest.raises(recording.RecordingError, match="a row does not read as the header says"):
        routes.polar_sensor_logger([bad], "polar-h10", tz_offset_min=0)
    (tmp_path / "HR.jsonl").write_text('{"dataType":"HR","phoneTimestamp":1,"data":[]}\nnot json\n')
    with pytest.raises(recording.RecordingError, match="line 2 is not JSON"):
        routes.polar_recorder(tmp_path, "polar-h10")


def test_what_the_readers_give_writes_a_valid_recording(tmp_path: Path):
    strap = routes.polar_recorder(FIXTURES / "polar-recorder", "polar-h10")
    band = routes.polar_sensor_logger([p for p in PSL if "Sense" in p.name], "verity-sense", 0, made_by="as-sold")
    route = {"name": "Bluetooth to a phone", "tool_version": None}
    description = {
        "id": "two-routes", "person": {"pseudonym": "T01"},
        "session": {"kind": "session", "start": "2026-01-06T06:20:00Z", "end": "2026-01-06T06:30:00Z", "tz_offset_min": 0},
        "devices": [
            {"id": "polar-h10", "model": "Polar H10", "firmware": None, "worn": "chest", "role": "reference",
             "route": {**route, "tool": "PolarRecorder"}},
            {"id": "verity-sense", "model": "Polar Verity Sense", "firmware": None, "worn": "left upper arm", "role": "device",
             "route": {**route, "tool": "Polar Sensor Logger"}},
        ],
        "reference": "polar-h10", "clocks": strap.clocks + band.clocks, "consent": {"public": False, "basis": "own"},
        "streams": strap.streams + band.streams,
    }
    folder = recording.write(tmp_path / "rec", description, {**strap.tables, **band.tables})
    assert recording.check(folder) == []
