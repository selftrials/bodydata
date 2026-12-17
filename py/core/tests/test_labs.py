import shutil
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from selftrials_core import labs, schema
from selftrials_core.store import Store

LABS = """
units:
  mmol_L: {label: millimoles per litre, ucum: mmol/L}
  nmol_L: {label: nanomoles per litre, ucum: nmol/L}
  text: {label: a written result, ucum: null}
markers:
  lab.ldl_c:
    label: LDL cholesterol
    unit: mg_dL
    panel: lipids
    loinc: {"13457-7": "Cholesterol in LDL [Mass/volume] in Serum or Plasma by calculation",
            "18262-6": "Cholesterol in LDL [Mass/volume] in Serum or Plasma by Direct assay"}
    names: ["LDL-C", "LDL Chol Calc (NIH)"]
    convert: {mmol_L: 38.67}
  lab.lpa:
    label: Lipoprotein(a)
    unit: nmol_L
    panel: lipids
    loinc: {"43583-4": "Lipoprotein (a) [Moles/volume] in Serum or Plasma"}
    names: ["Lp(a)"]
  lab.glucose:
    label: Glucose
    unit: mg_dL
    panel: metabolic
    names: ["Glucose"]
    convert: {mmol_L: 18.016}
  lab.urine_glucose:
    label: Glucose, urine
    unit: text
    panel: urine
    names: ["Glucose"]
  lab.hcg:
    label: hCG
    unit: text
    panel: hormones
    loinc: {"2106-3": "Choriogonadotropin (pregnancy test) [Presence] in Urine"}
    reproductive: true
"""


def _clear():
    for f in (schema._raw, schema.labs_raw, schema.registry, labs.markers, labs._codes, labs._names, labs._units):
        f.cache_clear()


@pytest.fixture
def lab_schema(tmp_path, monkeypatch):
    shutil.copy(schema.types_path(), tmp_path / "types.yaml")
    (tmp_path / "labs.yaml").write_text(LABS)
    monkeypatch.setenv("SELFTRIALS_TYPES", str(tmp_path / "types.yaml"))
    _clear()
    yield tmp_path
    _clear()


def test_markers_join_the_registry_as_sensitive_results(lab_schema):
    reg = schema.registry()
    assert reg.types["lab.ldl_c"].shape == "result" and reg.types["lab.ldl_c"].sensitive
    assert reg.types["lab.ldl_c"].category == "labs"
    assert reg.types["lab.hcg"].category == "reproductive"
    assert reg.ucum["mmol_L"] == "mmol/L" and reg.ucum["mmHg"] == "mm[Hg]"


def test_code_wins_then_printed_name(lab_schema):
    assert labs.match("18262-6", "something else") == "lab.ldl_c"
    assert labs.match(None, "LDL Chol. Calc (NIH)") == "lab.ldl_c"
    assert labs.match("99999-9", "Mystery") is None


def test_a_shared_name_is_settled_by_its_unit_or_not_at_all(lab_schema):
    assert labs.match(None, "Glucose", "mg/dL") == "lab.glucose"
    assert labs.match(None, "Glucose", "") == "lab.urine_glucose"
    assert labs.match(None, "Glucose", "furlongs") is None


def test_values_ranges_and_flags():
    assert labs.parse_value("<0.1") == ("<", 0.1, None)
    assert labs.parse_value("1,204 H") == (None, 1204.0, None)
    assert labs.parse_value("≥60") == (">=", 60.0, None)
    assert labs.parse_value("Negative") == (None, None, "Negative")
    assert labs.parse_range("70 - 99") == (70.0, 99.0)
    assert labs.parse_range("<200") == (None, 200.0)
    assert labs.parse_range(">39") == (39.0, None)
    assert labs.parse_range("see note") == (None, None)


def test_si_values_convert_with_their_range(lab_schema):
    r = labs.reading(value="2.59", unit="mmol/L", name="LDL-C", ref="0 - 2.59")
    assert (r.type, r.unit) == ("lab.ldl_c", "mg_dL")
    assert r.value == pytest.approx(100.15, abs=0.01) and r.ref_high == pytest.approx(100.15, abs=0.01)
    assert r.attrs["unit"] == "mmol/L"


def test_unconvertible_units_keep_what_was_printed(lab_schema):
    mass = labs.reading(value="30", unit="mg/dL", code="43583-4", name="Lp(a)")
    assert (mass.type, mass.unit, mass.value) == ("lab.loinc.43583-4", "mg/dL", 30.0)
    other = labs.reading(value="12", unit="AU/mL", name="Some antibody")
    assert (other.type, other.unit) == ("lab.other", "AU/mL")


