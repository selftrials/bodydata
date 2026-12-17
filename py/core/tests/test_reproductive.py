import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pyarrow.parquet as pq
import pytest
import yaml

from selftrials_core import reproductive, schema
from selftrials_core.store import Store

WHEN = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)
RAW = yaml.safe_load(reproductive.definition_path().read_text())


BATTERY = yaml.safe_load(reproductive.definition_path().with_name("reproductive-battery.yaml").read_text())
EXAMPLES = [(line, kind, text) for line, ex in RAW["examples"].items() for kind in ("match", "miss") for text in ex[kind]]


def test_every_line_of_the_definition_has_a_match_and_a_miss():
    lines = {"words", "prefixes", "phrases", "except", "still", "brands"}
    assert set(RAW["examples"]) == lines
    assert all(RAW["examples"][line]["match"] and RAW["examples"][line]["miss"] for line in lines)


@pytest.mark.parametrize(("line", "kind", "text"), EXAMPLES)
def test_the_shared_examples(line, kind, text):
    read = reproductive.is_name if line == "brands" else reproductive.is_text
    assert read(text) == (kind == "match")


def test_a_brand_counts_in_a_source_or_device_name_and_never_in_words_a_member_writes():
    for brand in RAW["brands"]:
        assert reproductive.is_name(brand.replace("_", " ")), brand
        assert not reproductive.is_text(brand.replace("_", " ")), brand
    assert reproductive.neutral_source("apple.natural_cycles") == "apple.app"


def test_the_reviewers_battery():
    assert [t for t in BATTERY["match"] if not reproductive.is_text(t)] == []
    assert [t for t in BATTERY["miss"] if reproductive.is_text(t)] == []
    assert [t for t in BATTERY["names"] if not reproductive.is_name(t)] == []


def test_registry_types_in_the_category():
    assert reproductive.is_type("menstrual.flow")
    assert reproductive.is_type("basal_body_temp")
    assert not reproductive.is_type("skin_temp")
    assert not reproductive.is_type("body_temp")
    assert not reproductive.is_type("no.such.type")
    flagged = {name for name, m in schema.labs_raw()["markers"].items() if m.get("reproductive")}
    cycle = {"ovulation.lh_test", "ovulation.day", "cycle.phase.menstrual", "cycle.phase.follicular", "cycle.phase.luteal"}
    assert reproductive.types() == frozenset({"menstrual.flow", "basal_body_temp", *cycle, *flagged})


def test_a_new_registry_type_that_sounds_reproductive_must_be_in_the_category():
    """Fails when someone adds, say, `ovulation.test` to types.yaml under another category: it would be collected."""
    for t in schema.registry().types.values():
        if reproductive.is_text(t.name) or reproductive.is_text(t.label):
            assert t.category == "reproductive", f"{t.name} reads as reproductive health but is filed under {t.category}"
        if t.category == "reproductive":
            assert t.sensitive, f"{t.name} is reproductive health data and must be marked sensitive"


def test_every_apple_identifier_is_caught_as_a_tag_too():
    """With collection on, Apple's category records arrive as tags; the tag backstop must still know them."""
    assert reproductive.apple() == frozenset(RAW["apple"])
    for hk in reproductive.apple():
        assert hk.startswith(("HKCategoryTypeIdentifier", "HKQuantityTypeIdentifier"))
        if hk.startswith("HKCategoryTypeIdentifier") and hk != "HKCategoryTypeIdentifierMenstrualFlow":
            assert reproductive.is_text(reproductive.apple_tag(hk)), hk


def test_oura_files_are_named_by_what_they_hold():
    assert reproductive.is_oura_file("dailycyclephases")
    assert reproductive.is_oura_file("cycleinsights")
    assert not reproductive.is_oura_file("restmodeperiod")
    assert not reproductive.is_oura_file("dailysleep")


def _day(day0: date, n: int, type_: str, unit: str, base: float, source="apple.iphone"):
    rows = [{"date": day0 + timedelta(days=i), "type": type_, "value": base + i, "unit": unit, "source": source} for i in range(n)]
    return schema.table("daily", rows)


