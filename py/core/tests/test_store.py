import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from selftrials_core import schema
from selftrials_core.store import Store

WHEN = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)


def daily(day0: date, n: int, type_="hr.resting", unit="bpm", base=55.0, source="oura"):
    rows = [
        {"date": day0 + timedelta(days=i), "type": type_, "value": base + i, "unit": unit, "source": source}
        for i in range(n)
    ]
    return schema.table("daily", rows)


def test_chunks_are_content_addressed(tmp_path):
    store = Store(tmp_path)
    a = store.put_chunk(daily(date(2026, 1, 1), 5))
    b = store.put_chunk(daily(date(2026, 1, 1), 5))
    assert a == b
    assert len(list((tmp_path / "chunks").rglob("*.parquet"))) == 1


def test_commit_partitions_by_source_shape_and_month(tmp_path):
    store = Store(tmp_path)
    cid = store.commit("maya/oura", {"daily": daily(date(2026, 1, 25), 14)}, "Import", at=WHEN)
    manifest = store.manifest(cid)
    assert sorted(manifest["chunks"]) == ["oura/daily/2026-01", "oura/daily/2026-02"]
    assert manifest["parent"] is None
    assert store.head("maya/oura") == cid


def test_second_commit_appends_and_keeps_untouched_partitions(tmp_path):
    store = Store(tmp_path)
    first = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 31)}, "Import", at=WHEN)
    second = store.commit(
        "maya/oura", {"daily": daily(date(2026, 2, 1), 10, base=60)}, "Sync", at=WHEN + timedelta(days=10)
    )
    m1, m2 = store.manifest(first), store.manifest(second)
    assert m2["parent"] == first
    assert m2["chunks"]["oura/daily/2026-01"] == m1["chunks"]["oura/daily/2026-01"]
    assert store.read(second, "daily").num_rows == 41


def test_resynced_rows_replace_old_values_by_key(tmp_path):
    store = Store(tmp_path)
    store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 10)}, "Import", at=WHEN)
    cid = store.commit("maya/oura", {"daily": daily(date(2026, 1, 5), 10, base=70)}, "Sync", at=WHEN)
    rows = {r["date"]: r["value"] for r in store.read(cid, "daily").to_pylist()}
    assert len(rows) == 14
    assert rows[date(2026, 1, 4)] == 58
    assert rows[date(2026, 1, 5)] == 70


def test_diff_counts_rows_added_per_type(tmp_path):
    store = Store(tmp_path)
    first = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 10)}, "Import", at=WHEN)
    tables = {
        "daily": schema.table("daily", [
            *daily(date(2026, 1, 11), 3).to_pylist(),
            *daily(date(2026, 1, 11), 3, type_="sleep.duration", unit="min", base=420).to_pylist(),
        ])
    }
    second = store.commit("maya/oura", tables, "Sync", at=WHEN)
    assert store.diff(first, second) == {"hr.resting": 3, "sleep.duration": 3}
    assert store.manifest(second)["added"] == {"hr.resting": 3, "sleep.duration": 3}


def test_commit_rejects_invalid_tables(tmp_path):
    store = Store(tmp_path)
    bad = daily(date(2026, 1, 1), 2, type_="hr")
    try:
        store.commit("maya/oura", {"daily": bad}, "Import", at=WHEN)
    except schema.SchemaError:
        return
    raise AssertionError("invalid table was committed")


def test_duckdb_reads_a_commit(tmp_path):
    store = Store(tmp_path)
    cid = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 40)}, "Import", at=WHEN)
    paths = store.chunk_paths(cid, "daily")
    avg = duckdb.sql(f"select avg(value) from read_parquet({[str(p) for p in paths]})").fetchall()[0][0]
    assert avg == 55 + 39 / 2


def test_commit_ids_are_deterministic(tmp_path):
    a = Store(tmp_path / "a").commit("maya/oura", {"daily": daily(date(2026, 1, 1), 5)}, "Import", at=WHEN)
    b = Store(tmp_path / "b").commit("maya/oura", {"daily": daily(date(2026, 1, 1), 5)}, "Import", at=WHEN)
    assert a == b