def _result_table(rows):
    base = {"t": None, "tz_offset_min": None, "text": None, "comparator": None, "ref_low": None, "ref_high": None,
            "attrs": None, "source": "lab"}
    return schema.table("result", [{**base, **r} for r in rows]).cast(schema.SHAPES["result"])


def test_result_validation(lab_schema):
    schema.validate("result", _result_table([
        {"date": date(2026, 1, 5), "type": "lab.ldl_c", "value": 98.0, "unit": "mg_dL"},
        {"date": date(2026, 1, 5), "type": "lab.other", "value": 1.2, "unit": "AU/mL"},
        {"date": date(2026, 1, 5), "type": "lab.hcg", "text": "Negative", "unit": "text"},
    ]))
    with pytest.raises(schema.SchemaError, match="neither"):
        schema.validate("result", _result_table([{"date": date(2026, 1, 5), "type": "lab.ldl_c", "unit": "mg_dL"}]))
    with pytest.raises(schema.SchemaError, match="must be in"):
        schema.validate("result", _result_table([{"date": date(2026, 1, 5), "type": "lab.ldl_c", "value": 2.0, "unit": "mmol_L"}]))
    with pytest.raises(schema.SchemaError, match="unknown type"):
        schema.validate("result", _result_table([{"date": date(2026, 1, 5), "type": "lab.nothing", "value": 2.0, "unit": "x"}]))


def test_two_markers_one_day_both_commit(lab_schema, tmp_path: Path):
    t = _result_table([
        {"date": date(2026, 1, 5), "type": "lab.ldl_c", "value": 98.0, "unit": "mg_dL", "attrs": '{"code":"13457-7"}'},
        {"date": date(2026, 1, 5), "type": "lab.ldl_c", "value": 101.0, "unit": "mg_dL", "attrs": '{"code":"18262-6"}'},
    ])
    store = Store(tmp_path / "store")
    head = store.commit("me/labs", {"result": t}, "labs", at=datetime(2026, 1, 6, tzinfo=timezone.utc))
    m = store.manifest(head)
    assert m["counts"] == {"lab/result/2026-01": {"lab.ldl_c": 2}}


def test_printed_notes_beside_a_unit_change_nothing():
    assert labs.unit_id("mg/dL (calc)") == "mg_dL"
    assert labs.unit_id("% of total Hgb") == "pct"
    assert labs.unit_id("mL/min/1.73m2") == labs.unit_id("mL/min/1.73 m2") == "mL_min_1_73m2"


def test_a_blood_specimen_word_before_or_after_a_name_is_set_aside():
    assert labs.match(None, "Serum sodium", "mmol/L") == "lab.sodium"
    assert labs.match(None, "Folate (Folic Acid), Serum", "ng/mL") == "lab.folate"
    assert labs.match(None, "Urine creatinine", "mg/dL") == "lab.urine_creatinine"


PRINTED = {"10*3/uL": "×10³/µL", "mm[Hg]": "mmHg", "mL/min/{1.73_m2}": "mL/min/1.73 m²", "u[IU]/mL": "µIU/mL",
           "{ratio}": "", "[pH]": "", "Cel": "°C", "g/cm2": "g/cm²", "mg/dL": "mg/dL", "ukat/L": "µkat/L"}


def test_a_ucum_code_reads_as_a_report_prints_it():
    """web/test/domain.test.ts holds printedUcum to these same cases."""
    assert {code: labs.printed_ucum(code) for code in PRINTED} == PRINTED


@pytest.mark.parametrize(("raw", "parsed"), [("A", (None, None, "A")), ("Abnormal", (None, None, "Abnormal")),
                                             ("High", (None, None, "High")), ("5.4 H", (None, 5.4, None)), ("<0.1 L", ("<", 0.1, None))])
def test_a_flag_is_stripped_only_from_a_number(raw, parsed):
    assert labs.parse_value(raw) == parsed


@pytest.mark.parametrize("printed", ["x10^9/L", "10^9/L", "10e9/L", "10*9/L", "x 10E9/L"])
def test_si_count_spellings_reach_one_unit(printed):
    assert labs.unit_id(printed) == "x10e9_L"


def test_an_hour_written_hr_is_an_hour():
    assert labs.unit_id("mm/hr") == labs.unit_id("mm/h") == "mm_h"
