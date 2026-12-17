"""wger and SparkyFitness, as the worker fetches them from a member's own server. Fixtures follow each app's API
serializers (wger 2.8, SparkyFitness at 4acd1646) with made-up values."""

import json
from datetime import date, timedelta

import pytest

from conftest import FIXTURES, rows
from selftrials_core import schema
from selftrials_core.store import fold
from selftrials_ingest import sync

LIVE = FIXTURES / "live"
LB = 0.45359237


def _normalize(provider: str, edit=None):
    docs = json.loads((LIVE / f"{provider}.json").read_text())
    if edit:
        edit(docs)
    result = sync.normalize(provider, docs)
    for shape, table in result.tables.items():
        schema.validate(shape, table)
    return result


def _daily(result, kind):
    return {r["date"]: r["value"] for r in rows(result, "daily", type=kind)}


def _local(r, key):
    return (r[key] + timedelta(minutes=r["tz_offset_min"])).replace(tzinfo=None)


def test_wger_reads_hand_logged_body_measures_in_their_units_and_leaves_synced_ones_out():
    result = _normalize("wger")
    weights = rows(result, "sample", type="weight")
    assert [round(r["value"], 2) for r in weights] == [81.4, round(179 * LB, 2)]
    assert all(r["source"] == "wger" for r in weights)
    assert [r["value"] for r in rows(result, "sample", type="body_fat")] == [18.5]
    assert [r["value"] for r in rows(result, "sample", type="bp.systolic")] == [118]
    assert _daily(result, "hr.resting") == {date(2026, 12, 6): 52}
    assert "left out 1 body reading that came from a watch or phone app" in result.warnings[0]


def test_wger_sums_a_session_s_sets_like_hevy_and_gathers_loose_sets_into_their_day():
    result = _normalize("wger")
    workouts = rows(result, "interval", type="workout")
    first, loose = sorted(workouts, key=lambda r: r["start"])
    assert _local(first, "start").isoformat() == "2026-12-04T18:00:00"
    assert first["value"] == 65 * 60
    assert json.loads(first["attrs"]) == {"sport": "strength", "sets": 4, "reps": 18, "volume_kg": round(1000 + 135 * LB * 8, 1)}
    assert json.loads(loose["attrs"])["volume_kg"] == 1200
    assert loose["value"] is None and loose["end"] == loose["start"]
    assert _daily(result, "strength.volume") == {date(2026, 12, 4): round(1000 + 135 * LB * 8, 1), date(2026, 12, 6): 1200}


def test_wger_food_is_each_ingredient_per_100_g_times_what_was_eaten_on_the_local_day():
    energy = _daily(_normalize("wger"), "nutrition.energy")
    # 80 g and, late that evening, 20 g of oats at 379 kcal per 100 g, and two 50 g eggs at 143.
    assert energy == {date(2026, 12, 4): pytest.approx(379 + 143)}
    assert _daily(_normalize("wger"), "nutrition.sodium") == {date(2026, 12, 4): pytest.approx(148)}


def test_wger_skips_an_entry_whose_portion_it_could_not_read():
    result = _normalize("wger", lambda d: d.update(ingredientweightunit=[]))
    assert _daily(result, "nutrition.energy") == {date(2026, 12, 4): pytest.approx(379)}


def test_sparkyfitness_scales_each_food_by_servings_and_reads_water_as_drunk():
    result = _normalize("sparkyfitness")
    assert _daily(result, "nutrition.energy") == {date(2026, 12, 4): pytest.approx(2 * 95 + 1.5 * 165 + 2), date(2026, 12, 5): 125}
    assert _daily(result, "nutrition.caffeine") == {date(2026, 12, 4): 95}
    assert _daily(result, "nutrition.alcohol") == {date(2026, 12, 5): 14}
    assert _daily(result, "nutrition.water") == {date(2026, 12, 4): 1750}


def test_sparkyfitness_check_ins_are_metric_body_measures_at_local_noon_without_what_watches_write_there():
    result = _normalize("sparkyfitness")
    weights = rows(result, "sample", type="weight")
    assert [(_local(r, "t").isoformat(), r["value"]) for r in weights] == [("2026-12-04T12:00:00", 72.4), ("2026-12-06T12:00:00", 72.1)]
    assert [r["value"] for r in rows(result, "sample", type="muscle_mass")] == [31.2]
    assert _daily(result, "steps.total") == {} and _daily(result, "hr.resting") == {}


def test_sparkyfitness_workouts_one_session_per_day_and_nothing_a_watch_sent_or_a_plan_left_unstarted():
    result = _normalize("sparkyfitness")
    workouts = sorted(rows(result, "interval", type="workout"), key=lambda r: r["start"])
    assert len(workouts) == 2
    run, lift = workouts
    assert json.loads(run["attrs"]) == {"sport": "cardio", "kcal": 310, "distance_m": 5200, "hr_avg": 148}
    assert _local(lift, "start").isoformat() == "2026-12-05T18:00:00"
    assert json.loads(lift["attrs"]) == {"sport": "strength", "sets": 3, "reps": 18, "volume_kg": 1280}
    assert _daily(result, "strength.volume") == {date(2026, 12, 5): 1280}
    assert [w for w in result.warnings if "workout" in w] == [
        "left out 1 workout that came from a watch or phone app: connect that app itself to bring them in"]


def test_sparkyfitness_leaves_warm_ups_out_and_gathers_a_session_s_rows_when_the_server_sends_no_session():
    def older_build(docs):
        lift = next(e for e in docs["exercise_entries"] if e["id"] == "e3")
        lift["sets"].insert(0, {"set_number": 0, "set_type": "Warm-up", "reps": 10, "weight": 40})
        for e in docs["exercise_entries"]:
            if e["id"] in ("e2", "e3"):
                e.pop("session")
                e["exercise_source"] = "Workout Preset"
    result = _normalize("sparkyfitness", older_build)
    lifts = [r for r in rows(result, "interval", type="workout") if json.loads(r["attrs"])["sport"] == "strength"]
    assert [json.loads(r["attrs"]) for r in lifts] == [{"sport": "strength", "sets": 3, "reps": 18, "volume_kg": 1280}]


def test_sparkyfitness_reads_source_tags_in_any_case():
    def shout(docs):
        for e in docs["exercise_entries"]:
            e["exercise_source"] = (e["exercise_source"] or "").upper()
    assert len(rows(_normalize("sparkyfitness", shout), "interval", type="workout")) == 2


def test_sparkyfitness_keeps_only_nights_logged_by_hand():
    result = _normalize("sparkyfitness")
    assert len(rows(result, "interval", type="sleep.session")) == 1
    assert _daily(result, "sleep.duration") == {date(2026, 12, 4): 420}


@pytest.mark.parametrize("provider", ["wger", "sparkyfitness"])
def test_a_window_fetched_again_folds_onto_the_same_rows(provider):
    once, again = _normalize(provider), _normalize(provider)
    for shape, table in once.tables.items():
        if table.num_rows:
            assert fold(shape, [table, again.tables[shape]]).num_rows == table.num_rows, shape
