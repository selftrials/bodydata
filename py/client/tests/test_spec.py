"""The package's copy of the spec must equal schema/types.yaml, which it ships without."""

from __future__ import annotations

import json
import zipfile
from collections import defaultdict
from pathlib import Path

import pyarrow as pa
import yaml
from selftrials_core import schema

import bodydata
from bodydata.spec import ARROW, SHAPES, arrow_schema, problems
from bodydata.to import _sources


def _types_yaml() -> dict:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "schema" / "types.yaml"
        if candidate.exists():
            return yaml.safe_load(candidate.read_text())
    raise FileNotFoundError("schema/types.yaml not found above py/client")


def test_shapes_match_types_yaml():
    raw = _types_yaml()["shapes"]
    assert list(SHAPES) == list(raw)
    for shape, columns in raw.items():
        assert SHAPES[shape] == [(c["name"], c["type"], c.get("nullable", False)) for c in columns], shape


def test_spec_version_matches_types_yaml():
    assert bodydata.SPEC_VERSION == _types_yaml()["spec_version"]


def test_arrow_types_match_the_engine():
    assert ARROW == schema._ARROW
    for shape in SHAPES:
        assert arrow_schema(shape) == schema.SHAPES[shape]


def test_problems_names_each_difference():
    good = schema.empty("daily")
    assert problems("daily", good) == []
    wrong = good.set_column(1, pa.field("type", pa.large_string()), pa.array([], pa.large_string()))
    assert problems("daily", wrong) == ["daily: column 'type' must be string, got large_string"]
    assert "columns must be" in problems("daily", good.drop_columns(["source"]))[0]


def test_default_order_matches_types_yaml():
    assert _sources.DEFAULT_ORDER == tuple(_types_yaml()["sources"])


def test_a_day_takes_the_source_the_sites_pages_show():
    """golden_sources.json is written by the site's own tests from what its pages show under one person's order."""
    golden = json.loads(Path(__file__).with_name("golden_sources.json").read_text())
    for type_, page in golden["page"].items():
        rows = [r for r in golden["rows"] if r["type"] == type_]
        place = _sources.ranked((r["source"] for r in rows), type_, golden["order"])
        by_day = defaultdict(list)
        for r in rows:
            by_day[r["date"]].append(r)
        picked = [{"date": d, "value": min(rs, key=lambda r: place[r["source"]])["value"]} for d, rs in sorted(by_day.items())]
        assert picked == page, type_


def test_the_test_record_is_the_download_types_yaml_describes(record_zip):
    with zipfile.ZipFile(record_zip) as z:
        manifest, names = json.loads(z.read("manifest.json")), set(z.namelist())
    assert set(manifest) == set(_types_yaml()["download"]["manifest"])
    assert names - {"manifest.json"} == {f"{shape}.parquet" for shape in manifest["files"]} <= {f"{s}.parquet" for s in SHAPES}

