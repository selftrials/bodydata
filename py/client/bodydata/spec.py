"""The Body Data Standard this package reads: its version and the columns of each shape, copied from schema/types.yaml.

tests/test_spec.py holds this copy equal to the YAML, so the two cannot drift.
"""

from __future__ import annotations

import pyarrow as pa

SPEC_VERSION = "1.2.0"

# shape -> [(column, type, nullable)], in file order.
SHAPES: dict[str, list[tuple[str, str, bool]]] = {
    "sample": [
        ("t", "timestamp_utc", False),
        ("tz_offset_min", "int16", False),
        ("type", "string", False),
        ("value", "float64", False),
        ("unit", "string", False),
        ("source", "string", False),
        ("device", "string", True),
    ],
    "interval": [
        ("start", "timestamp_utc", False),
        ("end", "timestamp_utc", False),
        ("tz_offset_min", "int16", False),
        ("type", "string", False),
        ("value", "float64", True),
        ("unit", "string", False),
        ("source", "string", False),
        ("device", "string", True),
        ("attrs", "json", True),
    ],
    "daily": [
        ("date", "date", False),
        ("type", "string", False),
        ("value", "float64", False),
        ("unit", "string", False),
        ("source", "string", False),
    ],
    "annotation": [
        ("date", "date", False),
        ("t", "timestamp_utc", True),
        ("tz_offset_min", "int16", True),
        ("tag", "string", False),
        ("value", "string", True),
        ("note", "string", True),
        ("source", "string", False),
    ],
    "result": [
        ("date", "date", False),
        ("t", "timestamp_utc", True),
        ("tz_offset_min", "int16", True),
        ("type", "string", False),
        ("value", "float64", True),
        ("text", "string", True),
        ("comparator", "string", True),
        ("unit", "string", False),
        ("ref_low", "float64", True),
        ("ref_high", "float64", True),
        ("source", "string", False),
        ("attrs", "json", True),
    ],
}

ARROW = {
    "timestamp_utc": pa.timestamp("us", tz="UTC"),
    "date": pa.date32(),
    "int16": pa.int16(),
    "float64": pa.float64(),
    "string": pa.string(),
    "json": pa.string(),
}


class SpecError(ValueError):
    """A record this package cannot read as the spec describes it."""


def arrow_schema(shape: str, loose: bool = False) -> pa.Schema:
    """The Arrow schema of `shape`; `loose` makes every column nullable, for reading leniently."""
    return pa.schema(
        [pa.field(name, ARROW[kind], nullable=loose or nullable) for name, kind, nullable in SHAPES[shape]]
    )


def problems(shape: str, table: pa.Table) -> list[str]:
    """Every way `table` differs from the spec's columns for `shape`, in plain words; empty when it matches."""
    expected = arrow_schema(shape)
    if table.schema.names != expected.names:
        return [f"{shape}: columns must be {expected.names}, got {table.schema.names}"]
    out = []
    for field in expected:
        actual = table.schema.field(field.name).type
        if actual != field.type:
            out.append(f"{shape}: column '{field.name}' must be {field.type}, got {actual}")
        elif not field.nullable and table.column(field.name).null_count:
            out.append(f"{shape}: column '{field.name}' has nulls")
    return out
