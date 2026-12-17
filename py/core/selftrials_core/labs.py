"""Lab results onto schema/labs.yaml: which marker a reported code or printed name means, and its value in the
marker's unit. Shared by every route a lab result comes in by (Apple's clinical records, report PDFs)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import cache

from selftrials_core import schema

LOINC = re.compile(r"^[0-9]{1,7}-[0-9]$")
_FLAG = re.compile(r"\s*\b(H|L|HH|LL|A|AA|High|Low|Abnormal|Critical)\b\s*$", re.I)
# A printed unit's notes and UCUM's braces don't change it: "mg/dL (calc)", "% of total Hgb", "mL/min/{1.73_m2}".
_UNIT_NOTES = re.compile(r"\(calc(ulated)?\)|\bof total (hgb|hemoglobin)\b|[{}_]")
# Only a blood specimen's word is dropped from a name: "Urine creatinine" without its specimen would be the blood marker.
_SPECIMEN = re.compile(r"^(serum|plasma|whole blood|blood) | (serum|plasma)$")
_NUMBER = r"[-+]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|[-+]?\.[0-9]+"


@dataclass(frozen=True)
class Reading:
    """One lab value ready for `Collector.lab`: the marker (or `lab.loinc.<code>` / `lab.other`) in its unit."""

    type: str
    unit: str
    value: float | None
    text: str | None
    comparator: str | None
    ref_low: float | None
    ref_high: float | None
    attrs: dict = field(default_factory=dict)


def fold(text: str) -> str:
    """'LDL-Chol. Calc (NIH)' -> 'ldl chol calc nih': what names are matched on."""
    text = unicodedata.normalize("NFKC", text).lower()
    return " ".join(re.split(r"[^a-z0-9]+", text)).strip()


def _unit_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("µ", "u").replace("μ", "u").lower()
    text = _UNIT_NOTES.sub("", text)
    text = re.sub(r"\bmc(?=[a-z])", "u", text)
    text = re.sub(r"(x\s*)?10\s*[*^e]\s*(\d+)", r"x10e\2", text)
    text = re.sub(r"\bthou(sand)?\b|^k(?=/)", "x10e3", text)
    text = re.sub(r"\bmil(lion)?\b|^m(?=/ul)", "x10e6", text)
    return re.sub(r"(?<=/)hr$", "h", re.sub(r"[\s.]+", "", text))


@cache
def markers() -> dict[str, dict]:
    return dict(schema.labs_raw().get("markers") or {})


@cache
def _codes() -> dict[str, str]:
    return {code: marker for marker, m in markers().items() for code in m.get("loinc") or []}


@cache
def _names() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for marker, m in markers().items():
        for name in [m["label"], *(m.get("names") or [])]:
            if marker not in (found := out.setdefault(fold(name), [])):
                found.append(marker)
    return out


@cache
def _units() -> dict[str, str]:
    """Printed unit -> unit id, from each id itself, its UCUM code and its label."""
    reg = schema.registry()
    out: dict[str, str] = {}
    for uid, label in reg.units.items():
        for spelling in (uid.replace("_", "/"), reg.ucum.get(uid) or "", label):
            if spelling:
                out.setdefault(_unit_key(spelling), uid)
    return out


def unit_id(printed: str | None) -> str | None:
    return _units().get(_unit_key(printed or "")) if printed else None


_POWERS = {"3": "³", "6": "⁶", "9": "⁹", "12": "¹²"}


def printed_ucum(code: str | None) -> str:
    """A UCUM code as a report prints it: "10*3/uL" -> "×10³/µL", "mm[Hg]" -> "mmHg"; web/lib/domain.ts does the same."""
    if not code or code == "1" or re.fullmatch(r"\{[^}]*\}|\[pH\]", code):
        return ""
    s = re.sub(r"10\*(\d+)", lambda m: "×10" + _POWERS.get(m.group(1), "^" + m.group(1)), code)
    s = re.sub(r"\{([^}]*)\}", lambda m: m.group(1).replace("_", " "), s).replace("[", "").replace("]", "")
    s = re.sub(r"(^|/)u(?=[A-Za-z])", r"\1µ", s.replace("Cel", "°C"))
    return re.sub(r"(?<=[a-z])2$", "²", s)


def mark(uid: str) -> str:
    """How a unit id reads beside a value."""
    return "" if uid == "text" else printed_ucum(schema.registry().ucum.get(uid)) or uid


def match(code: str | None = None, name: str | None = None, unit: str | None = None) -> str | None:
    """The marker a result means: its LOINC code first, then the name it was printed under. A name two markers share
    ("Glucose" in blood and in urine) is settled by the printed unit, or matches neither."""
    if code and (found := _codes().get(code.strip())):
        return found
    candidates = _names().get(fold(name), []) if name else []
    if name and not candidates:
        candidates = _names().get(_SPECIMEN.sub("", fold(name)), [])
    if len(candidates) > 1:
        candidates = [m for m in candidates if factor(m, unit) is not None]
    return candidates[0] if len(candidates) == 1 else None


def parse_value(raw: str) -> tuple[str | None, float | None, str | None]:
    """'<0.1' -> ('<', 0.1, None); '5.4 H' -> (None, 5.4, None); 'Negative' -> (None, None, 'Negative').
    A flag is stripped only from a number: blood group "A" or a written "Abnormal" is the result itself."""
    text = unicodedata.normalize("NFKC", raw).strip()
    m = re.fullmatch(rf"(<=|>=|<|>|≤|≥)?\s*({_NUMBER})", _FLAG.sub("", text))
    if not m:
        return None, None, text or None
    comparator = {"≤": "<=", "≥": ">="}.get(m.group(1) or "", m.group(1))
    return comparator, float(m.group(2).replace(",", "")), None


def parse_range(raw: str | None) -> tuple[float | None, float | None]:
    """'70-99' -> (70, 99); '<200' -> (None, 200); '>39' -> (39, None); anything else -> (None, None)."""
    text = unicodedata.normalize("NFKC", raw or "").strip()
    if m := re.fullmatch(rf"({_NUMBER})\s*(?:-|–|to)\s*({_NUMBER})", text):
        return float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))
    if m := re.fullmatch(rf"(<=|<|≤)\s*({_NUMBER})", text):
        return None, float(m.group(2).replace(",", ""))
    if m := re.fullmatch(rf"(>=|>|≥)\s*({_NUMBER})", text):
        return float(m.group(2).replace(",", "")), None
    return None, None


def factor(marker: str, printed_unit: str | None) -> float | None:
    """What a value in `printed_unit` is multiplied by to be in the marker's unit; None when it can't be converted."""
    m = markers()[marker]
    uid = unit_id(printed_unit)
    if uid == m["unit"] or (uid is None and not printed_unit and m["unit"] == "text"):
        return 1.0
    return (m.get("convert") or {}).get(uid) if uid else None


def reading(*, value: str | float | None, unit: str | None, code: str | None = None, name: str | None = None,
            ref: str | None = None, ref_low: float | None = None, ref_high: float | None = None,
            attrs: dict | None = None) -> Reading:
    """A reported result as one row. A value whose unit doesn't convert keeps the printed unit, under `lab.loinc.<code>`
    or `lab.other`, so nothing a lab sent is lost or silently mis-scaled."""
    comparator, number, text = parse_value(value) if isinstance(value, str) else (None, value, None)
    if ref is not None and ref_low is None and ref_high is None:
        ref_low, ref_high = parse_range(ref)
    marker = match(code, name, unit)
    scale = factor(marker, unit) if marker else None
    info = {"name": name, "unit": unit, "code": code, **(attrs or {})}
    if marker and scale is not None:
        scaled = lambda x: None if x is None else round(x * scale, 6)  # noqa: E731
        return Reading(marker, markers()[marker]["unit"], scaled(number), text, comparator, scaled(ref_low),
                       scaled(ref_high), info)
    kind = f"lab.loinc.{code.strip()}" if code and LOINC.match(code.strip()) else "lab.other"
    return Reading(kind, (unit or "").strip(), number, text, comparator, ref_low, ref_high, info)
