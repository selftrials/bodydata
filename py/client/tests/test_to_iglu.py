"""bodydata.to.iglu on a synthetic record: R's iglu reads the CSV and computes all_metrics from it."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

import bodydata
from bodydata.to import iglu

RSCRIPT = shutil.which("Rscript") or next((p for p in ["/opt/homebrew/bin/Rscript"] if os.path.exists(p)), None)


def _r(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([RSCRIPT, "--vanilla", "-e", code], capture_output=True, text=True, timeout=300)


@pytest.fixture(scope="module")
def r_iglu() -> str:
    if RSCRIPT is None:
        pytest.skip("R is not installed")
    found = _r('cat(as.character(packageVersion("iglu")))')
    if found.returncode:
        pytest.skip("R has no iglu: install.packages('iglu')")
    return found.stdout


def test_iglu_computes_all_metrics(record_zip: Path, tmp_path: Path, r_iglu: str):
    record = bodydata.open(record_zip)
    path = iglu.write_csv(record, tmp_path / "glucose.csv")
    written = pd.read_csv(path)
    raw = record.samples("glucose")
    assert list(written.columns) == ["id", "time", "gl"] and len(written) == len(raw) and set(written["id"]) == {"maya"}
    assert written["time"].iloc[0] == "2026-10-14 00:00:00"

    run = _r(f'library(iglu); m <- all_metrics(read.csv("{path}"), tz = "UTC"); write.csv(m, stdout(), row.names = FALSE)')
    assert run.returncode == 0, run.stderr
    metrics = pd.read_csv(io.StringIO(run.stdout))
    assert len(metrics) == 1 and metrics["id"][0] == "maya" and len(metrics.columns) > 40
    assert metrics["Mean"][0] == pytest.approx(raw["value"].mean())
    assert metrics["GMI"][0] == pytest.approx(3.31 + 0.02392 * raw["value"].mean(), abs=1e-5)
    assert metrics["active_percent"][0] == 100 and metrics["ndays"][0] == len(raw) // 288
    assert metrics.drop(columns="id").notna().all(axis=None)


def test_id_can_be_named(record_zip: Path):
    assert set(iglu.frame(bodydata.open(record_zip), id="subject 1")["id"]) == {"subject 1"}
