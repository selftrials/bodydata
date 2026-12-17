import json
import subprocess
import sys
from datetime import date

import pyarrow.parquet as pq
import pytest

from selftrials_core import labs, schema
from selftrials_ingest import IMPORTERS, labreport

REPORT = {
    "lab": "Quest Diagnostics Incorporated",
    "collected": "2026-03-14",
    "rows": [
        {"name": "LDL-Cholesterol", "value": "3.36", "unit": "mmol/L", "range": "<2.59", "flag": "H"},
        {"name": "Glucose", "value": "94", "unit": "mg/dL", "range": "65-99"},
        {"name": "hs CRP", "value": "<0.1", "unit": "mg/L", "range": "<1.0"},
        {"name": "Glucose", "value": "Negative", "unit": "", "range": "Negative", "specimen": "Urine"},
        {"name": "Zonulin Index", "value": "41.2", "unit": "ng/mL", "range": "22.3-161.1"},
        {"name": "Estradiol", "value": "31", "unit": "pg/mL", "range": "<=39"},
    ],
}


def _file(tmp_path, doc=REPORT):
    path = tmp_path / "rows.json"
    path.write_text(json.dumps(doc))
    return path


def test_rows_become_results_in_each_markers_unit(tmp_path):
    result = labreport.import_labreport(_file(tmp_path), reproductive=True)
    rows = {r["type"]: r for r in result.tables["result"].to_pylist()}
    ldl = rows["lab.ldl_c"]
    assert ldl["value"] == pytest.approx(129.9312) and ldl["unit"] == "mg_dL"
    assert ldl["ref_high"] == pytest.approx(100.1553) and ldl["ref_low"] is None
    assert json.loads(ldl["attrs"]) == {"flag": "H", "name": "LDL-Cholesterol", "range": "<2.59", "unit": "mmol/L", "value": "3.36"}
    assert rows["lab.hs_crp"]["comparator"] == "<" and rows["lab.hs_crp"]["value"] == 0.1
    assert rows["lab.urine_glucose"]["text"] == "Negative" and rows["lab.urine_glucose"]["value"] is None
    assert rows["lab.other"]["unit"] == "ng/mL" and json.loads(rows["lab.other"]["attrs"])["name"] == "Zonulin Index"
    assert {r["source"] for r in rows.values()} == {"quest"}
    assert {r["date"] for r in rows.values()} == {date(2026, 3, 14)}
    assert result.stats["unrecognised"] == 1 and "1 of 6 results" in result.warnings[0]
    assert result.stats["date_range"] is None, "a lab's date never stretches the record's public span"


def test_reproductive_markers_are_withheld_unless_collected(tmp_path):
    result = labreport.import_labreport(_file(tmp_path))
    assert "lab.estradiol" not in result.stats["types"]
    assert result.stats["reproductive"]["skipped"] == 1


def test_preview_says_what_each_row_becomes(tmp_path):
    rows = labreport.preview(_file(tmp_path))
    assert [r["type"] for r in rows] == ["lab.ldl_c", "lab.glucose", "lab.hs_crp", "lab.urine_glucose", "lab.other", "lab.estradiol"]
    assert rows[0] | {"value": round(rows[0]["value"], 2)} == {
        "type": "lab.ldl_c", "recognised": True, "label": "LDL cholesterol", "panel": "lipids", "value": 129.93, "text": None,
        "comparator": None, "unit": "mg_dL", "mark": "mg/dL", "ref_low": None, "ref_high": pytest.approx(100.1553), "kept": True,
    }
    assert rows[3]["mark"] == "" and rows[3]["text"] == "Negative"
    assert rows[4]["recognised"] is False and rows[4]["label"] is None and rows[4]["mark"] == "ng/mL"
    assert rows[5]["kept"] is False
    assert labreport.preview(_file(tmp_path), reproductive=True)[5]["kept"] is True


@pytest.mark.parametrize("lab, source", [
    ("Quest Diagnostics", "quest"), ("LabCorp", "labcorp"), ("Laboratory Corporation of America", "labcorp"),
    ("Function Health", "function"), ("Superpower", "superpower"), ("Northgate Pathology", "lab"), (None, "lab"),
])
def test_known_labs_keep_their_names(lab, source):
    assert labreport.source_of(lab) == source


@pytest.mark.parametrize("doc, error", [
    ({**REPORT, "collected": "14/03/2026"}, "collected"),
    ({**REPORT, "rows": [{"name": "Glucose", "value": ""}]}, "row 1 needs a name and a value"),
    ({**REPORT, "rows": [{"name": "Glucose", "value": {"n": 1}}]}, "value must be text"),
    ({"lab": "x"}, "list of rows"),
])
def test_a_malformed_file_says_what_is_wrong(tmp_path, doc, error):
    with pytest.raises(ValueError, match=error):
        labreport.import_labreport(_file(tmp_path, doc))


def test_cli_imports_and_previews(tmp_path):
    path, out = _file(tmp_path), tmp_path / "out"
    assert "labreport" in IMPORTERS
    run = lambda *a: subprocess.run([sys.executable, "-m", "selftrials_ingest", path, "--source", "labreport", *a],  # noqa: E731
                                    capture_output=True, text=True, check=True)
    lines = run("--preview").stdout.splitlines()
    assert len(lines) == 6 and json.loads(lines[0])["type"] == "lab.ldl_c"
    assert not out.exists()
    run("--out", str(out), "--reproductive", "collect")
    table = pq.read_table(out / "result.parquet")
    schema.validate("result", table)
    assert table.num_rows == 6 and json.loads((out / "summary.json").read_text())["source"] == "labreport"


def every_marker(tmp_path):
    """One printed row per marker in labs.yaml, by its code where it has one, so `supplies` can be held to the importer."""
    rows = []
    for marker, m in labs.markers().items():
        text = m["unit"] == "text"
        mark = "" if text else schema.registry().ucum.get(m["unit"]) or m["unit"]
        code = next(iter(m.get("loinc") or {}), None)
        rows.append({"name": m["label"], "value": "Negative" if text else "1", "unit": mark, "range": "", "code": code})
    path = tmp_path / "every.json"
    path.write_text(json.dumps({"lab": "Lab", "collected": "2026-01-01", "rows": rows}))
    return labreport.import_labreport(path, reproductive=True)


def test_a_written_result_that_reads_like_a_flag_is_kept(tmp_path):
    doc = {**REPORT, "rows": [{"name": "ABO Group", "value": "A", "unit": ""}, {"name": "Ferritin", "value": "Abnormal", "unit": ""}]}
    result = labreport.import_labreport(_file(tmp_path, doc))
    assert sorted(r["text"] for r in result.tables["result"].to_pylist()) == ["A", "Abnormal"]