def _tags(day0: date, tags: list[str], source="manual"):
    rows = [{"date": day0, "t": None, "tz_offset_min": None, "tag": t, "value": "yes", "note": None, "source": source} for t in tags]
    return schema.table("annotation", rows)


def _record(tmp_path):
    """Two versions of one record: both hold resting heart rate, flow days and a period tag beside an alcohol one."""
    store = Store(tmp_path / "store")
    flow = _day(date(2026, 1, 3), 4, "menstrual.flow", "level", 1)
    hr = _day(date(2026, 1, 1), 10, "hr.resting", "bpm", 55)
    first = store.commit("ana/health-record", {"daily": schema.table("daily", hr.to_pylist() + flow.to_pylist())}, "Import", at=WHEN)
    tags = _tags(date(2026, 1, 4), ["period", "alcohol"])
    second = store.commit("ana/health-record", {"annotation": tags}, "Check-ins", at=WHEN + timedelta(days=1))
    return store, first, second


def test_scrub_takes_the_category_out_of_every_version_and_keeps_their_ids(tmp_path):
    store, first, second = _record(tmp_path)
    before = {p for p in (tmp_path / "store" / "chunks").rglob("*.parquet")}
    old = store.manifest(first)["chunks"]["apple.iphone/daily/2026-01"]
    cache = tmp_path / "cache" / "visible"
    cache.mkdir(parents=True)
    (cache / f"{old}-0123456789abcdef.parquet").write_bytes(b"copy")
    report = reproductive.scrub(store, "ana/health-record")
    assert report == {"versions": 2, "rows": 5, "chunks_removed": 2}
    assert not list(cache.iterdir()), "a visible copy of a scrubbed chunk goes too"
    assert store.head("ana/health-record") == second
    for cid in (first, second):
        m = store.manifest(cid)
        assert all("menstrual.flow" not in per and "#period" not in per for per in m["counts"].values())
        assert "menstrual.flow" not in m["added"] and "#period" not in m["added"]
        daily = store.read(cid, "daily").to_pylist()
        assert {r["type"] for r in daily} == {"hr.resting"} and len(daily) == 10
    tags = store.read(second, "annotation").to_pylist()
    assert [t["tag"] for t in tags] == ["alcohol"]
    assert store.manifest(second)["counts"]["manual/annotation/2026-01"] == {"#alcohol": 1}
    after = {p for p in (tmp_path / "store" / "chunks").rglob("*.parquet")}
    assert len(before - after) == 2
    for p in after:
        assert not ({"menstrual.flow", "period"} & set(pq.read_table(p).to_pydict().get("type", []) + pq.read_table(p).to_pydict().get("tag", [])))


def test_scrub_reaches_a_version_a_later_sync_that_day_amended_away(tmp_path):
    store, first, second = _record(tmp_path)
    amended = store.commit("ana/health-record", {"annotation": _tags(date(2026, 1, 5), ["sauna"])}, "Sync", at=WHEN + timedelta(days=2), amend=True)
    assert store.head("ana/health-record") == amended and store.manifest(amended)["parent"] == first
    away = (tmp_path / "store" / "commits" / f"{second}.json")
    assert away.exists(), "the store keeps the amended-away manifest, which nothing points at"
    held = set(store.manifest(second)["chunks"].values())
    reproductive.scrub(store, "ana/health-record")
    body = json.loads(away.read_text())
    assert all("#period" not in per and "menstrual.flow" not in per for per in body["counts"].values())
    for p in (tmp_path / "store" / "chunks").rglob("*.parquet"):
        t = pq.read_table(p).to_pydict()
        assert not ({"menstrual.flow", "period"} & set(t.get("type", []) + t.get("tag", []))), f"{p.name} still holds the category"
    assert held - set(body["chunks"].values()), "the version now points at rewritten chunks"


