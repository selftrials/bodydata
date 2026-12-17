"""A record as Open mHealth and IEEE 1752.1 data points: each type in the schema schema/mappings.yaml names for it.

Open mHealth deprecated its data point and header schemas in June 2026 for IEEE 1752.1's, and its sleep and physical
activity schemas for IEEE's, so every point here has an IEEE 1752.1 header (`uuid`, `schema_id`,
`source_creation_date_time`, `modality`) around a body in the mapped schema. Written to:
- IEEE 1752.1 schemas 1.0 (https://opensource.ieee.org/omh/1752, commit b24bdef, 2026-11-24): data-point, header,
  schema-id, physical-activity, sleep-episode, sleep-stage-summary, total-sleep-time, deep-sleep, light-sleep,
  sleep-onset-latency and the unit-value schemas they use;
- Open mHealth schemas (https://github.com/openmhealth/schemas, commit df38600, 2026-08-26): heart-rate 3.0,
  oxygen-saturation 3.0, respiratory-rate 3.0, body-temperature 4.0, body-weight 3.0, body-fat-percentage 2.0,
  blood-pressure 4.0, blood-glucose 4.0 and calories-burned 3.0.

    from bodydata.to import openmhealth
    points = openmhealth.points(record)              # a list of JSON-ready dicts, one per data point
    openmhealth.skipped(record)                      # {"hrv.rmssd": 2000, ...}: rows no schema carries

Blood pressure pairs a systolic and a diastolic reading taken at one moment from one source. Sleep stages become one
sleep-stage-summary per night: the sleep session they fall in, else the night they end in. Deep and light sleep need
that night's total sleep time, which their schemas require. A daily value spans its local day, at the UTC offset the
record's own timestamps show that day. `source_creation_date_time` is when the measurement was taken or ended, since a
record keeps no other creation time.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any, Iterable

import pandas as pd

from .standards import day_offsets, day_span, local_iso, tables

if TYPE_CHECKING:
    from bodydata import Record

IEEE = "https://w3id.org/ieee/ieee-1752-schema/"
# The body property each schema keeps its one measured value in, where it has one.
VALUE_FIELD = {
    "heart-rate": "heart_rate", "oxygen-saturation": "oxygen_saturation", "respiratory-rate": "respiratory_rate",
    "body-temperature": "body_temperature", "body-weight": "body_weight", "body-fat-percentage": "body_fat_percentage",
    "blood-glucose": "blood_glucose", "calories-burned": "kcal_burned", "total-sleep-time": "total_sleep_time",
    "deep-sleep": "deep_sleep_duration", "light-sleep": "light_sleep_duration",
    "sleep-onset-latency": "sleep_onset_latency", "physical-activity": "duration",
}
UNITS = {"bpm": "beats/min", "pct": "%", "breaths_min": "breaths/min", "degC": "C", "kg": "kg", "mmHg": "mmHg",
         "mg_dL": "mg/dL", "kcal": "kcal", "m": "m", "s": "sec", "min": "min", "count": "steps"}
NEEDS_TOTAL_SLEEP = {"deep-sleep", "light-sleep"}
_NAMESPACE = uuid.UUID("0f3a9c62-1b7d-4e55-8c2a-6d9e4b1f7a33")


def points(record: Record, types: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """One data point per row (per pair, for blood pressure; per night, for sleep stages); `types` narrows it."""
    return _build(record, types)[0]


def skipped(record: Record, types: Iterable[str] | None = None) -> dict[str, int]:
    """Rows per type that `points` leaves out: no schema in mappings.yaml, or a row its schema can't take."""
    return _build(record, types)[1]


def schema_id(mapped: str) -> dict[str, str]:
    """mappings.yaml's id as a header's schema_id: "omh:heart-rate:3.0", or an IEEE URL (all IEEE schemas are 1.0)."""
    if mapped.startswith(IEEE):
        return {"namespace": "ieee", "name": mapped.removeprefix(IEEE).removesuffix(".json"), "version": "1.0"}
    namespace, name, version = mapped.split(":")
    return {"namespace": namespace, "name": name, "version": version}