def test_an_import_with_nothing_new_keeps_the_head(tmp_path):
    store = Store(tmp_path)
    first = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 10)}, "Import", at=WHEN)
    subset = schema.table("daily", daily(date(2026, 1, 1), 10).to_pylist()[2:7])
    again = store.commit("maya/oura", {"daily": subset}, "Import again",
                         at=WHEN + timedelta(days=1), allow_empty=False)
    assert again == first
    assert store.head("maya/oura") == first
    assert len(list((tmp_path / "commits").glob("*.json"))) == 1


def test_a_replace_commit_holds_only_the_new_tables_and_keeps_the_parent_link(tmp_path):
    store = Store(tmp_path)
    both = {"daily": pa.concat_tables([daily(date(2026, 1, 1), 10), daily(date(2026, 1, 1), 10, type_="steps.total", unit="count", base=8000)])}
    first = store.commit("outside/x/1", both, "Read", at=WHEN)
    fewer = store.commit("outside/x/1", {"daily": daily(date(2026, 1, 3), 5)}, "Read", at=WHEN + timedelta(days=1), allow_empty=False, replace=True)
    rows = store.read(fewer, "daily").to_pylist()
    assert store.manifest(fewer)["parent"] == first
    assert {r["type"] for r in rows} == {"hr.resting"} and sorted(r["date"].day for r in rows) == [3, 4, 5, 6, 7]
    assert store.manifest(fewer)["counts"] == {"oura/daily/2026-01": {"hr.resting": 5}}


def test_a_replace_commit_of_what_the_head_holds_keeps_the_head(tmp_path):
    store = Store(tmp_path)
    first = store.commit("outside/x/1", {"daily": daily(date(2026, 1, 1), 10)}, "Read", at=WHEN)
    again = store.commit("outside/x/1", {"daily": daily(date(2026, 1, 1), 10)}, "Read", at=WHEN + timedelta(days=1), allow_empty=False, replace=True)
    assert again == first
    assert len(list((tmp_path / "commits").glob("*.json"))) == 1
    subset = schema.table("daily", daily(date(2026, 1, 1), 10).to_pylist()[2:4])
    assert store.commit("outside/x/1", {"daily": subset}, "Sync", at=WHEN, allow_empty=False) == first
    assert store.commit("outside/x/1", {"daily": subset}, "Read", at=WHEN, allow_empty=False, replace=True) != first


def run_commit_cli(store_root, *args):
    return subprocess.run([sys.executable, "-m", "selftrials_core.store", "--store", str(store_root), *map(str, args)],
                          capture_output=True, text=True)


def write_tables(folder, tables):
    folder.mkdir(parents=True, exist_ok=True)
    for shape in schema.SHAPES:
        pq.write_table(tables.get(shape, schema.empty(shape)), folder / f"{shape}.parquet")


def test_cli_commits_an_importers_parquet_folder(tmp_path):
    tables = tmp_path / "out"
    write_tables(tables, {"daily": daily(date(2026, 1, 30), 5, source="apple.apple_watch")})
    proc = run_commit_cli(tmp_path / "store", "--repo", "maya/oura", "--tables", tables, "--message",
                          "Import Apple Health export", "--at", "2026-02-05T08:00:00+00:00", "--parent", "none")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    store = Store(tmp_path / "store")
    assert out["commit"] == store.head("maya/oura")
    assert out["parent"] is None and out["changed"] is True
    assert out["added"] == {"hr.resting": 5}
    assert out["sources"] == ["apple.apple_watch"]
    assert store.manifest(out["commit"])["message"] == "Import Apple Health export"