def test_scrub_leaves_a_chunk_another_record_still_points_at(tmp_path):
    store, first, second = _record(tmp_path)
    shared = store.manifest(first)["chunks"]["apple.iphone/daily/2026-01"]
    other = store.commit("ben/copy", {}, "Copy", at=WHEN)
    body = store.manifest(other)
    body["chunks"] = {"apple.iphone/daily/2026-01": shared}
    (tmp_path / "store" / "commits" / f"{other}.json").write_text(json.dumps(body, sort_keys=True))
    reproductive.scrub(store, "ana/health-record")
    assert store._chunk_path(shared).exists()


def _holding(root) -> list[str]:
    """Chunks on disk that hold a row or tag of the category, whether or not a version still names them."""
    held = []
    for p in (root / "chunks").rglob("*.parquet"):
        t = pq.read_table(p).to_pydict()
        if {"menstrual.flow", "period"} & set(t.get("type", []) + t.get("tag", [])):
            held.append(p.stem)
    return held


def test_a_scrub_that_dies_after_rewriting_the_versions_is_finished_by_running_it_again(tmp_path, monkeypatch):
    store, first, second = _record(tmp_path)
    real, written = reproductive.write_atomic, []

    def dies(path, data):
        real(path, data)
        written.append(path)
        if len(written) == 2:
            raise RuntimeError("killed")

    monkeypatch.setattr(reproductive, "write_atomic", dies)
    with pytest.raises(RuntimeError):
        reproductive.scrub(store, "ana/health-record")
    monkeypatch.setattr(reproductive, "write_atomic", real)
    assert _holding(tmp_path / "store"), "the chunks that held it outlive the versions that named them"
    assert reproductive.scrub(store, "ana/health-record") == {"versions": 0, "rows": 0, "chunks_removed": 2}
    assert _holding(tmp_path / "store") == []


def test_scrub_renames_a_source_or_device_named_for_it_and_merges_what_then_shares_a_name(tmp_path):
    store = Store(tmp_path / "store")
    t = int(datetime(2026, 11, 2, 12, tzinfo=timezone.utc).timestamp() * 1e6)

    def sample(i, kind, value, source, device=None):
        unit = "degC" if kind == "basal_body_temp" else "bpm"
        return {"t": t + i, "tz_offset_min": 0, "type": kind, "value": value, "unit": unit, "source": source, "device": device}

    rows = [sample(0, "hr", 60.0, "apple.ovia_pregnancy", "Ovia Fertility Thermometer (T1), software 1.0"),
            sample(1, "basal_body_temp", 36.5, "apple.ovia_pregnancy"), sample(2, "hr", 61.0, "apple.flo"),
            sample(3, "hr", 62.0, "apple.app"), sample(4, "hr", 63.0, "apple.apple_watch", "Apple Watch (Watch6,2), software 10.2")]
    cid = store.commit("u/rec", {"sample": schema.table("sample", rows)}, "Nov 20 sync: apple.flo +1", at=WHEN)
    assert reproductive.scrub(store, "u/rec")["versions"] == 1
    m = store.manifest(cid)
    assert m["counts"] == {"apple.app/sample/2026-11": {"hr": 3}, "apple.apple_watch/sample/2026-11": {"hr": 1}}
    assert m["message"] == "Nov 20 sync"
    assert sorted((r["value"], r["source"], r["device"]) for r in store.read(cid, "sample").to_pylist()) == [
        (60.0, "apple.app", None), (61.0, "apple.app", None), (62.0, "apple.app", None),
        (63.0, "apple.apple_watch", "Apple Watch (Watch6,2), software 10.2")]
    assert _holding(tmp_path / "store") == []
    assert reproductive.neutral_message("Import Menstrual flow from a CSV") == "Import a CSV file"


