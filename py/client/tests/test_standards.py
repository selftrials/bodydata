"""standards.json, which the package ships, must equal what schema/types.yaml, mappings.yaml and labs.yaml say."""

from __future__ import annotations

from pathlib import Path

from bodydata.to import standards

REGENERATE = "standards.json is out of date: from py/client run `uv run python -m bodydata.to.standards --write`"


def _schema_dir() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "schema" / "mappings.yaml").exists():
            return parent / "schema"
    raise FileNotFoundError("schema/ not found above py/client")


def test_shipped_tables_match_the_yaml():
    shipped, expected = standards.tables(), standards.build(_schema_dir())
    assert shipped["ucum"] == expected["ucum"], REGENERATE
    assert shipped["markers"] == expected["markers"], REGENERATE
    assert shipped["notice"] == expected["notice"], REGENERATE
    for name, entry in shipped["types"].items():
        assert expected["types"].get(name) == entry, f"{name}: {REGENERATE}"


def test_types_added_later_are_only_unmapped():
    """A type added to types.yaml after this copy was made is left out of every export until it is regenerated."""
    shipped, expected = standards.tables(), standards.build(_schema_dir())
    assert set(shipped["types"]) <= set(expected["types"]), REGENERATE


def test_every_marker_and_unit_resolves():
    shipped = standards.tables()
    for name, marker in shipped["markers"].items():
        assert marker["loinc"], name
        assert marker["unit"] in shipped["ucum"], name
        assert set(marker["convert"]) <= set(shipped["ucum"]), name
    for name, entry in shipped["types"].items():
        assert entry["unit"] in shipped["ucum"], name
