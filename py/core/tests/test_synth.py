import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median

import duckdb
import pyarrow.compute as pc
import pytest

from selftrials_core import schema, synth
from selftrials_core.store import Store

END = date(2026, 11, 12)


def daily_values(tables, type_, source=None):
    t = tables[source or next(iter(tables))]["daily"]
    t = t.filter(pc.equal(t["type"], type_))
    return {r["date"]: r["value"] for r in t.to_pylist()}


def tags(tables, tag):
    t = tables["manual"]["annotation"]
    return {r["date"] for r in t.filter(pc.equal(t["tag"], tag)).to_pylist() if r["value"] == "yes"}


@pytest.fixture(scope="module")
def oura_drinker():
    p = synth.Persona(handle="t.oura", devices=["oura"], days=240, end=END, seed=11,
                      drinks_per_week=2.5, logs_tags=True, wear_rate=1.0)
    return synth.generate(p)


@pytest.fixture(scope="module")
def cohort():
    return synth.personas(n=50, seed=7, end=END)


def test_cohort_is_deterministic_and_unique(cohort):
    again = synth.personas(n=50, seed=7, end=END)
    assert [p.handle for p in cohort] == [p.handle for p in again]
    assert len({p.handle for p in cohort}) == 50


def test_cohort_is_uneven_on_purpose(cohort):
    days = [p.days for p in cohort]
    assert min(days) < 60 and max(days) > 500 and median(days) >= 365
    assert any(p.devices == ["withings"] for p in cohort)
    assert any("dexcom" in p.devices for p in cohort)
    assert any(not p.public for p in cohort)
    assert any(not p.logs_tags for p in cohort)
    assert any(p.travel_trips for p in cohort)
    assert len({tuple(p.devices) for p in cohort}) >= 6


def test_some_people_stopped_syncing(cohort):
    lapsed = [p for p in cohort if p.end < END]
    assert 5 <= len(lapsed) <= 20
    assert all((END - p.end).days <= 120 for p in lapsed)


def test_bios_do_not_repeat_the_city(cohort):
    assert not any(p.city in p.bio for p in cohort)


def test_bios_fit_the_person(cohort):
    for p in cohort:
        if "glucose" in p.bio.lower() or "cgm" in p.bio.lower():
            assert "dexcom" in p.devices, (p.handle, p.bio)
        if p.devices == ["withings"]:
            assert "weigh" in p.bio.lower(), (p.handle, p.bio)
    assert len({p.bio for p in cohort}) == len(cohort)


def test_apple_sleepers_report_sdnn_never_rmssd():
    p = synth.Persona(handle="t.apple", devices=["apple"], days=40, end=END, seed=4)
    tables = synth.generate(p)["apple"]
    assert "hrv.rmssd.nightly" not in set(tables["daily"]["type"].to_pylist())
    sdnn = tables["sample"].filter(pc.equal(tables["sample"]["type"], "hrv.sdnn"))
    assert sdnn.num_rows >= 40
    assert 15 <= pc.min(sdnn["value"]).as_py() and pc.max(sdnn["value"]).as_py() <= 110


def test_apple_never_claims_metrics_it_does_not_measure():
    p = synth.Persona(handle="t.apple2", devices=["apple"], days=40, end=END, seed=6)
    types = set(synth.generate(p)["apple"]["daily"]["type"].to_pylist())
    assert not {"sleep.efficiency", "sleep.latency", "readiness.oura"} & types
    assert "sleep.duration" in types


def test_every_table_validates(oura_drinker):
    for shapes in oura_drinker.values():
        for shape, t in shapes.items():
            schema.validate(shape, t)


def test_generation_is_deterministic():
    p = synth.Persona(handle="t.det", devices=["whoop"], days=30, end=END, seed=3)
    a, b = synth.generate(p), synth.generate(p)
    assert a["whoop"]["daily"].equals(b["whoop"]["daily"])


def test_values_are_physiologically_plausible(oura_drinker):
    rhr = daily_values(oura_drinker, "hr.resting", "oura").values()
    sleep = daily_values(oura_drinker, "sleep.duration", "oura").values()
    assert 38 <= min(rhr) and max(rhr) <= 95
    assert 180 <= min(sleep) and max(sleep) <= 660


def test_stage_durations_add_up_to_total_sleep(oura_drinker):
    total = daily_values(oura_drinker, "sleep.duration", "oura")
    parts = [daily_values(oura_drinker, f"sleep.stage.{s}.duration", "oura") for s in ("deep", "rem", "light")]
    for d, minutes in total.items():
        assert sum(p[d] for p in parts) == minutes
        assert all(float(p[d]).is_integer() for p in parts)


