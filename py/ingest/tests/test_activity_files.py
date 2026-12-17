import gzip
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pytest

from conftest import ENUM, UINT8, UINT16, UINT32, UINT32Z, FitWriter, fit_time, rows, running_fit
from selftrials_core import schema
from selftrials_core.store import Store
from selftrials_ingest import IMPORTERS
from selftrials_ingest.__main__ import main
from selftrials_ingest.activity_files import UNREADABLE, import_activity_files

UTC = timezone.utc
RIDE = datetime(2026, 3, 14, 15, 0, tzinfo=UTC)
WALK = datetime(2026, 3, 15, 9, 30, tzinfo=UTC)
LIFT = datetime(2026, 3, 16, 18, 0, tzinfo=UTC)
HAND = datetime(2026, 3, 17, 12, 0, tzinfo=UTC)
STRING = 0x07


def wahoo_ride(start: datetime = RIDE, file_type: int = 4) -> bytes:
    """A Wahoo ELEMNT ride the way its FIT files write it: no local time, heart rate every second, one session."""
    w = FitWriter()
    w.message(0, [(0, ENUM, file_type), (1, UINT16, 32), (2, UINT16, 31), (3, UINT32Z, 99887766),
                  (4, UINT32, fit_time(start)), (8, (STRING, "12s"), b"ELEMNT BOLT\x00")])
    for i, hr in enumerate([110, 118, 126, 131]):
        w.message(20, [(253, UINT32, fit_time(start) + i), (3, UINT8, hr)])
    end = fit_time(start) + 3600
    w.message(18, [(253, UINT32, end), (2, UINT32, fit_time(start)), (5, ENUM, 2), (6, ENUM, 0),
                   (7, UINT32, 3600000), (8, UINT32, 3480000), (9, UINT32, 2850000),
                   (11, UINT16, 820), (16, UINT8, 128), (17, UINT8, 162), (22, UINT16, 240)])
    return w.to_bytes()


def walk_gpx(start: datetime = WALK) -> str:
    """Strava's own GPX: its whitespace, `type`, and heart rate in Garmin's TrackPointExtension."""
    points = "".join(
        f'<trkpt lat="{40.7800 + i * 0.001:.4f}" lon="-73.9600"><ele>{12 + i}.0</ele>'
        f'<time>{(start + timedelta(minutes=i * 5)).strftime("%Y-%m-%dT%H:%M:%SZ")}</time>'
        f'<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>{95 + i}</gpxtpx:hr></gpxtpx:TrackPointExtension></extensions></trkpt>'
        for i in range(7))
    return (f'\n<?xml version="1.0" encoding="UTF-8"?>\n<gpx creator="StravaGPX" version="1.1" xmlns="http://www.topografix.com/GPX/1/1" '
            'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
            f'<metadata><time>{start.strftime("%Y-%m-%dT%H:%M:%SZ")}</time></metadata>'
            f'<trk><name>Morning Walk</name><type>walking</type><trkseg>{points}</trkseg></trk></gpx>')


