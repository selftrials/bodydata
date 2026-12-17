import io
import json
from datetime import date, datetime, timezone

import pyarrow.parquet as pq
import pytest

from conftest import FIXTURES
from selftrials_core import reproductive, schema
from selftrials_core.store import Store
from selftrials_ingest import sync

AT = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)


def oura_docs(*days: str) -> dict:
    raw = json.loads((FIXTURES / "oura" / "api_v2.json").read_text())
    return {
        k: [d for d in v["data"] if (d.get("day") or d.get("timestamp", "")[:10]) in days]
        for k, v in raw.items() if k != "enhanced_tag"
    }


def staged(tmp_path, provider: str, docs: dict, batch: str):
    return sync.stage(sync.normalize(provider, docs), tmp_path / "staging", batch)


def test_normalize_maps_oura_api_documents_onto_the_contract(tmp_path):
    result = sync.normalize("oura", oura_docs("2026-01-05"))
    daily = {(r["type"], r["date"]) for r in result.tables["daily"].to_pylist()}
    assert ("sleep.duration", date(2026, 1, 5)) in daily
    assert ("readiness.oura", date(2026, 1, 5)) in daily
    assert not any(d == date(2026, 1, 6) for _, d in daily)


def test_normalize_accepts_paginated_envelopes():
    docs = {k: {"data": v, "next_token": None} for k, v in oura_docs("2026-01-05").items()}
    assert sync.normalize("oura", docs).tables["daily"].num_rows > 0


def test_unknown_provider_is_rejected():
    with pytest.raises(KeyError):
        sync.normalize("fitbit", {})


def test_stage_writes_every_shape_and_a_summary_last(tmp_path):
    summary = staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    batch = tmp_path / "staging" / "b1"
    assert sorted(p.name for p in batch.iterdir()) == [
        "annotation.parquet", "daily.parquet", "interval.parquet", "result.parquet", "sample.parquet", "summary.json",
    ]
    assert summary["rows"]["daily"] > 0
    assert json.loads((batch / "summary.json").read_text())["source"] == "oura"


def test_commit_folds_staged_batches_into_one_dated_version(tmp_path):
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    staged(tmp_path, "oura", oura_docs("2026-01-06"), "b2")
    out = sync.commit_staged(Store(tmp_path / "store"), "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    assert out["message"] == "Jan 6 sync: +2 nights, +2 workouts"
    assert out["parent"] is None and not out["amended"]
    assert out["span"] == {"start": "2026-01-04", "end": "2026-01-06"}
    assert "sleep.duration" in out["types"] and out["sources"] == ["oura"]
    assert not list((tmp_path / "staging").iterdir())


def test_later_syncs_the_same_day_amend_that_days_version(tmp_path):
    store = Store(tmp_path / "store")
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    first = sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    staged(tmp_path, "oura", oura_docs("2026-01-06"), "b2")
    second = sync.commit_staged(
        store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT, amend_head=first["commit"]
    )
    assert second["amended"] and second["replaces"] == first["commit"]
    assert second["parent"] is None
    assert second["message"] == "Jan 6 sync: +2 nights, +2 workouts"


def test_amend_is_refused_when_someone_else_moved_the_head(tmp_path):
    store = Store(tmp_path / "store")
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    first = sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    staged(tmp_path, "oura", oura_docs("2026-01-06"), "b2")
    out = sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT, amend_head="0ther")
    assert not out["amended"] and out["parent"] == first["commit"]


def test_a_resync_with_nothing_new_makes_no_version_and_clears_staging(tmp_path):
    store = Store(tmp_path / "store")
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b2")
    out = sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    assert out["commit"] is None
    assert not list((tmp_path / "staging").iterdir())


