"""Fixture records in the download's layout, built from selftrials_core's synthetic cohort.

`uv run python tests/conftest.py` rewrites examples/sample-record.zip, the made-up record the README's quickstart reads.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from selftrials_core import schema, synth


def synthetic_tables() -> dict[str, pa.Table]:
    """A month of one persona wearing an Apple Watch and a Dexcom, logging tags: every shape but result."""
    persona = synth.Persona(handle="maya", devices=["apple", "dexcom"], days=30, seed=3, logs_tags=True)
    by_shape: dict[str, list[pa.Table]] = {}
    for shapes in synth.generate(persona).values():
        for shape, table in shapes.items():
            by_shape.setdefault(shape, []).append(table)
    out = {}
    for shape, tables in by_shape.items():
        table = pa.concat_tables(tables).cast(schema.SHAPES[shape])
        schema.validate(shape, table)
        out[shape] = table
    return out


def result_table() -> pa.Table:
    t = datetime(2026, 11, 2, 15, 30, tzinfo=timezone.utc)
    table = schema.table("result", [
        {"date": date(2026, 11, 2), "t": t, "tz_offset_min": -300, "type": "lab.hba1c", "value": 5.4, "unit": "pct",
         "ref_low": 4.0, "ref_high": 5.6, "source": "quest", "attrs": json.dumps({"name": "Hemoglobin A1c"})},
        {"date": date(2026, 11, 2), "t": t, "tz_offset_min": -300, "type": "lab.cholesterol_total", "value": 182.0,
         "unit": "mg_dL", "ref_high": 200.0, "source": "quest"},
        {"date": date(2026, 11, 2), "type": "lab.other", "text": "Negative", "unit": "", "source": "quest"},
    ]).cast(schema.SHAPES["result"])
    schema.validate("result", table)
    return table


ZIP_TIME = (2026, 12, 10, 12, 0, 0)
SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "sample-record.zip"


def write_record(path: Path, tables: dict[str, pa.Table], spec_version: str = "1.0.0", **manifest) -> Path:
    """A zip as the site's download writes it: manifest.json plus one zstd Parquet per shape present."""
    files = {}
    with zipfile.ZipFile(path, "w") as z:
        for shape, table in tables.items():
            buf = io.BytesIO()
            pq.write_table(table, buf, compression="zstd")
            z.writestr(zipfile.ZipInfo(f"{shape}.parquet", ZIP_TIME), buf.getvalue())
            column = "tag" if shape == "annotation" else "type"
            types = sorted(set(table[column].to_pylist()))
            files[shape] = {"file": f"{shape}.parquet", "rows": table.num_rows, "types": types}
        z.writestr(zipfile.ZipInfo("manifest.json", ZIP_TIME), json.dumps({
            "spec_version": spec_version, "handle": "maya", "data_version": "v1",
            "exported_at": "2026-12-10T12:00:00Z", "dates_shifted": False, "files": files,
            "sources": sorted({s for table in tables.values() for s in table["source"].to_pylist()}), **manifest,
        }))
    return path


@pytest.fixture(scope="session")
def tables() -> dict[str, pa.Table]:
    return synthetic_tables() | {"result": result_table()}


@pytest.fixture
def record_zip(tmp_path: Path, tables: dict[str, pa.Table]) -> Path:
    return write_record(tmp_path / "record.zip", tables)


PHENOAGE_PANEL = {"lab.albumin": (4.4, "g_dL"), "lab.creatinine": (0.9, "mg_dL"), "lab.glucose": (92.0, "mg_dL"),
                  "lab.crp": (0.8, "mg_L"), "lab.lymphocytes_pct": (32.0, "pct"), "lab.mcv": (89.0, "fL"),
                  "lab.rdw": (12.9, "pct"), "lab.alp": (68.0, "U_L"), "lab.wbc": (5.8, "x10e3_uL")}


def adapter_tables(base: dict[str, pa.Table]) -> dict[str, pa.Table]:
    """`base` plus what the adapters read and the synthetic month lacks: two lab panels (the later one without RDW and
    with CRP only as a bound), a fortnight of steps with one day missing, paired blood pressure and a manual weight."""
    from datetime import timedelta

    import numpy as np

    rng = np.random.default_rng(7)
    full = [{"date": date(2025, 11, 3), "type": m, "value": v, "unit": u, "source": "quest"}
            for m, (v, u) in PHENOAGE_PANEL.items()]
    later = [{"date": date(2026, 11, 2), "type": m, "value": v * 1.05, "unit": u, "source": "quest"}
             for m, (v, u) in PHENOAGE_PANEL.items() if m not in ("lab.rdw", "lab.crp")]
    later.append({"date": date(2026, 11, 2), "type": "lab.hs_crp", "value": 0.3, "comparator": "<", "unit": "mg_L",
                  "source": "quest"})
    results = pa.concat_tables([base["result"], schema.table("result", full + later).cast(schema.SHAPES["result"])])

    steps, offset = [], -300
    for day in range(14):
        if day == 9:
            continue
        midnight = datetime(2026, 10, 14, tzinfo=timezone.utc) + timedelta(days=day, minutes=-offset)
        for block in range(7 * 12, 22 * 12):
            hour = block / 12
            mean = 40 + 60 * np.exp(-((hour - 13) ** 2) / 18)
            count = float(max(0, round(rng.normal(mean, 10))))
            if count:
                start = midnight + timedelta(minutes=block * 5, seconds=30)
                steps.append({"start": start, "end": start + timedelta(minutes=4), "tz_offset_min": offset,
                              "type": "steps", "value": count, "unit": "count", "source": "apple"})
    intervals = pa.concat_tables([base["interval"], schema.table("interval", steps).cast(schema.SHAPES["interval"])])

    t = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    extra = [{"t": t, "tz_offset_min": -300, "type": "bp.systolic", "value": 118.0, "unit": "mmHg", "source": "omron"},
             {"t": t, "tz_offset_min": -300, "type": "bp.diastolic", "value": 76.0, "unit": "mmHg", "source": "omron"},
             {"t": t + timedelta(hours=1), "tz_offset_min": -300, "type": "bp.systolic", "value": 121.0,
              "unit": "mmHg", "source": "omron"},
             {"t": t, "tz_offset_min": -300, "type": "weight", "value": 71.2, "unit": "kg", "source": "manual"}]
    samples = pa.concat_tables([base["sample"], schema.table("sample", extra).cast(schema.SHAPES["sample"])])
    out = base | {"result": results, "interval": intervals, "sample": samples}
    for shape, table in out.items():
        schema.validate(shape, table)
    return out


@pytest.fixture(scope="session")
def adapter_record_tables(tables) -> dict[str, pa.Table]:
    return adapter_tables(tables)


@pytest.fixture
def adapter_zip(tmp_path: Path, adapter_record_tables) -> Path:
    return write_record(tmp_path / "adapters.zip", adapter_record_tables)


def write_sample(path: Path = SAMPLE) -> Path:
    """The quickstart's record: the synthetic month plus the adapters' extras, in the current format version."""
    from bodydata import SPEC_VERSION

    path.parent.mkdir(parents=True, exist_ok=True)
    return write_record(path, adapter_tables(synthetic_tables() | {"result": result_table()}), SPEC_VERSION, handle="sample")


if __name__ == "__main__":
    print(write_sample())