def test_cli_leaves_a_lab_out_of_the_sources_it_reports(tmp_path):
    tables = tmp_path / "out"
    lab = schema.table("result", [{"date": date(2026, 1, 30), "t": None, "tz_offset_min": None, "type": "lab.ldl_c", "value": 99.0,
                                   "text": None, "comparator": None, "unit": "mg_dL", "ref_low": None, "ref_high": None,
                                   "source": "apple.st_mary_s_hospital", "attrs": None}]).cast(schema.SHAPES["result"])
    write_tables(tables, {"daily": daily(date(2026, 1, 30), 2, source="apple.apple_watch"), "result": lab})
    proc = run_commit_cli(tmp_path / "store", "--repo", "maya/apple", "--tables", tables, "--message", "Import",
                          "--at", "2026-02-05T08:00:00+00:00", "--parent", "none")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["sources"] == ["apple.apple_watch"]


def test_cli_refuses_when_the_head_moved_since_the_import_started(tmp_path):
    store = Store(tmp_path / "store")
    head = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 3)}, "Sync", at=WHEN)
    tables = tmp_path / "out"
    write_tables(tables, {"daily": daily(date(2026, 1, 10), 3)})
    proc = run_commit_cli(tmp_path / "store", "--repo", "maya/oura", "--tables", tables, "--message", "Import",
                          "--at", "2026-02-05T08:00:00+00:00", "--parent", "none")
    assert proc.returncode == 3
    assert "changed while" in proc.stderr
    assert store.head("maya/oura") == head


def test_cli_reports_an_unchanged_import_without_a_new_version(tmp_path):
    store = Store(tmp_path / "store")
    head = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 10)}, "Sync", at=WHEN)
    tables = tmp_path / "out"
    write_tables(tables, {"daily": schema.table("daily", daily(date(2026, 1, 1), 10).to_pylist()[1:5])})
    proc = run_commit_cli(tmp_path / "store", "--repo", "maya/oura", "--tables", tables, "--message", "Import",
                          "--at", "2026-02-05T08:00:00+00:00", "--parent", head)
    out = json.loads(proc.stdout)
    assert out == {"commit": head, "parent": head, "changed": False, "added": {}, "sources": ["oura"]}


def test_amend_replaces_head_and_counts_from_its_parent(tmp_path):
    store = Store(tmp_path)
    base = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 10)}, "Import", at=WHEN)
    morning = store.commit("maya/oura", {"daily": daily(date(2026, 1, 11), 1)}, "Jan 11 sync", at=WHEN)
    evening = store.commit(
        "maya/oura", {"daily": daily(date(2026, 1, 12), 1)}, "Jan 11 sync", at=WHEN + timedelta(hours=9), amend=True
    )
    m = store.manifest(evening)
    assert m["parent"] == base
    assert m["added"] == {"hr.resting": 2}
    assert store.head("maya/oura") == evening
    assert store.read(evening, "daily").num_rows == 12
    assert store.manifest(morning)["parent"] == base


def test_amend_without_a_head_is_a_plain_commit(tmp_path):
    store = Store(tmp_path)
    cid = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 3)}, "Sync", at=WHEN, amend=True)
    assert store.manifest(cid)["parent"] is None


def test_a_revised_value_is_a_new_version_when_empty_ones_are_skipped(tmp_path):
    store = Store(tmp_path)
    head = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 5)}, "Import", at=WHEN)
    revised = store.commit("maya/oura", {"daily": daily(date(2026, 1, 2), 1, base=90)}, "Sync", at=WHEN, allow_empty=False)
    assert revised != head and store.manifest(revised)["parent"] == head


def test_fold_lets_later_batches_win_by_key(tmp_path):
    from selftrials_core.store import fold

    merged = fold("daily", [daily(date(2026, 1, 1), 3), daily(date(2026, 1, 3), 2, base=80)])
    values = {r["date"]: r["value"] for r in merged.to_pylist()}
    assert values == {date(2026, 1, 1): 55, date(2026, 1, 2): 56, date(2026, 1, 3): 80, date(2026, 1, 4): 81}


def test_message_can_be_written_from_what_the_commit_added(tmp_path):
    store = Store(tmp_path)
    store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 4)}, "Import", at=WHEN)
    tables = {"daily": pa.concat_tables([daily(date(2026, 1, 5), 2), daily(date(2026, 1, 5), 1, source="whoop")])}
    cid = store.commit("maya/oura", tables, lambda added, by_source: f"+{added['hr.resting']} {by_source}", at=WHEN)
    assert store.manifest(cid)["message"] == "+3 {'oura': {'hr.resting': 2}, 'whoop': {'hr.resting': 1}}"


