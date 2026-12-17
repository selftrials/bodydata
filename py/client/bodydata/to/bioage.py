"""The nine blood markers of Levine's Phenotypic Age, one row per panel date, as the R package BioAge takes them.

BioAge 0.2.1 (https://github.com/dayoonkwon/BioAge, commit 768e656, 2026-12-09) projects Phenotypic Age onto new
data with `phenoage_calc(data, biomarkers, fit, orig)` (R/phenoage_calc.R). The data frame needs one column per
biomarker plus `age`, in the units of BioAge's NHANES codebook (data-raw/NHANES_codebook.csv): albumin_gL (g/L),
creat_umol (umol/L), glucose_mmol (mmol/L), lncrp (log(1 + CRP in mg/dL)), lymph (%), mcv (fL), rdw (%), alp (U/L)
and wbc (1000 cells/uL). `orig = TRUE` adds `phenoage0`, Levine's published coefficients; `fit` from
`phenoage_nhanes(biomarkers)` gives `phenoage`, BioAge's refit on NHANES III.

    from bodydata.to import bioage
    bioage.write_csv(record, "phenoage.csv", age=52)      # age today; nothing about age is stored
    print(bioage.rscript("phenoage.csv"))                 # R lines that run phenoage_calc on it

Values come from the record's `result` rows in each marker's canonical unit and are turned into BioAge's units with
labs.yaml's `convert` factors, so they differ from BioAge's own factors (88.4017, 0.0555) in the fourth figure. A
marker the panel lacks, or reported only as a bound ("< 0.3"), is left empty and named in `missing`, never guessed.
"""

from __future__ import annotations

import math
import os
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

from .standards import tables

if TYPE_CHECKING:
    from bodydata import Record

BIOMARKERS = ["albumin_gL", "lymph", "mcv", "glucose_mmol", "rdw", "creat_umol", "lncrp", "alp", "wbc"]

# BioAge column -> (the record's markers, first found wins; the unit BioAge wants, as a labs.yaml unit key).
SOURCES: dict[str, tuple[tuple[str, ...], str]] = {
    "albumin_gL": (("lab.albumin",), "g_L"),
    "lymph": (("lab.lymphocytes_pct",), "pct"),
    "mcv": (("lab.mcv",), "fL"),
    "glucose_mmol": (("lab.glucose",), "mmol_L"),
    "rdw": (("lab.rdw",), "pct"),
    "creat_umol": (("lab.creatinine",), "umol_L"),
    "crp": (("lab.crp", "lab.hs_crp"), "mg_dL"),
    "alp": (("lab.alp",), "U_L"),
    "wbc": (("lab.wbc",), "x10e3_uL"),
}


def frame(record: Record, age: float, as_of: date | None = None) -> pd.DataFrame:
    """One row per date with any PhenoAge marker: date, age, the nine BIOMARKERS, crp (mg/dL) and `missing`.

    `age` is the person's age in years on `as_of` (default: the latest panel's date); each row's age is moved back by
    the days between, so a panel from two years ago gets an age two years younger.
    """
    if not isinstance(age, (int, float)) or not 0 < age < 130:
        raise ValueError(f"age must be the person's age in years, got {age!r}")
    markers = {m for names, _ in SOURCES.values() for m in names}
    results = record.results()
    results = results[results["type"].isin(markers)].sort_values(["date", "t"], na_position="first")
    dates = sorted(set(results["date"]))
    if not dates:
        return pd.DataFrame(columns=["date", "age", *BIOMARKERS, "crp", "missing"])
    as_of = as_of or dates[-1]
    rows = []
    for day in dates:
        today = results[results["date"] == day]
        row: dict = {"date": day, "age": round(age - (as_of - day).days / 365.25, 2)}
        missing = []
        for column, (names, unit) in SOURCES.items():
            value, problem = _value(today, names, unit)
            row[column] = value
            if problem:
                missing.append(problem)
        row["lncrp"] = math.log1p(row["crp"]) if row["crp"] is not None else None
        row["missing"] = "; ".join(missing)
        rows.append(row)
    out = pd.DataFrame(rows, columns=["date", "age", *BIOMARKERS, "crp", "missing"])
    return out.astype({column: "float64" for column in [*BIOMARKERS, "crp"]})


def _value(today: pd.DataFrame, names: tuple[str, ...], unit: str) -> tuple[float | None, str | None]:
    bound = None
    for name in names:
        rows = today[today["type"] == name]
        exact = rows[rows["value"].notna() & rows["comparator"].isna()]
        if len(exact):
            last = exact.iloc[-1]
            converted = _convert(name, float(last["value"]), last["unit"], unit)
            if converted is None:
                return None, f"{name} in {last['unit']}, which has no conversion to {unit}"
            return converted, None
        if len(rows) and bound is None:
            last = rows.iloc[-1]
            shown = last["text"] if pd.notna(last["text"]) else f"{last['comparator']} {last['value']} {last['unit']}"
            bound = f"{name} reported as {shown}"
    return None, bound or f"{' or '.join(names)} not in this panel"


def _convert(marker: str, value: float, unit: str, wanted: str) -> float | None:
    spec = tables()["markers"][marker]
    factors = {spec["unit"]: 1.0, **spec["convert"]}
    if unit not in factors or wanted not in factors:
        return None
    return value * factors[unit] / factors[wanted]


def write_csv(record: Record, path: str | os.PathLike, age: float, as_of: date | None = None) -> str:
    """Write `frame(record, age, as_of)` to `path` as a CSV R's read.csv takes; returns the path."""
    frame(record, age, as_of).to_csv(path, index=False)
    return os.fspath(path)


def rscript(csv_path: str | os.PathLike, out_path: str | os.PathLike | None = None) -> str:
    """R code that reads the CSV, runs BioAge's phenoage_calc with Levine's original coefficients and BioAge's NHANES
    fit, and prints (or writes to `out_path`) date, age, phenoage0 and phenoage."""
    biomarkers = ", ".join(f'"{b}"' for b in BIOMARKERS)
    out = f'write.csv(result, "{os.fspath(out_path)}", row.names = FALSE)' if out_path else "print(result)"
    return "\n".join([
        "library(BioAge)",
        f'data <- read.csv("{os.fspath(csv_path)}")',
        f"biomarkers <- c({biomarkers})",
        "fit <- phenoage_nhanes(biomarkers)$fit",
        "projected <- phenoage_calc(data, biomarkers, fit = fit, orig = TRUE)$data",
        'result <- projected[, c("date", "age", "phenoage0", "phenoage", "missing")]',
        out,
    ]) + "\n"
