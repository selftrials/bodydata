"""BioAge's PhenoAge input from lab results, and BioAge itself run on it through Rscript when R has it."""

from __future__ import annotations

import math
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import bodydata
from bodydata.to import bioage

RSCRIPT = shutil.which("Rscript") or "/opt/homebrew/bin/Rscript"


def _has_bioage() -> bool:
    if not Path(RSCRIPT).exists():
        return False
    found = subprocess.run([RSCRIPT, "-e", "quit(status = !requireNamespace('BioAge', quietly = TRUE))"],
                           capture_output=True)
    return found.returncode == 0


def levine(row: pd.Series) -> float:
    """Levine's Phenotypic Age with the coefficients BioAge's phenoage_calc uses for `phenoage0`."""
    xb = (-19.90667 - 0.03359355 * row.albumin_gL + 0.009506491 * row.creat_umol + 0.1953192 * row.glucose_mmol
          + 0.09536762 * row.lncrp - 0.01199984 * row.lymph + 0.02676401 * row.mcv + 0.3306156 * row.rdw
          + 0.001868778 * row.alp + 0.05542406 * row.wbc + 0.08035356 * row.age)
    m = 1 - math.exp((-1.51714 * math.exp(xb)) / 0.007692696)
    return math.log(-0.0055305 * math.log(1 - m)) / 0.090165 + 141.50225


def test_one_row_per_panel_in_bioage_units(adapter_zip: Path):
    panels = bioage.frame(bodydata.open(adapter_zip), age=52)
    assert panels["date"].tolist() == [date(2025, 11, 3), date(2026, 11, 2)]
    full = panels.iloc[0]
    assert full["albumin_gL"] == pytest.approx(44.0)
    assert full["creat_umol"] == pytest.approx(0.9 / 0.01131)
    assert full["glucose_mmol"] == pytest.approx(92 / 18.016)
    assert full["crp"] == pytest.approx(0.08)
    assert full["lncrp"] == pytest.approx(math.log1p(0.08))
    assert (full["lymph"], full["mcv"], full["rdw"], full["alp"], full["wbc"]) == (32.0, 89.0, 12.9, 68.0, 5.8)
    assert full["missing"] == ""
    assert list(panels.columns) == ["date", "age", *bioage.BIOMARKERS, "crp", "missing"]


def test_missing_markers_are_named_not_guessed(adapter_zip: Path):
    later = bioage.frame(bodydata.open(adapter_zip), age=52).iloc[1]
    assert pd.isna(later["rdw"]) and pd.isna(later["lncrp"]) and pd.isna(later["crp"])
    assert later["missing"] == "lab.rdw not in this panel; lab.hs_crp reported as < 0.3 mg_L"
    assert later["albumin_gL"] == pytest.approx(46.2)


def test_age_is_asked_for_and_moved_to_each_panel(adapter_zip: Path):
    record = bodydata.open(adapter_zip)
    assert bioage.frame(record, age=52)["age"].tolist() == [51.0, 52.0]
    assert bioage.frame(record, age=60, as_of=date(2034, 11, 2))["age"].tolist() == [51.0, 52.0]
    with pytest.raises(TypeError):
        bioage.frame(record)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="age"):
        bioage.frame(record, age=0)


def test_a_record_without_labs_gives_an_empty_frame(record_zip: Path):
    empty = bioage.frame(bodydata.open(record_zip), age=40)
    assert empty.empty and list(empty.columns) == ["date", "age", *bioage.BIOMARKERS, "crp", "missing"]


@pytest.mark.skipif(not _has_bioage(), reason="needs R with BioAge installed")
def test_bioage_runs_phenoage_on_the_csv(adapter_zip: Path, tmp_path: Path):
    record = bodydata.open(adapter_zip)
    csv = bioage.write_csv(record, tmp_path / "panels.csv", age=52)
    out = tmp_path / "phenoage.csv"
    script = tmp_path / "phenoage.R"
    script.write_text(bioage.rscript(csv, out))
    run = subprocess.run([RSCRIPT, str(script)], capture_output=True, text=True, timeout=600)
    assert run.returncode == 0, run.stderr
    result = pd.read_csv(out)
    expected = levine(bioage.frame(record, age=52).iloc[0])
    assert result["phenoage0"][0] == pytest.approx(expected, abs=1e-4)
    assert 30 < result["phenoage"][0] < 70
    assert pd.isna(result["phenoage0"][1]) and pd.isna(result["phenoage"][1])