def record(tmp_path):
    """Vera's record over two versions (Oura, Withings and a `withings.sleep` stream, then Garmin), and Ana's holding one
    Withings month byte-identical to Vera's, so the two repos share that chunk."""
    store = Store(tmp_path / "store")
    shared = daily(date(2026, 1, 1), 5, base=70, source="withings")
    first = store.commit("vera/record", {"daily": pa.concat_tables([
        daily(date(2026, 1, 1), 5), shared, daily(date(2026, 1, 1), 3, type_="sleep.duration", unit="min", base=420, source="withings.sleep"),
    ])}, "Import", at=WHEN)
    second = store.commit("vera/record", {"daily": daily(date(2026, 2, 1), 4, type_="steps.total", unit="count", base=8000, source="garmin")},
                          "Sync", at=WHEN + timedelta(days=1))
    ana = store.commit("ana/record", {"daily": pa.concat_tables([shared, daily(date(2026, 3, 1), 2, base=60, source="withings")])},
                       "Import", at=WHEN)
    return store, first, second, ana


def chunk_files(root):
    return {p.stem for p in (root / "chunks").rglob("*.parquet")}


def test_forget_source_takes_one_vendor_out_of_every_version_of_a_repo(tmp_path):
    store, first, second, ana = record(tmp_path)
    before = chunk_files(store.root)
    ana_manifest = store.manifest(ana)
    vera_withings = {d for k, d in store.manifest(second)["chunks"].items() if k.startswith("withings")}
    shared = store.manifest(first)["chunks"]["withings/daily/2026-01"]
    out = store.forget_source("vera/record", "Withings", WHEN + timedelta(days=2))

    head = store.head("vera/record")
    assert head not in (first, second) and out["commit"] == head and out["parent"] == second
    assert store.manifest(head)["message"] == "Removed Withings data" and store.manifest(head)["parent"] == second
    assert out["sources"] == ["garmin", "oura"] and out["types"] == ["hr.resting", "steps.total"] and out["held"] == ["hr.resting", "sleep.duration"]
    assert out["rewritten"] == [{"id": i, "added": store.manifest(i)["added"]} for i in sorted([first, second])]
    cid = head
    while cid:
        m = store.manifest(cid)
        assert not any(k.split("/")[0].startswith("withings") for k in [*m["chunks"], *m["counts"]])
        assert m["redacted"] == [{"source": "withings", "at": (WHEN + timedelta(days=2)).isoformat(), "types": ["hr.resting", "sleep.duration"]}]
        cid = m["parent"]
    assert (tmp_path / "store" / "commits" / f"{first}.json").exists() and (tmp_path / "store" / "commits" / f"{second}.json").exists()
    assert store.manifest(first)["added"] == {"hr.resting": 5} and store.manifest(second)["added"] == {"steps.total": 4}
    assert {r["source"] for r in store.read(head, "daily").to_pylist()} == {"oura", "garmin"}
    assert store.manifest(ana) == ana_manifest
    assert chunk_files(store.root) == before - (vera_withings - {shared}) and shared in chunk_files(store.root)
    assert {r["value"] for r in store.read(ana, "daily").to_pylist()} >= {70.0, 60.0}


def test_forget_source_removes_cached_copies_of_the_chunks_it_deletes(tmp_path):
    store, first, _, _ = record(tmp_path)
    sleep = store.manifest(first)["chunks"]["withings.sleep/daily/2026-01"]
    oura = store.manifest(first)["chunks"]["oura/daily/2026-01"]
    cache = tmp_path / "cache" / "visible"
    cache.mkdir(parents=True)
    (cache / f"{sleep}-abc.parquet").write_bytes(b"x")
    (cache / f"{oura}-abc.parquet").write_bytes(b"x")
    store.forget_source("vera/record", "withings", WHEN + timedelta(days=2))
    assert [p.name for p in cache.iterdir()] == [f"{oura}-abc.parquet"]