def _build(record: Record, types: Iterable[str] | None) -> tuple[list[dict], dict[str, int]]:
    wanted = set(types) if types is not None else None
    known = tables()["types"]
    out: list[tuple[dict, dict]] = []
    skipped: Counter[str] = Counter()
    frames = {"sample": record.samples(), "interval": record.intervals(), "daily": record.daily()}
    daily = frames["daily"]
    offsets = day_offsets(record, daily["date"]) if len(daily) else pd.Series(dtype="int64")
    for shape, frame in frames.items():
        when = _times(shape, frame, offsets)
        frame = frame.assign(when_=when, taken_=[w.get("date_time") or w["time_interval"]["end_date_time"] for w in when])
        if wanted is not None:
            frame = frame[frame["type"].isin(wanted)]
        for name, rows in frame.groupby("type", sort=True):
            omh = (known.get(name) or {}).get("omh")
            schema = schema_id(omh["id"])["name"] if omh else None
            if schema is None or schema == "geoposition":
                skipped[name] += len(rows)
                continue
            if shape != "daily" and name.startswith(("bp.", "sleep.stage.")):
                continue
            for row in rows.itertuples(index=False):
                body = _body(name, schema, omh, row, frames["daily"])
                if body is None:
                    skipped[name] += 1
                else:
                    out.append((_header(omh["id"], row.taken_, row.source), body))
    out += _blood_pressure(frames["sample"], wanted, known, skipped)
    out += _sleep_stages(frames["interval"], wanted, known)
    return [{"header": h | {"uuid": str(_uuid(i, h, b))}, "body": b} for i, (h, b) in enumerate(out)], dict(skipped)


def _times(shape: str, frame: pd.DataFrame, offsets: pd.Series) -> list[dict]:
    if not len(frame):
        return []
    if shape == "sample":
        return [{"date_time": t} for t in local_iso(frame["t"], frame["tz_offset_min"])]
    if shape == "interval":
        starts, ends = local_iso(frame["start"], frame["tz_offset_min"]), local_iso(frame["end"], frame["tz_offset_min"])
    else:
        starts, ends = day_span(frame["date"], offsets)
    return [{"time_interval": {"start_date_time": s, "end_date_time": e}} for s, e in zip(starts, ends)]


def _body(name: str, schema: str, omh: dict, row: Any, daily: pd.DataFrame) -> dict | None:
    spec = tables()["types"][name]
    body: dict[str, Any] = {"effective_time_frame": row.when_}
    field, qualifier = omh.get("field"), omh.get("value")
    has_value = pd.notna(row.value)
    quantity = {"value": float(row.value), "unit": UNITS[spec["unit"]]} if has_value else None
    if schema == "physical-activity":
        body["activity_name"] = _sport(row) or spec["label"]
        if field == "base_movement_quantity" and has_value:
            body[field] = {"value": float(row.value), "unit": qualifier}
        elif has_value:
            body[field or VALUE_FIELD[schema]] = quantity
        return body
    if field and qualifier:
        body[field] = qualifier
        field = VALUE_FIELD.get(schema)
    else:
        field = field or VALUE_FIELD.get(schema)
    if field:
        if not has_value:
            return None
        body[field] = quantity
    if schema in NEEDS_TOTAL_SLEEP:
        total = daily[(daily["type"] == "sleep.duration") & (daily["date"] == row.date) & (daily["source"] == row.source)]
        if total.empty:
            return None
        body["total_sleep_time"] = {"value": float(total["value"].iloc[0]), "unit": "min"}
    return body


def _blood_pressure(samples: pd.DataFrame, wanted: set | None, known: dict, skipped: Counter) -> list[tuple[dict, dict]]:
    if wanted is not None and not wanted & {"bp.systolic", "bp.diastolic"}:
        return []
    keys = ["t", "tz_offset_min", "source"]
    systolic = samples[samples["type"] == "bp.systolic"][keys + ["value"]]
    diastolic = samples[samples["type"] == "bp.diastolic"][keys + ["value"]]
    pairs = systolic.merge(diastolic, on=keys, suffixes=("_s", "_d"))
    for name, rows in (("bp.systolic", systolic), ("bp.diastolic", diastolic)):
        if (wanted is None or name in wanted) and len(rows) > len(pairs):
            skipped[name] += len(rows) - len(pairs)
    out = []
    for when, row in zip(local_iso(pairs["t"], pairs["tz_offset_min"]) if len(pairs) else [], pairs.itertuples()):
        body = {"systolic_blood_pressure": {"value": float(row.value_s), "unit": "mmHg"},
                "diastolic_blood_pressure": {"value": float(row.value_d), "unit": "mmHg"},
                "effective_time_frame": {"date_time": when}}
        out.append((_header(known["bp.systolic"]["omh"]["id"], when, row.source), body))
    return out


