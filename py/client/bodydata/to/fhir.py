"""A record as a FHIR R4 Bundle of Observations: each reading, span and daily value whose type has a LOINC code, and
each lab result with its marker's LOINC code.

Written to FHIR R4 (4.0.1): Bundle (https://hl7.org/fhir/R4/bundle.html) of type `collection`, whose entries carry a
`urn:uuid` fullUrl; Observation (https://hl7.org/fhir/R4/observation.html) with status, category, code,
effective[x], value[x] and referenceRange; Quantity (https://hl7.org/fhir/R4/datatypes.html#Quantity) with a UCUM
`system` and `code`; category codes from https://terminology.hl7.org/CodeSystem/observation-category. LOINC codes and
UCUM units come from schema/mappings.yaml, types.yaml and labs.yaml, shipped in standards.json.

    from bodydata.to import fhir
    bundle = fhir.bundle(record)                     # a dict: json.dump(bundle, f) for any FHIR tool
    fhir.skipped(record)                             # {"rating.energy": 30, ...}: rows with no LOINC code

A sample is effective at its moment and a span over its period, both in the wearer's local time with its offset; a
daily value is effective on its local date. Lab results come only from a download made with the labs setting on.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any, Iterable

import pandas as pd

from .standards import LOINC_SYSTEM, UCUM_SYSTEM, local_iso, tables

if TYPE_CHECKING:
    from bodydata import Record

CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"
# The codes FHIR R4's vital signs profiles name (https://hl7.org/fhir/R4/observation-vitalsigns.html).
VITAL_SIGNS = {"8867-4", "59408-5", "9279-1", "8310-5", "29463-7", "8480-6", "8462-4"}
ACTIVITY = {"activity", "fitness", "sleep"}
COMPARATORS = {"<", "<=", ">=", ">"}
_NAMESPACE = uuid.UUID("5d2b7f0e-4a3c-4f7e-9a51-2f2d6c1b8e10")


def bundle(record: Record, types: Iterable[str] | None = None) -> dict[str, Any]:
    """A FHIR R4 Bundle (type `collection`) of one Observation per row, as a JSON-ready dict; `types` narrows it."""
    observations, _ = _build(record, types)
    return {"resourceType": "Bundle", "type": "collection",
            "entry": [{"fullUrl": f"urn:uuid:{_id(i, o)}", "resource": o} for i, o in enumerate(observations)]}


def skipped(record: Record, types: Iterable[str] | None = None) -> dict[str, int]:
    """Rows per type that `bundle` leaves out: the type has no LOINC code, or the row has no value to report."""
    return _build(record, types)[1]


def _build(record: Record, types: Iterable[str] | None) -> tuple[list[dict], dict[str, int]]:
    wanted = set(types) if types is not None else None
    known = tables()["types"]
    observations: list[dict] = []
    skipped: Counter[str] = Counter()
    for shape, frame in (("sample", record.samples()), ("interval", record.intervals()), ("daily", record.daily())):
        if wanted is not None:
            frame = frame[frame["type"].isin(wanted)]
        for name, rows in frame.groupby("type", sort=True):
            loinc = (known.get(name) or {}).get("loinc")
            valued = rows[rows["value"].notna()] if loinc else rows.iloc[:0]
            if len(valued) < len(rows):
                skipped[name] += len(rows) - len(valued)
            if len(valued):
                observations += _observations(shape, name, loinc, valued)
    results = record.results()
    if wanted is not None:
        results = results[results["type"].isin(wanted)]
    for row in results.itertuples(index=False):
        observation = _result(row)
        if observation is None:
            skipped[row.type] += 1
        else:
            observations.append(observation)
    return observations, dict(skipped)


def _observations(shape: str, name: str, loinc: dict, rows: pd.DataFrame) -> list[dict]:
    spec = tables()["types"][name]
    base = {"resourceType": "Observation", "status": "final", **_category(loinc["code"], spec["category"]),
            "code": {"coding": [{"system": LOINC_SYSTEM, "code": loinc["code"], "display": loinc["name"]}],
                     "text": spec["label"]}}
    unit = _quantity_unit(spec["unit"])
    if shape == "sample":
        when = [{"effectiveDateTime": t} for t in local_iso(rows["t"], rows["tz_offset_min"])]
    elif shape == "interval":
        starts, ends = local_iso(rows["start"], rows["tz_offset_min"]), local_iso(rows["end"], rows["tz_offset_min"])
        when = [{"effectivePeriod": {"start": s, "end": e}} for s, e in zip(starts, ends)]
    else:
        when = [{"effectiveDateTime": d.isoformat()} for d in rows["date"]]
    devices = rows["device"] if "device" in rows else [None] * len(rows)
    out = []
    for effective, value, device in zip(when, rows["value"], devices):
        observation = {**base, **effective, "valueQuantity": {"value": float(value), **unit}}
        if isinstance(device, str) and device:
            observation["device"] = {"display": device}
        out.append(observation)
    return out


def _result(row: Any) -> dict | None:
    marker = tables()["markers"].get(row.type)
    code = marker["loinc"] if marker else row.type.removeprefix("lab.loinc.") if row.type.startswith("lab.loinc.") else None
    if code is None:
        return None
    unit = _quantity_unit(row.unit)
    observation: dict[str, Any] = {
        "resourceType": "Observation", "status": "final", **_category(None, "laboratory"),
        "code": {"coding": [{"system": LOINC_SYSTEM, "code": code, **({"display": marker["loinc_name"]} if marker else {})}],
                 "text": marker["label"] if marker else _printed_name(row) or code},
        "effectiveDateTime": (local_iso(pd.Series([row.t]), pd.Series([row.tz_offset_min])).iloc[0]
                              if pd.notna(row.t) else row.date.isoformat()),
    }
    if pd.notna(row.value):
        quantity = {"value": float(row.value), **unit}
        if isinstance(row.comparator, str) and row.comparator in COMPARATORS:
            quantity = {"value": float(row.value), "comparator": row.comparator, **unit}
        observation["valueQuantity"] = quantity
    elif isinstance(row.text, str) and row.text:
        observation["valueString"] = row.text
    else:
        return None
    low = {"low": {"value": float(row.ref_low), **unit}} if pd.notna(row.ref_low) else {}
    high = {"high": {"value": float(row.ref_high), **unit}} if pd.notna(row.ref_high) else {}
    if low or high:
        observation["referenceRange"] = [low | high]
    return observation


def _category(code: str | None, category: str) -> dict:
    if category == "laboratory":
        name = "laboratory"
    elif code in VITAL_SIGNS:
        name = "vital-signs"
    elif category in ACTIVITY:
        name = "activity"
    else:
        return {}
    display = {"laboratory": "Laboratory", "vital-signs": "Vital Signs", "activity": "Activity"}[name]
    return {"category": [{"coding": [{"system": CATEGORY_SYSTEM, "code": name, "display": display}]}]}


def _quantity_unit(unit: str) -> dict:
    ucum = tables()["ucum"].get(unit)
    if ucum is None:
        return {"unit": unit} if unit and unit != "text" else {}
    return {"unit": ucum, "system": UCUM_SYSTEM, "code": ucum}


def _printed_name(row: Any) -> str | None:
    try:
        return (json.loads(row.attrs) or {}).get("name") if isinstance(row.attrs, str) else None
    except ValueError:
        return None


def _id(position: int, observation: dict) -> uuid.UUID:
    """The same record exports the same ids, so a tool can tell a re-import from new data."""
    return uuid.uuid5(_NAMESPACE, f"{position}:{json.dumps(observation, sort_keys=True)}")