def test_forget_source_twice_changes_nothing(tmp_path):
    store, *_ = record(tmp_path)
    once = store.forget_source("vera/record", "withings", WHEN + timedelta(days=2))
    files = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    again = store.forget_source("vera/record", "withings", WHEN + timedelta(days=3))
    assert again["commit"] is None and again["removed"] == 0 and again["head"] == once["head"]
    assert (again["rewritten"], again["held"], again["message"]) == (once["rewritten"], once["held"], "Removed Withings data")
    assert {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()} == files


def test_forget_source_before_a_time_leaves_later_versions(tmp_path):
    store, first, second, _ = record(tmp_path)
    store.commit("vera/record", {"daily": daily(date(2026, 4, 1), 2, base=72, source="withings")},
                 "Sync", at=WHEN + timedelta(days=5))
    later = store.head("vera/record")
    out = store.forget_source("vera/record", "withings", WHEN + timedelta(days=2), before=WHEN + timedelta(days=2))
    assert out["commit"] is None and store.head("vera/record") == later
    assert {r["id"] for r in out["rewritten"]} == {first, second}
    assert "withings/daily/2026-04" in store.manifest(later)["chunks"] and "withings/daily/2026-01" in store.manifest(later)["chunks"]
    assert store.verify(later)["ok"]


def test_verify_tells_a_fresh_version_from_a_redacted_one_and_a_tampered_chunk(tmp_path):
    store, first, second, ana = record(tmp_path)
    assert store.verify(second) == {"commit": second, "manifest": "ok", "missing": [], "corrupt": [], "still_named": [], "ok": True}
    store.forget_source("vera/record", "withings", WHEN + timedelta(days=2))
    assert store.verify(first) | {"commit": None} == {"commit": None, "manifest": "redacted", "missing": [], "corrupt": [], "still_named": [], "ok": True}
    assert store.verify(store.head("vera/record"))["manifest"] == "ok"
    oura = store._chunk_path(store.manifest(second)["chunks"]["oura/daily/2026-01"])
    oura.write_bytes(oura.read_bytes() + b"!")
    assert store.verify(second)["corrupt"] == ["oura/daily/2026-01"] and not store.verify(second)["ok"]
    store._chunk_path(store.manifest(ana)["chunks"]["withings/daily/2026-03"]).unlink()
    assert store.verify(ana)["missing"] == ["withings/daily/2026-03"] and not store.verify(ana)["ok"]
    path = store.root / "commits" / f"{ana}.json"
    path.write_text(path.read_text().replace('"Import"', '"Edited"'))
    assert store.verify(ana)["manifest"] == "mismatch"
    marked = store.root / "commits" / f"{first}.json"
    m = json.loads(marked.read_text())
    m["counts"]["withings/daily/2026-01"] = {"hr.resting": 5}
    marked.write_text(json.dumps(m, sort_keys=True))
    assert store.verify(first)["still_named"] == ["withings/daily/2026-01"] and not store.verify(first)["ok"]


def test_forget_source_cut_short_finishes_its_own_plan_on_the_next_run(tmp_path, monkeypatch):
    from selftrials_core import store as store_module

    store, first, second, ana = record(tmp_path)
    theirs = set(store.manifest(ana)["chunks"].values())
    gone = {d for i in (first, second) for k, d in store.manifest(i)["chunks"].items() if k.startswith("withings")} - theirs
    writes, real = [], store_module.write_atomic

    def failing(path, data):
        writes.append(path.name)
        if len(writes) == 3:
            raise OSError("disk went away")
        real(path, data)
    monkeypatch.setattr(store_module, "write_atomic", failing)
    try:
        store.forget_source("vera/record", "withings", WHEN + timedelta(days=2))
    except OSError:
        pass
    monkeypatch.setattr(store_module, "write_atomic", real)
    assert store.head("vera/record") == second and (store.root / "refs" / "vera" / "record.forget-withings.json").exists()
    out = store.forget_source("vera/record", "withings", WHEN + timedelta(days=9))
    removals = [m for m in (json.loads(p.read_text()) for p in (store.root / "commits").glob("*.json")) if m.get("removed") == "withings"]
    assert len(removals) == 1 and out["commit"] == store.head("vera/record") and out["at"] == (WHEN + timedelta(days=2)).isoformat()
    assert removals[0]["created_at"] == (WHEN + timedelta(days=2)).isoformat() and removals[0]["message"] == "Removed Withings data"
    assert not any(k.startswith("withings") for m in (store.manifest(first), store.manifest(second)) for k in m["chunks"])
    assert not any(store.verify(i)["still_named"] for i in (first, second, out["commit"]))
    assert not (store.root / "refs" / "vera" / "record.forget-withings.json").exists()
    assert gone and not gone & chunk_files(store.root) and theirs <= chunk_files(store.root)
    assert store.forget_source("vera/record", "withings", WHEN + timedelta(days=10))["commit"] is None


