import json
import subprocess
import sys

import pyarrow.parquet as pq

from conftest import FIXTURES
from selftrials_core import schema


def run_cli(*args):
    return subprocess.run([sys.executable, "-m", "selftrials_ingest", *map(str, args)],
                          capture_output=True, text=True, check=True)


def test_cli_writes_one_parquet_per_shape_and_a_summary(tmp_path):
    out = tmp_path / "out"
    run_cli(FIXTURES / "whoop", "--source", "whoop", "--out", out)
    summary = json.loads((out / "summary.json").read_text())
    for shape in schema.SHAPES:
        table = pq.read_table(out / f"{shape}.parquet")
        schema.validate(shape, table)
        assert table.num_rows == summary["rows"][shape]
    assert summary["source"] == "whoop"
    assert summary["rows"]["daily"] > 0 and summary["rows"]["annotation"] == 4
    assert summary["date_range"] == {"start": "2026-01-04", "end": "2026-01-07"}
    assert summary["types"]["recovery.whoop"] == 3


def test_cli_reports_apple_warnings(tmp_path):
    out = tmp_path / "apple"
    proc = run_cli(FIXTURES / "apple" / "export.xml", "--source", "apple", "--out", out)
    summary = json.loads((out / "summary.json").read_text())
    assert any("route" in w for w in summary["warnings"])
    assert summary["stats"]["workout_routes_skipped"] == 1
    assert "sample" in proc.stdout


def test_cli_reads_apple_lab_results_only_with_labs_collect(tmp_path):
    for flag, expected in (((), 0), (("--labs", "collect"), 7)):
        out = tmp_path / f"labs{len(flag)}"
        run_cli(FIXTURES / "apple" / "export.xml", "--source", "apple", "--out", out, *flag)
        summary = json.loads((out / "summary.json").read_text())
        assert pq.read_table(out / "result.parquet").num_rows == summary["rows"]["result"] == expected
        assert summary["stats"]["labs"]["collected"] is bool(flag)


def test_cli_takes_a_csv_mapping(tmp_path):
    out = tmp_path / "csv"
    mapping = {"timestamp": "when", "tz": "America/New_York", "value": "reading", "type_column": "metric",
               "unit_column": "units", "type_map": {"Weight": "weight"}, "source": "manual"}
    run_cli(FIXTURES / "csv" / "body_log.csv", "--source", "csv", "--mapping", json.dumps(mapping), "--out", out)
    samples = pq.read_table(out / "sample.parquet")
    assert samples.column("type").to_pylist() == ["weight", "weight"]


def test_cli_prints_progress_lines_when_asked(tmp_path):
    proc = run_cli(FIXTURES / "apple" / "export.xml", "--source", "apple", "--out", tmp_path / "p", "--progress")
    lines = [json.loads(line.split(" ", 1)[1]) for line in proc.stdout.splitlines() if line.startswith("progress ")]
    size = (FIXTURES / "apple" / "export.xml").stat().st_size
    assert lines[0] == {"read": 0, "total": size}
    assert lines[-1] == {"read": size, "total": size}


def test_cli_progress_for_other_sources_names_the_input_size(tmp_path):
    proc = run_cli(FIXTURES / "csv" / "libre_glucose.csv", "--source", "csv", "--out", tmp_path / "c", "--progress",
                   "--mapping", json.dumps({"timestamp": "Device Timestamp", "value": "Historic Glucose mmol/L",
                                            "type": "glucose", "unit": "mmol/L", "tz": "UTC",
                                            "format": "%d-%m-%Y %H:%M", "skip_rows": 1}))
    first = next(line for line in proc.stdout.splitlines() if line.startswith("progress "))
    assert json.loads(first.split(" ", 1)[1]) == {"read": 0, "total": (FIXTURES / "csv" / "libre_glucose.csv").stat().st_size}