def _kill_store(root):
    """Ben's September file shared with Ana's, then two monthly versions of Ana's, each with flow days and a period tag; the
    head's id sorts first."""
    store = Store(root)
    at = datetime(2026, 11, 1, tzinfo=timezone.utc)
    september = schema.table("daily", _day(date(2026, 9, 1), 5, "hr.resting", "bpm", 55, "csv").to_pylist()
                             + _day(date(2026, 9, 1), 3, "menstrual.flow", "level", 2, "csv").to_pylist())
    store.commit("ben/r", {"daily": september}, "Import a CSV file", at=at)
    store.commit("ana/r", {"daily": september}, "Import menstrual flow from a CSV file", at=at)
    for m in (10, 11):
        days = schema.table("daily", _day(date(2026, m, 1), 5, "hr.resting", "bpm", 56).to_pylist()
                            + _day(date(2026, m, 1), 2, "menstrual.flow", "level", 1).to_pylist())
        store.commit("ana/r", {"daily": days, "annotation": _tags(date(2026, m, 2), ["period", "alcohol"])}, f"Nov {m} sync: oura +2 nights",
                     at=at + timedelta(days=m))
    return store


def _dirty(store: Store, repo: str) -> list[str]:
    return [cid for cid in reproductive._versions(store, repo)
            if any(reproductive._caught(k.split("/")[1], c) for k, per in store.manifest(cid)["counts"].items() for c in per)]


@pytest.mark.parametrize("after", [1, 2])
def test_a_scrub_killed_after_any_manifest_leaves_the_head_showing_it_until_the_last_and_a_rerun_finishes(tmp_path, monkeypatch, after):
    store = _kill_store(tmp_path / "store")
    ben = set(store.manifest(store.head("ben/r"))["chunks"].values())
    real, written = reproductive.write_atomic, []

    def killed(path, data):
        real(path, data)
        written.append(path)
        if len(written) == after:
            raise SystemExit(9)

    monkeypatch.setattr(reproductive, "write_atomic", killed)
    with pytest.raises(SystemExit):
        reproductive.scrub(store, "ana/r")
    monkeypatch.setattr(reproductive, "write_atomic", real)
    left = _dirty(store, "ana/r")
    assert left and store.head("ana/r") in left, "the head is rewritten last, so the record still shows what is left"
    reproductive.scrub(store, "ana/r")
    assert _dirty(store, "ana/r") == []
    assert all(n == 0 for n in (sum(1 for v in pq.read_table(p).to_pydict().get("type", []) if reproductive.is_type(v))
                                for p in (tmp_path / "store" / "chunks").rglob("*.parquet") if p.stem not in ben))
    assert all(store._chunk_path(d).exists() for d in ben), "the other member's shared chunk stays"


def test_scrub_with_nothing_to_take_changes_nothing(tmp_path):
    store = Store(tmp_path)
    cid = store.commit("cy/rec", {"daily": _day(date(2026, 1, 1), 3, "hr.resting", "bpm", 50)}, "Import", at=WHEN)
    raw = (tmp_path / "commits" / f"{cid}.json").read_bytes()
    assert reproductive.scrub(store, "cy/rec") == {"versions": 0, "rows": 0, "chunks_removed": 0}
    assert (tmp_path / "commits" / f"{cid}.json").read_bytes() == raw


def test_scrub_runs_from_the_command_line(tmp_path):
    store, first, second = _record(tmp_path)
    out = subprocess.run(
        [sys.executable, "-m", "selftrials_core.reproductive", "scrub", "--store", str(tmp_path / "store"), "--repo", "ana/health-record",
         ],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"versions": 2, "rows": 5, "chunks_removed": 2}


def test_scrub_takes_out_an_unlisted_lab_result_printed_under_the_category_s_name(tmp_path):
    store = Store(tmp_path / "store")
    row = {"date": date(2026, 1, 30), "t": None, "tz_offset_min": None, "value": None, "text": "Nonreactive",
           "comparator": None, "unit": "text", "ref_low": None, "ref_high": None, "source": "labreport.quest"}
    labs = [{**row, "type": "lab.other", "attrs": json.dumps({"name": "Treponema pallidum Ab"})},
            {**row, "type": "lab.other", "attrs": json.dumps({"name": "Ferritin, serum"})}]
    store.commit("ana/health-record", {"result": schema.table("result", labs)}, "Import", at=WHEN)
    reproductive.scrub(store, "ana/health-record")
    kept = store.read(store.head("ana/health-record"), "result").to_pylist()
    assert [json.loads(r["attrs"])["name"] for r in kept] == ["Ferritin, serum"]