def test_a_journal_left_by_a_crash_is_finished_as_planned_and_never_takes_over_a_later_call(tmp_path, monkeypatch):
    """The layout of the reviewer's stale.py: a crash at a chunk's unlink, Garmin synced again, then a replay of an older
    deletion. The journal finishes on its own versions; the replay's scope leaves the new Garmin month alone."""
    store = Store(tmp_path / "store")
    store.commit("vera/r", {"daily": daily(date(2026, 1, 1), 5, source="garmin")}, "a", at=WHEN)
    store.commit("vera/r", {"daily": daily(date(2026, 1, 1), 5, base=60, source="oura")}, "b", at=WHEN + timedelta(days=1))
    old = {d for k, d in store.manifest(store.head("vera/r"))["chunks"].items() if k.startswith("garmin")}
    real = Path.unlink

    def crash(self, missing_ok=False):
        if "chunks" in str(self):
            raise OSError("crash at unlink")
        return real(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", crash)
    try:
        store.forget_source("vera/r", "garmin", WHEN + timedelta(days=2))
    except OSError:
        pass
    monkeypatch.setattr(Path, "unlink", real)
    assert (store.root / "refs" / "vera" / "r.forget-garmin.json").exists()
    synced = store.commit("vera/r", {"daily": daily(date(2026, 3, 1), 3, base=80, source="garmin")}, "reconnect sync", at=WHEN + timedelta(days=40))
    new = store.manifest(synced)["chunks"]["garmin/daily/2026-03"]
    out = store.forget_source("vera/r", "garmin", WHEN + timedelta(hours=12), before=WHEN + timedelta(hours=12))
    assert out["at"] == (WHEN + timedelta(days=2)).isoformat() and store.head("vera/r") == synced
    assert "garmin/daily/2026-03" in store.manifest(synced)["chunks"] and new in chunk_files(store.root)
    assert not old & chunk_files(store.root)
    assert not (store.root / "refs" / "vera" / "r.forget-garmin.json").exists()
def run_collect(store_root, *args, wait=True):
    cmd = [sys.executable, "-m", "selftrials_core.store", "collect", "--store", str(store_root), *map(str, args)]
    return subprocess.run(cmd, capture_output=True, text=True) if wait else subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_a_commit_that_dies_writing_its_manifest_leaves_no_half_version(tmp_path, monkeypatch):
    from selftrials_core import store as store_mod

    def crash(*_):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.os, "replace", crash)
    store = Store(tmp_path)
    try:
        store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 3)}, "Import", at=WHEN)
    except OSError:
        pass
    assert [p.name for p in (tmp_path / "commits").glob("*.json")] == []


