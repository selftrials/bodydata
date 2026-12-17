"""A lab report's rows as the member confirmed them, printed text only (`{lab, collected, rows: [{name, value, unit,
range, code?, specimen?, flag?}]}`), matched and converted by `selftrials_core.labs`; the model never picks a marker."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from selftrials_core import labs

from .common import Collector, ImportResult, ParquetSink

# A lab whose own name is on the record when its report names it; any other lab's rows are `lab`.
KNOWN_LABS = {"quest": ("quest",), "labcorp": ("labcorp", "laboratory corporation"), "function": ("function health",),
              "superpower": ("superpower",)}
FIELDS = ("name", "value", "unit", "range", "code", "specimen", "flag")


def source_of(lab: str | None) -> str:
    folded = f" {labs.fold(lab or '')} "
    return next((s for s, names in KNOWN_LABS.items() if any(f" {n} " in folded for n in names)), "lab")


def _text(row: dict, key: str) -> str | None:
    v = row.get(key)
    if v is None:
        return None
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise ValueError(f"a row's {key} must be text")
    return str(v).strip() or None


def read(path: Path | str) -> tuple[str, date, list[tuple[dict, labs.Reading]]]:
    """The report's source, its collection day, and each row beside its reading."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list):
        raise ValueError("a lab report file holds a lab, a collection date and a list of rows")
    try:
        day = date.fromisoformat(str(doc.get("collected") or ""))
    except ValueError:
        raise ValueError("the report needs the day the sample was collected, as YYYY-MM-DD") from None
    out = []
    for i, raw in enumerate(doc["rows"], 1):
        if not isinstance(raw, dict):
            raise ValueError(f"row {i} is not a row")
        row = {k: _text(raw, k) for k in FIELDS}
        if not row["name"] or not row["value"]:
            raise ValueError(f"row {i} needs a name and a value")
        attrs = {"specimen": row["specimen"], "flag": row["flag"], "range": row["range"], "value": row["value"]}
        out.append((row, labs.reading(value=row["value"], unit=row["unit"], code=row["code"], name=row["name"],
                                      ref=row["range"], attrs=attrs)))
    return source_of(doc.get("lab")), day, out


def preview(path: Path | str, reproductive: bool = False) -> list[dict[str, Any]]:
    """Per row: the marker it was recognised as (or not), and its value, unit and range as the record would keep them."""
    _, _, rows = read(path)
    keep = Collector(reproductive=reproductive)
    out = []
    for _, r in rows:
        known = r.type in labs.markers()
        out.append({
            "type": r.type, "recognised": known, "label": labs.markers()[r.type]["label"] if known else None,
            "panel": labs.markers()[r.type]["panel"] if known else None, "value": r.value, "text": r.text,
            "comparator": r.comparator, "unit": r.unit, "mark": labs.mark(r.unit), "ref_low": r.ref_low, "ref_high": r.ref_high,
            "kept": not keep.withholds_lab(r),
        })
    return out


def import_labreport(path: Path | str, *, sink: ParquetSink | None = None, batch_rows: int = 65_536,
                     reproductive: bool = False) -> ImportResult:
    source, day, rows = read(path)
    out = Collector(sink, batch_rows, reproductive)
    for _, r in rows:
        out.lab(day, None, None, r, source)
    unrecognised = sum(1 for _, r in rows if r.type not in labs.markers())
    warnings = [f"{unrecognised} of {len(rows)} results matched no marker selftrials knows; they are kept under their printed names"] if unrecognised else []
    return out.result("labreport", warnings, results=len(rows), unrecognised=unrecognised)