def test_stage_intervals_match_daily_summaries(oura_drinker):
    t = oura_drinker["oura"]["interval"]
    sessions = t.filter(pc.equal(t["type"], "sleep.session")).to_pylist()
    deep = t.filter(pc.equal(t["type"], "sleep.stage.deep")).to_pylist()
    by_night = defaultdict(float)
    for r in deep:
        night = next(s for s in sessions if s["start"] <= r["start"] and r["end"] <= s["end"])
        wake_day = (night["end"] + timedelta(minutes=night["tz_offset_min"])).date()
        by_night[wake_day] += (r["end"] - r["start"]).total_seconds() / 60
    daily = daily_values(oura_drinker, "sleep.stage.deep.duration", "oura")
    for d, minutes in daily.items():
        assert abs(by_night[d] - minutes) <= 1.5, d


def test_weekend_sleep_runs_later(oura_drinker):
    mid = daily_values(oura_drinker, "sleep.midpoint", "oura")
    weekend = [v for d, v in mid.items() if d.weekday() >= 5]
    weekday = [v for d, v in mid.items() if d.weekday() < 5]
    assert mean(weekend) - mean(weekday) >= 20


def test_alcohol_lowers_nightly_hrv(oura_drinker):
    hrv = daily_values(oura_drinker, "hrv.rmssd.nightly", "oura")
    drank = tags(oura_drinker, "alcohol")
    assert len(drank) > 20
    on = mean(v for d, v in hrv.items() if d in drank)
    off = mean(v for d, v in hrv.items() if d not in drank)
    assert on < off * 0.95


def test_vendor_scores_come_only_from_their_vendor(oura_drinker):
    types = set(oura_drinker["oura"]["daily"]["type"].to_pylist())
    assert "readiness.oura" in types
    assert not any(t.endswith(".whoop") or t.endswith(".garmin") for t in types)


def test_travel_shifts_the_local_offset():
    p = synth.Persona(handle="t.trip", devices=["apple"], days=120, end=END, seed=5, home_tz_min=-300,
                      travel_trips=[(date(2026, 9, 1), 7, 60)])
    hr = synth.generate(p)["apple"]["sample"]
    offsets = set(hr.filter(pc.equal(hr["type"], "hr"))["tz_offset_min"].to_pylist())
    assert {-300, 60} <= offsets


def test_injected_protocol_effect_is_recoverable():
    run = synth.RunSpec(protocol="caffeine-cutoff", start=date(2026, 8, 1), outcome="sleep.stage.deep.duration",
                        effect=15.0, adherence=0.95, adherence_tag="cutoff_kept")
    p = synth.Persona(handle="t.run", devices=["oura"], days=200, end=END, seed=21, runs=[run], logs_tags=True)
    tables = synth.generate(p)
    deep = daily_values(tables, "sleep.stage.deep.duration", "oura")
    phases = synth.run_phases(run)
    on = [deep[d] for d, arm in phases.items() if arm == "B" and d in deep]
    off = [deep[d] for d, arm in phases.items() if arm == "A" and d in deep]
    assert 8 <= mean(on) - mean(off) <= 22


def test_heart_rate_has_off_wrist_gaps_like_a_real_ring(oura_drinker):
    hr = oura_drinker["oura"]["sample"]
    hr = hr.filter(pc.equal(hr["type"], "hr"))
    per_day = defaultdict(int)
    for t in hr["t"].to_pylist():
        per_day[t.date()] += 1
    counts = set(per_day.values())
    assert len(counts) > 10
    assert max(counts) <= 288


def test_cgm_users_produce_sensitive_glucose_samples():
    p = synth.Persona(handle="t.cgm", devices=["apple", "dexcom"], days=60, end=END, seed=8)
    glucose = synth.generate(p)["dexcom"]["sample"]
    assert glucose.num_rows > 1000
    assert set(glucose["type"].to_pylist()) == {"glucose"}
    assert schema.registry().types["glucose"].sensitive


def test_seed_writes_repos_history_and_social_graph(tmp_path):
    summary = synth.seed(tmp_path, n=6, seed=7, end=END, max_days=75)
    meta = json.loads((tmp_path / "seed.json").read_text())
    assert len(meta["users"]) == 6
    assert {"users", "repos", "commits", "stars", "follows", "runs"} <= meta.keys()
    store = Store(tmp_path / "store")
    for repo in meta["repos"]:
        head = store.head(repo["id"])
        assert head == repo["head"]
        chain = [c for c in meta["commits"] if c["repo"] == repo["id"]]
        assert len(chain) >= 2
    for c in meta["commits"]:
        assert not ("Sync" in c["message"] and "Import" in c["message"]), c["message"]
    repo = meta["repos"][0]
    paths = [str(p) for p in store.chunk_paths(repo["head"], "daily")]
    n = duckdb.sql(f"select count(*) from read_parquet({paths})").fetchall()[0][0]
    assert n > 0
    assert summary["users"] == 6