def test_a_chunk_cut_off_mid_write_is_never_where_a_retry_would_reuse_it(tmp_path, monkeypatch):
    from pathlib import Path

    real = Path.write_bytes

    def killed(self, data):
        real(self, data[: len(data) // 2])
        raise KeyboardInterrupt("the import was killed")

    monkeypatch.setattr(Path, "write_bytes", killed)
    store = Store(tmp_path)
    try:
        store.commit("ana/health-record", {"daily": daily(date(2026, 3, 1), 20)}, "Import", at=WHEN)
    except KeyboardInterrupt:
        pass
    monkeypatch.setattr(Path, "write_bytes", real)
    assert list((tmp_path / "chunks").rglob("*.parquet")) == []
    again = store.commit("ana/health-record", {"daily": daily(date(2026, 3, 1), 20)}, "Import", at=WHEN)
    assert store.read(again, "daily").num_rows == 20


def test_a_torn_chunk_an_older_build_left_is_written_whole_again(tmp_path):
    import hashlib
    import io

    from selftrials_core.store import _canonical

    store = Store(tmp_path)
    t = daily(date(2026, 3, 1), 20)
    buf = io.BytesIO()
    pq.write_table(_canonical("daily", t), buf, compression="zstd")
    whole = buf.getvalue()
    torn = store._chunk_path(hashlib.sha256(whole).hexdigest()[:32])
    torn.parent.mkdir(parents=True)
    torn.write_bytes(whole[: len(whole) // 2])
    cid = store.commit("ana/health-record", {"daily": t}, "Import", at=WHEN)
    assert store.read(cid, "daily").num_rows == 20


def test_two_writers_of_one_file_never_share_a_temporary_name(tmp_path, monkeypatch):
    import threading
    import time
    from pathlib import Path

    from selftrials_core.store import write_atomic

    real = Path.write_bytes

    def slow(self, data):
        real(self, data)
        time.sleep(0.2)

    monkeypatch.setattr(Path, "write_bytes", slow)
    failed = []

    def write(body):
        try:
            write_atomic(tmp_path / "ref", body)
        except OSError as e:
            failed.append(e)

    threads = [threading.Thread(target=write, args=(b,)) for b in (b"one", b"two")]
    for t in threads:
        t.start()
        time.sleep(0.05)
    for t in threads:
        t.join()
    assert failed == []
    assert (tmp_path / "ref").read_bytes() in (b"one", b"two")
    assert [p.name for p in tmp_path.iterdir()] == ["ref"]


def test_a_chunk_no_version_names_is_collected_with_its_copies_after_a_crash(tmp_path):
    store = Store(tmp_path / "store")
    kept = store.commit("maya/oura", {"daily": daily(date(2026, 1, 1), 3)}, "Import", at=WHEN)
    named = next(iter(store.manifest(kept)["chunks"].values()))
    stray = store.put_chunk(daily(date(2026, 2, 1), 3, base=70))
    visible = tmp_path / "cache" / "visible"
    visible.mkdir(parents=True)
    (visible / f"{named}-0123456789abcdef.parquet").write_bytes(b"x")
    (visible / f"{stray}-0123456789abcdef.parquet").write_bytes(b"x")
    proc = run_collect(tmp_path / "store")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"versions": 0, "chunks": 1, "copies": 1}
    assert {p.stem for p in (tmp_path / "store" / "chunks").rglob("*.parquet")} == {named}
    assert [p.name.split("-")[0] for p in visible.iterdir()] == [named]
    assert store.read(kept, "daily").num_rows == 3


def test_a_version_that_cannot_be_read_keeps_every_chunk_but_not_a_forgotten_members_versions(tmp_path):
    store = Store(tmp_path)
    gone = store.commit("rr.eve/health-record", {"daily": daily(date(2026, 1, 1), 3)}, "eve's", at=WHEN)
    kept = store.commit("rr.ben/health-record", {"daily": daily(date(2026, 2, 1), 3, base=70)}, "ben's", at=WHEN)
    stray = store.put_chunk(daily(date(2026, 3, 1), 3, base=90))
    (tmp_path / "commits" / "broken.json").write_text("")
    proc = run_collect(tmp_path, "--forget-owner", "rr.eve")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"versions": 1, "chunks": 0, "copies": 0, "unreadable": ["broken"]}
    assert not (tmp_path / "commits" / f"{gone}.json").exists()
    assert store._chunk_path(stray).exists()
    assert store.read(kept, "daily").num_rows == 3


def test_a_shared_hold_on_the_store_lets_commits_through_and_keeps_collection_waiting(tmp_path):
    import time

    store = Store(tmp_path)
    store.commit("rr.cat/health-record", {"daily": daily(date(2026, 1, 5), 2)}, "cat's", at=WHEN)
    release = tmp_path / "release"
    hold = subprocess.Popen([sys.executable, "-m", "selftrials_core.store", "hold", "--store", str(tmp_path), "--until", str(release)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert hold.stdout.readline().strip() == "held"
    started = time.monotonic()
    store.commit("rr.dan/health-record", {"daily": daily(date(2026, 1, 5), 3)}, "dan's", at=WHEN)
    assert time.monotonic() - started < 2
    collecting = run_collect(tmp_path, "--forget-owner", "rr.cat", wait=False)
    try:
        collecting.wait(timeout=1.5)
        raise AssertionError("collection ran while the store was held")
    except subprocess.TimeoutExpired:
        pass
    release.touch()
    assert hold.wait(timeout=10) == 0, hold.stderr.read()
    assert collecting.wait(timeout=30) == 0, collecting.stderr.read()


def test_a_hold_lets_go_when_the_process_it_watches_dies(tmp_path):
    release = tmp_path / "release"
    node = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    hold = subprocess.Popen([sys.executable, "-m", "selftrials_core.store", "hold", "--store", str(tmp_path), "--until", str(release),
                             "--watch", str(node.pid), "--most", "30"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert hold.stdout.readline().strip() == "held", hold.stderr.read()
        node.kill()
        node.wait()
        assert hold.wait(timeout=5) == 0
        assert run_collect(tmp_path).returncode == 0
    finally:
        hold.kill()


class Paused(Store):
    """A commit stopped between writing its first chunk and naming it, while `during` runs."""

    def __init__(self, root, during):
        super().__init__(root)
        self.during, self.fired = during, False

    def put_chunk(self, t):
        digest = super().put_chunk(t)
        if not self.fired:
            self.fired = True
            self.during()
        return digest


def test_deleting_a_record_waits_for_a_commit_that_reuses_its_chunk(tmp_path):
    store = Store(tmp_path)
    store.commit("rr.cat/health-record", {"daily": daily(date(2026, 1, 5), 2)}, "cat's version", at=WHEN)
    held = {}

    def delete_cat():
        held["proc"] = run_collect(tmp_path, "--forget-repo", "rr.cat/health-record", wait=False)
        try:
            held["proc"].wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            held["waited"] = True

    dan = Paused(tmp_path, delete_cat).commit("rr.dan/health-record", {"daily": daily(date(2026, 1, 5), 2)}, "dan's version", at=WHEN)
    assert held.get("waited"), "the deletion ran while dan's commit held a chunk it hadn't named yet"
    assert held["proc"].wait(timeout=30) == 0, held["proc"].stderr.read()
    assert all(store._chunk_path(d).exists() for d in store.manifest(dan)["chunks"].values())
    assert store.read(dan, "daily").num_rows == 2
    assert [json.loads(p.read_text())["repo"] for p in (tmp_path / "commits").glob("*.json")] == ["rr.dan/health-record"]


def test_deleting_a_member_during_their_own_commit_leaves_nothing_of_theirs(tmp_path):
    store = Store(tmp_path)
    store.commit("rr.ida/health-record", {"daily": daily(date(2026, 1, 5), 2)}, "first", at=WHEN)
    held = {}

    def delete_ida():
        held["proc"] = run_collect(tmp_path, "--forget-owner", "rr.ida", wait=False)
        try:
            held["proc"].wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            held["waited"] = True

    Paused(tmp_path, delete_ida).commit("rr.ida/health-record", {"daily": daily(date(2026, 1, 25), 14)}, "second", at=WHEN)
    assert held.get("waited")
    assert held["proc"].wait(timeout=30) == 0, held["proc"].stderr.read()
    assert list((tmp_path / "commits").glob("*.json")) == []
    assert list((tmp_path / "chunks").rglob("*.parquet")) == []