def _sleep_stages(intervals: pd.DataFrame, wanted: set | None, known: dict) -> list[tuple[dict, dict]]:
    state = {name: spec["omh"]["value"] for name, spec in known.items()
             if name.startswith("sleep.stage.") and spec.get("omh", {}).get("field") == "sleep_stage_episodes"}
    names = set(state) & wanted if wanted is not None else set(state)
    stages = intervals[intervals["type"].isin(names)].sort_values("start")
    if stages.empty:
        return []
    sessions = intervals[intervals["type"] == "sleep.session"]
    local = stages["start"].dt.tz_convert("UTC").dt.tz_localize(None)
    local += pd.to_timedelta(stages["tz_offset_min"].astype("int64"), unit="min")
    night = "night:" + (local + pd.Timedelta(hours=12)).dt.date.astype(str)
    latest = pd.merge_asof(
        stages[["start", "source"]].reset_index(drop=True),
        sessions[["start", "end", "source"]].rename_axis("session").reset_index().sort_values("start"),
        on="start", by="source", direction="backward")
    inside = (latest["end"] > latest["start"]).to_numpy()
    keys = ("session:" + latest["session"].astype("Int64").astype(str)).where(inside, night.to_numpy())
    stages = stages.assign(_night=keys.to_numpy())
    stage_id = known[next(iter(state))]["omh"]["id"]
    out = []
    for (source, key), night_stages in stages.groupby(["source", "_night"], sort=True):
        starts = local_iso(night_stages["start"], night_stages["tz_offset_min"])
        ends = local_iso(night_stages["end"], night_stages["tz_offset_min"])
        minutes = ((night_stages["end"] - night_stages["start"]).dt.total_seconds() / 60).round(2)
        totals = minutes.groupby(night_stages["type"].to_numpy()).sum()
        asleep = float(totals.drop("sleep.stage.awake", errors="ignore").sum())
        summary = {"total_sleep_time": {"value": asleep, "unit": "min"}}
        for name, prop in (("sleep.stage.rem", "rem_sleep_duration"), ("sleep.stage.light", "light_sleep_duration"),
                           ("sleep.stage.deep", "deep_sleep_duration"), ("sleep.stage.awake", "awake_duration")):
            if name in totals:
                summary[prop] = {"value": float(totals[name]), "unit": "min"}
        if key.startswith("session:"):
            session = sessions.loc[[int(key.split(":")[1])]]
            span = {"start_date_time": local_iso(session["start"], session["tz_offset_min"]).iloc[0],
                    "end_date_time": local_iso(session["end"], session["tz_offset_min"]).iloc[0]}
        else:
            last = night_stages["end"].idxmax()
            span = {"start_date_time": starts.iloc[0], "end_date_time": ends.loc[last]}
        body = {"sleep_stage_summary": summary, "effective_time_frame": {"time_interval": span},
                "sleep_stage_episodes": [
                    {"sleep_stage_state": state[t], "sleep_stage_time_frame": {"time_interval": {"start_date_time": s, "end_date_time": e}}}
                    for t, s, e in zip(night_stages["type"], starts, ends)]}
        out.append((_header(stage_id, span["end_date_time"], source), body))
    return out


def _header(mapped: str, taken: str, source: str) -> dict:
    return {"schema_id": schema_id(mapped), "source_creation_date_time": taken,
            "modality": "self-reported" if source == "manual" else "sensed"}


def _sport(row: Any) -> str | None:
    attrs = getattr(row, "attrs", None)
    if not isinstance(attrs, str):
        return None
    try:
        sport = (json.loads(attrs) or {}).get("sport")
    except ValueError:
        return None
    return sport.replace("_", " ").capitalize() if isinstance(sport, str) and sport else None


def _uuid(position: int, header: dict, body: dict) -> uuid.UUID:
    """The same record exports the same ids, so a tool can tell a re-import from new data."""
    return uuid.uuid5(_NAMESPACE, f"{position}:{json.dumps([header, body], sort_keys=True)}")