def test_unfinished_batches_wait_for_the_next_commit(tmp_path):
    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    (tmp_path / "staging" / "b2").mkdir()
    out = sync.commit_staged(Store(tmp_path / "store"), "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    assert out["batches"] == 1
    assert [p.name for p in (tmp_path / "staging").iterdir()] == ["b2"]


@pytest.mark.parametrize(("added", "text"), [
    ({"sleep.duration": 1, "sleep.session": 2, "workout": 1, "hr": 400}, "+1 night, +1 workout"),
    ({"weight": 3, "bp.systolic": 1, "bp.diastolic": 1}, "+3 weigh-ins, +1 blood pressure reading"),
    ({"weight": 2, "bone_density": 2, "lean_mass": 2, "visceral_fat.mass": 2}, "+2 body scans"),
    ({"weight": 3, "bone_density": 1, "lean_mass": 1}, "+1 body scan, +2 weigh-ins"),
    ({"steps.total": 2, "readiness.oura": 1}, "+2 days of activity"),
    ({"#alcohol": 2}, "+2 tags"),
    ({"glucose": 1435, "nutrition.carbs": 6}, "+1,435 glucose readings"),
    ({}, "revised values"),
])
def test_describe_reads_like_a_person_would_say_it(added, text):
    assert sync.describe(added) == text


def test_several_sources_are_named_because_their_nights_overlap():
    by_source = {"whoop": {"sleep.duration": 1}, "oura": {"sleep.duration": 1, "workout": 1}, "apple": {"hr": 0}}
    assert sync.summarize(by_source) == "Oura +1 night, +1 workout · WHOOP +1 night"
    assert sync.summarize({"oura": {"sleep.duration": 2}, "whoop": {"readiness.oura": 0}}) == "+2 nights"
    assert sync.summarize({}) == "revised values"


def test_cli_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(oura_docs("2026-01-05"))))
    assert sync.main(["normalize", "--provider", "oura", "--staging", str(tmp_path / "s"), "--batch", "b1"]) == 0
    assert json.loads(capsys.readouterr().out)["rows"]["daily"] > 0
    args = ["commit", "--store", str(tmp_path / "store"), "--repo", "maya/record", "--staging", str(tmp_path / "s"),
            "--day", "2026-01-06", "--at", AT.isoformat()]
    assert sync.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["message"].startswith("Jan 6 sync: +1 night")
    assert Store(tmp_path / "store").head("maya/record") == out["commit"]
    forget = ["forget", "--store", str(tmp_path / "store"), "--repo", "maya/record", "--vendor", "oura", "--at", "2026-01-07T09:00:00Z"]
    assert sync.main(forget) == 0
    gone = json.loads(capsys.readouterr().out)
    assert gone["parent"] == out["commit"] and gone["head"] == gone["commit"] and gone["sources"] == []
    assert gone["rewritten"][0]["id"] == out["commit"] and gone["removed"] > 0
    assert sync.main(forget) == 0 and json.loads(capsys.readouterr().out)["commit"] is None
    assert sync.main(["verify", "--store", str(tmp_path / "store"), gone["head"], out["commit"]]) == 0
    checked = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(c["manifest"], c["ok"]) for c in checked] == [("ok", True), ("redacted", True)]


def test_a_sync_commit_waits_for_the_lock_the_reproductive_scrub_holds(tmp_path):
    import fcntl
    import subprocess
    import sys

    staged(tmp_path, "oura", oura_docs("2026-01-05"), "b1")
    lock = tmp_path / "store" / "refs" / "maya" / "record.lock"
    lock.parent.mkdir(parents=True)
    args = [sys.executable, "-m", "selftrials_ingest.sync", "commit", "--store", str(tmp_path / "store"), "--repo", "maya/record",
            "--staging", str(tmp_path / "staging"), "--day", "2026-01-06", "--at", AT.isoformat()]
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        child = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=1.5)
        assert Store(tmp_path / "store").head("maya/record") is None, "nothing lands while the record is locked"
    assert child.wait(timeout=30) == 0
    assert Store(tmp_path / "store").head("maya/record") == json.loads(child.stdout.read())["commit"]


def test_a_batch_staged_while_collecting_drops_the_category_if_it_was_turned_off_before_the_commit(tmp_path):
    from selftrials_core import schema as core_schema

    tags = core_schema.table("annotation", [
        {"date": date(2026, 1, 5), "t": None, "tz_offset_min": None, "tag": tag, "value": "yes", "note": None, "source": "oura"}
        for tag in ("period", "alcohol")
    ])
    batch = tmp_path / "staging" / "b1"
    batch.mkdir(parents=True)
    import pyarrow.parquet as pq

    pq.write_table(tags, batch / "annotation.parquet")
    (batch / "summary.json").write_text(json.dumps({"date_range": None}))
    store = Store(tmp_path / "store")
    out = sync.commit_staged(store, "maya/record", tmp_path / "staging", day=date(2026, 1, 6), at=AT)
    assert [r["tag"] for r in store.read(out["commit"], "annotation").to_pylist()] == ["alcohol"]


def test_after_a_reproductive_delete_the_next_sync_hands_back_no_app_named_for_it(tmp_path):
    store = Store(tmp_path / "store")
    t = int(datetime(2026, 11, 2, 12, tzinfo=timezone.utc).timestamp() * 1e6)
    hr = schema.table("sample", [{"t": t, "tz_offset_min": 0, "type": "hr", "value": 60.0, "unit": "bpm", "source": "apple.ovia_pregnancy", "device": None},
                                 {"t": t, "tz_offset_min": 0, "type": "basal_body_temp", "value": 36.5, "unit": "degC", "source": "apple.ovia_pregnancy", "device": None}])
    store.commit("u/rec", {"sample": hr}, "Import Apple Health export", at=datetime(2026, 11, 20, 1, tzinfo=timezone.utc))
    reproductive.scrub(store, "u/rec")
    tags = schema.table("annotation", [{"date": date(2026, 11, 21), "t": None, "tz_offset_min": None, "tag": "alcohol", "value": "yes", "note": None, "source": "oura"}])
    batch = tmp_path / "staging" / "b1"
    batch.mkdir(parents=True)
    pq.write_table(tags, batch / "annotation.parquet")
    (batch / "summary.json").write_text(json.dumps({"date_range": None}))
    out = sync.commit_staged(store, "u/rec", tmp_path / "staging", day=date(2026, 11, 21), at=datetime(2026, 11, 21, 9, tzinfo=timezone.utc))
    assert out["sources"] == ["apple.app", "oura"]
