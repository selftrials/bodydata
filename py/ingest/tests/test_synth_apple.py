import hashlib
import statistics
import zipfile
from datetime import timedelta

import pytest

from conftest import rows
from selftrials_ingest import apple, synth_apple


def by_day(result, kind: str) -> dict:
    return {r["date"]: r["value"] for r in rows(result, "daily", type=kind)}


@pytest.fixture(scope="module")
def export(tmp_path_factory):
    path = tmp_path_factory.mktemp("synth") / "export.xml"
    stats = synth_apple.generate(path, days=40, seed=3)
    return path, stats, apple.import_apple(path)


def test_the_file_reads_cleanly_and_reports_its_size(export):
    path, stats, result = export
    assert stats["bytes"] == path.stat().st_size
    assert stats["records"] > 40 * 1500
    assert result.stats["parse_errors"] == 0
    assert result.stats["bad_records"] == 0


def test_resting_heart_rate_lands_on_nearly_every_day(export):
    _, _, result = export
    resting = by_day(result, "hr.resting")
    assert len(resting) >= 34
    assert all(40 < v < 90 for v in resting.values())


def test_it_covers_the_types_people_care_about(export):
    _, _, result = export
    for kind in ("hr", "hrv.sdnn", "spo2", "resp_rate", "vo2max", "weight"):
        assert result.stats["types"].get(kind), kind
    for kind in ("steps.total", "active_energy.total", "sleep.duration", "sleep.stage.deep.duration"):
        assert len(by_day(result, kind)) >= 30, kind
    assert result.stats["types"]["workout"] >= 15
    assert any("route" in w for w in result.warnings)


def test_food_ecgs_and_lean_mass_come_in_too(export):
    path, stats, result = export
    for kind in ("nutrition.energy", "nutrition.protein", "nutrition.sodium", "nutrition.water"):
        assert len(by_day(result, kind)) >= 20, kind
    assert all(300 < v < 4000 for v in by_day(result, "nutrition.energy").values())
    lean = [r["value"] for r in rows(result, "sample", type="lean_mass")]
    assert lean and all(40 < v < 70 for v in lean)
    assert result.stats["types"]["ecg.recording"] == result.stats["ecg"]["read"] == stats["ecgs"] >= 1
    assert all(r["value"] == 30 for r in rows(result, "interval", type="ecg.recording"))


def test_beat_intervals_give_back_each_readings_sdnn(export):
    """Times to a hundredth of a second cost under 2 ms of SDNN; the generator's beats have no gaps, so none disagree."""
    _, _, result = export
    assert result.stats["beats"]["intervals"] > 40 * 100 and not result.stats["beats"].get("disagree")
    readings = sorted((r["t"], r["value"]) for r in rows(result, "sample", type="hrv.sdnn"))
    beats = sorted((r["t"], r["value"]) for r in rows(result, "sample", type="hr.beat_interval"))
    off = []
    for (start, stored), (end, _) in zip(readings, readings[1:] + [(readings[-1][0] + timedelta(days=1), 0)]):
        own = [v for t, v in beats if start <= t < end]
        assert 40 <= len(own) <= 100 and all(300 <= v <= 2000 for v in own)
        off.append(abs(statistics.stdev(own) - stored))
    assert max(off) < 2.5 and statistics.median(off) < 0.6


def test_lab_records_read_from_the_folders_beside_the_xml_when_asked(export):
    path, stats, result = export
    assert result.tables["result"].num_rows == 0 and result.stats["clinical_records"]["lab_result"] >= 11
    labs = apple.import_apple(path, labs=True)
    kinds = {r["type"] for r in rows(labs, "result")}
    assert {"lab.ldl_c", "lab.hba1c", "lab.tsh", "lab.glucose"} <= kinds
    assert labs.stats["labs"]["reports_skipped"] >= 1 and not labs.stats["labs"].get("missing_files")
    assert {r["source"] for r in rows(labs, "result")} <= {"apple.example_diagnostics", "apple.lakeside_clinic"}


def test_unit_conversions_are_exercised(export):
    _, _, result = export
    weights = [r["value"] for r in rows(result, "sample", type="weight")]
    spo2 = [r["value"] for r in rows(result, "sample", type="spo2")]
    assert weights and all(60 < w < 100 for w in weights)
    assert spo2 and all(88 <= v <= 100 for v in spo2)


def test_bulky_unmapped_types_are_present_like_a_real_watch_export(export):
    _, _, result = export
    skipped = result.stats["skipped_types"]
    assert skipped["HKQuantityTypeIdentifierBasalEnergyBurned"] > 40 * 300
    assert "HKCategoryTypeIdentifierAppleStandHour" in skipped


def test_owner_name_appears_in_the_file_but_not_in_sources(export):
    path, _, result = export
    assert "Avery’s Apple Watch".encode() in path.read_bytes()[:200_000]
    sources = {r["source"] for shape in ("sample", "interval", "daily") for r in result.tables[shape].to_pylist()}
    assert {"apple.apple_watch", "apple.iphone", "apple.withings"} <= sources
    assert not any("avery" in s for s in sources)


def test_the_plan_travels_and_follows_daylight_saving():
    plan = synth_apple.plan(days=730, seed=3)
    offsets = set(plan.tz.tolist())
    assert {-300, -240} <= offsets
    assert offsets & {60, 120}
    assert 0.85 < plan.worn.mean() < 0.99


def test_output_is_deterministic_and_zips_like_an_iphone_export(tmp_path):
    a, b = tmp_path / "a.xml", tmp_path / "b.xml"
    synth_apple.generate(a, days=5, seed=9)
    synth_apple.generate(b, days=5, seed=9)
    assert hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()
    archive = tmp_path / "export.zip"
    synth_apple.generate(archive, days=5, seed=9)
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        assert "apple_health_export/export.xml" in names
        assert "apple_health_export/export_cda.xml" in names
        assert any(n.startswith("apple_health_export/clinical-records/") for n in names)
        assert z.read("apple_health_export/export.xml") == a.read_bytes()