def lift_tcx(start: datetime = LIFT) -> str:
    """Strava's TCX opens with ten spaces before the XML declaration."""
    stamp = lambda s: (start + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    points = "".join(f"<Trackpoint><Time>{stamp(s)}</Time><HeartRateBpm><Value>{hr}</Value></HeartRateBpm></Trackpoint>"
                     for s, hr in ((0, 100), (600, 120), (1200, 140), (2700, 110)))
    return ('          <?xml version="1.0" encoding="UTF-8"?>\n'
            '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">'
            f'<Activities><Activity Sport="Other"><Id>{stamp(0)}</Id><Lap StartTime="{stamp(0)}">'
            '<TotalTimeSeconds>2700</TotalTimeSeconds><DistanceMeters>0</DistanceMeters><Calories>310</Calories>'
            '<MaximumHeartRateBpm><Value>140</Value></MaximumHeartRateBpm>'
            f'<Track>{points}</Track></Lap><Creator><Name>Apple Watch Series 9</Name></Creator></Activity></Activities>'
            '</TrainingCenterDatabase>')


STRAVA_HEADER = ("Activity ID,Activity Date,Activity Name,Activity Type,Activity Description,Elapsed Time,Distance,Max Heart Rate,"
                 "Relative Effort,Commute,Activity Private Note,Activity Gear,Filename,Athlete Weight,Bike Weight,Elapsed Time,"
                 "Moving Time,Distance,Max Speed,Average Speed,Elevation Gain,Elevation Loss,Max Heart Rate,Average Heart Rate,Calories")


def strava_csv() -> str:
    rows_ = [
        f"11001,\"Mar 14, 2026, 3:00:00 PM\",Saturday ride,Ride,,3600,28.50,162,40,false,,Bike,activities/11001.fit.gz,,,3600.0,3480.0,28500.0,12,8,240,240,162,128,820",
        f"11002,\"Mar 15, 2026, 9:30:00 AM\",Morning Walk,Walk,,1800,0.81,101,3,false,,,activities/11002.gpx.gz,,,1800.0,1800.0,810.0,1,1,6,6,101,98,140",
        f"11003,\"Mar 16, 2026, 6:00:00 PM\",Gym,Weight Training,,2700,0.00,140,30,false,,,activities/11003.tcx.gz,,,2700.0,2700.0,0.0,0,0,0,0,140,118,310",
        f"11004,\"Mar 17, 2026, 12:00:00 PM\",Yoga class,Yoga,,3600,0.00,,,false,,,,,,3600.0,3600.0,0.0,0,0,0,0,,,180",
    ]
    return STRAVA_HEADER + "\n" + "\n".join(rows_) + "\n"


def strava_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("activities.csv", strava_csv())
        z.writestr("profile.csv", "Athlete ID,Email Address\n1,someone@example.com\n")
        z.writestr("activities/11001.fit.gz", gzip.compress(wahoo_ride()))
        z.writestr("activities/11002.gpx.gz", gzip.compress(walk_gpx().encode()))
        z.writestr("activities/11003.tcx.gz", gzip.compress(lift_tcx().encode()))
        z.writestr("media/photo.jpg", b"\xff\xd8\xff")
    return path


def workouts(result) -> dict[datetime, dict]:
    return {r["start"]: r for r in rows(result, "interval", type="workout")}


@pytest.fixture
def strava(tmp_path):
    return import_activity_files(strava_zip(tmp_path / "export_1234.zip"), tz="America/New_York")


def test_every_shape_is_valid(strava):
    for shape, table in strava.tables.items():
        schema.validate(shape, table)


def test_a_strava_export_brings_every_activity_once(strava):
    w = workouts(strava)
    assert set(w) == {RIDE, WALK, LIFT, HAND}
    assert {r["source"] for r in w.values()} == {"activity_files"}
    assert strava.stats["strava_listed"] == 4 and strava.stats["strava_without_file"] == 1


def test_a_fit_ride_keeps_its_session_figures(strava):
    ride = workouts(strava)[RIDE]
    assert ride["end"] == RIDE + timedelta(hours=1) and ride["value"] == 3480.0
    assert ride["device"] == "Wahoo ELEMNT BOLT"
    # No local time in a Wahoo file: the member's zone gives it, Eastern Daylight Time by mid-March.
    assert ride["tz_offset_min"] == -240
    assert json.loads(ride["attrs"]) == {"sport": "cycling", "sub_sport": "generic", "distance_m": 28500.0, "kcal": 820.0,
                                         "hr_avg": 128.0, "hr_max": 162.0, "ascent_m": 240.0}


def test_heart_rate_comes_from_every_format(strava):
    hr = rows(strava, "sample", type="hr")
    by_device = {}
    for r in hr:
        by_device.setdefault(r["device"], []).append(r["value"])
    assert by_device == {"Wahoo ELEMNT BOLT": [110, 118, 126, 131], None: [95, 96, 97, 98, 99, 100, 101],
                         "Apple Watch Series 9": [100, 120, 140, 110]}


def test_gpx_takes_its_length_from_the_track_and_energy_from_stravas_list(strava):
    walk = json.loads(workouts(strava)[WALK]["attrs"])
    assert walk["sport"] == "walking"
    assert 600 < walk["distance_m"] < 700
    assert walk["kcal"] == 140 and walk["hr_max"] == 101 and walk["hr_avg"] == 98.0
    assert workouts(strava)[WALK]["end"] == WALK + timedelta(minutes=30)


def test_tcx_reads_strava_whitespace_and_its_list_names_the_sport(strava):
    lift = workouts(strava)[LIFT]
    attrs = json.loads(lift["attrs"])
    assert attrs["sport"] == "generic" and attrs["kcal"] == 310 and attrs["hr_max"] == 140
    assert lift["value"] == 2700 and lift["device"] == "Apple Watch Series 9"


def test_an_activity_entered_by_hand_comes_from_the_list(strava):
    yoga = workouts(strava)[HAND]
    assert yoga["value"] == 3600 and yoga["device"] is None and yoga["tz_offset_min"] == -240
    assert json.loads(yoga["attrs"]) == {"sport": "yoga", "kcal": 180.0}


def test_gps_stays_out(strava):
    assert not rows(strava, "interval", type="route")
    assert strava.stats["gps_points_skipped"] == 7
    assert any("GPS" in w for w in strava.warnings)


def test_a_garmin_watch_file_joins_garmins_stream_with_its_own_time_zone(tmp_path):
    path = tmp_path / "run.fit"
    path.write_bytes(running_fit())
    result = import_activity_files(path, tz="Europe/Paris")
    [run] = rows(result, "interval", type="workout")
    assert run["source"] == "garmin.activity_files" and run["device"] == "Garmin fr945"
    assert run["tz_offset_min"] == -300
    assert {r["source"] for r in rows(result, "sample", type="hr")} == {"garmin.activity_files"}


def test_a_fit_and_a_gpx_of_one_ride_make_one_workout(tmp_path):
    path = tmp_path / "goldencheetah.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("2026_03_14_15_00_00.gpx", walk_gpx(RIDE + timedelta(seconds=20)))
        z.writestr("2026_03_14_15_00_00.fit", wahoo_ride())
    result = import_activity_files(path)
    [ride] = rows(result, "interval", type="workout")
    assert ride["device"] == "Wahoo ELEMNT BOLT"
    assert result.stats["duplicates"] == 1 and len(rows(result, "sample", type="hr")) == 4


def _commit(store: Store, result) -> None:
    store.commit("me", {s: t for s, t in result.tables.items() if t.num_rows}, "import", at=datetime.now(UTC))


def _count(store: Store, shape: str, kind: str) -> int:
    table: pa.Table = store.read(store.head("me"), shape)
    return sum(1 for t in table["type"].to_pylist() if t == kind)


def test_importing_again_or_an_overlapping_export_adds_nothing(tmp_path):
    store = Store(tmp_path / "store")
    first = import_activity_files(strava_zip(tmp_path / "a.zip"), tz="America/New_York")
    _commit(store, first)
    before = (_count(store, "interval", "workout"), _count(store, "sample", "hr"))
    single = tmp_path / "11001.fit.gz"
    single.write_bytes(gzip.compress(wahoo_ride()))
    for again in (first, import_activity_files(strava_zip(tmp_path / "b.zip"), tz="Asia/Tokyo"), import_activity_files(single)):
        _commit(store, again)
    assert (_count(store, "interval", "workout"), _count(store, "sample", "hr")) == before == (4, 15)


def test_a_damaged_file_says_so_in_plain_words(tmp_path):
    path = tmp_path / "ride.fit"
    path.write_bytes(wahoo_ride()[:40])
    with pytest.raises(ValueError, match="couldn’t be read"):
        import_activity_files(path)
    gz = tmp_path / "ride.fit.gz"
    gz.write_bytes(b"\x1f\x8b not really gzip")
    with pytest.raises(ValueError) as raised:
        import_activity_files(gz)
    assert str(raised.value) == UNREADABLE


def test_one_damaged_file_in_a_zip_is_skipped_with_a_warning(tmp_path):
    path = tmp_path / "rides.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("good.fit", wahoo_ride())
        z.writestr("bad.tcx", "<TrainingCenterDatabase><Activities>")
    result = import_activity_files(path)
    assert len(rows(result, "interval", type="workout")) == 1
    assert result.warnings[0] == "skipped 1 file that couldn’t be read"


def test_a_course_is_not_an_activity(tmp_path):
    path = tmp_path / "course.fit"
    path.write_bytes(wahoo_ride(file_type=6))
    with pytest.raises(ValueError, match="no recorded activity"):
        import_activity_files(path)


def test_a_planned_route_has_no_times(tmp_path):
    path = tmp_path / "route.gpx"
    path.write_text('<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg>'
                    '<trkpt lat="1" lon="2"/><trkpt lat="1.1" lon="2"/></trkseg></trk></gpx>')
    with pytest.raises(ValueError, match="planned route"):
        import_activity_files(path)


def test_the_command_line_reads_the_members_zone(tmp_path):
    assert IMPORTERS["activity_files"] is import_activity_files
    out = tmp_path / "out"
    assert main([str(strava_zip(tmp_path / "s.zip")), "--source", "activity_files", "--out", str(out), "--tz", "America/New_York"]) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["source"] == "activity_files" and summary["rows"]["interval"] == 4
    assert summary["date_range"] == {"start": "2026-03-14", "end": "2026-03-17"}


def test_a_file_already_in_an_export_makes_no_new_version(tmp_path):
    store = Store(tmp_path / "store")
    _commit(store, import_activity_files(strava_zip(tmp_path / "a.zip"), tz="America/New_York"))
    head = store.head("me")
    single = tmp_path / "Saturday_ride.fit"
    single.write_bytes(wahoo_ride())
    tables = {s: t for s, t in import_activity_files(single, tz="America/New_York").tables.items() if t.num_rows}
    assert store.commit("me", tables, "again", at=datetime.now(UTC), allow_empty=False) == head
