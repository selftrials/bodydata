"""`supplies` in schema/types.yaml says which types each source's live connection and export file write. Every importer is
run over its fixtures here, so the table can neither miss a type an importer writes nor name one none of them does."""

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from conftest import FIXTURES
from selftrials_core import schema
from selftrials_ingest import activity_files, apple, garmin, oura, sync, whoop
from selftrials_ingest.known_files import KNOWN
from test_activity_files import strava_zip
from test_known_files import KNOWN_DIR, _macrofactor
from test_fhir import every_resource, every_type
from test_labreport import every_marker
from test_mirobody import every_type as every_mirobody_type
from test_reproductive import APPLE as APPLE_CYCLE

LIVE = FIXTURES / "live"
OURA_TS = Path(__file__).resolve().parents[3] / "web" / "lib" / "sync" / "providers" / "oura.ts"


def _oura_fetched() -> set[str]:
    """What the live Oura connector fetches, read from its own source: its COLLECTIONS and each other `docs.<name>`."""
    if not OURA_TS.exists():
        pytest.skip("the live Oura connector is selftrials' own site code, which the public engine doesn't hold")
    src = OURA_TS.read_text()
    listed = re.search(r"const COLLECTIONS = \[([^\]]*)\]", src)
    assert listed, f"no COLLECTIONS in {OURA_TS}"
    return set(re.findall(r'"(\w+)"', listed.group(1))) | set(re.findall(r"\bdocs\.(\w+)\s*=", src))


def _live(provider: str) -> dict:
    docs = json.loads((LIVE / f"{provider}.json").read_text())
    return {k: v["records"] for k, v in docs.items()} if provider == "whoop" else docs


def _oura_live() -> dict:
    docs = json.loads((FIXTURES / "oura" / "api_v2.json").read_text())
    fetched = _oura_fetched()
    return {k: v for k, v in docs.items() if k in fetched}


def _apple_cycle(tmp: Path):
    path = tmp / "export.xml"
    path.write_text(APPLE_CYCLE)
    return apple.import_apple(path, reproductive=True)


# Each source and route, and the runs that exercise it, with reproductive collection on so nothing is withheld.
RUNS: dict[tuple[str, str], list[Callable[[Path, Path], object]]] = {
    ("oura", "connect"): [lambda tmp, g: sync.normalize("oura", _oura_live(), reproductive=True)],
    ("oura", "file"): [
        lambda tmp, g: oura.import_oura(FIXTURES / "oura" / "App Data", reproductive=True),
        lambda tmp, g: oura.import_oura(FIXTURES / "oura" / "api_v2.json", reproductive=True),
    ],
    ("whoop", "connect"): [lambda tmp, g: sync.normalize("whoop", _live("whoop"), reproductive=True)],
    ("whoop", "file"): [lambda tmp, g: whoop.import_whoop(FIXTURES / "whoop", reproductive=True)],
    ("withings", "connect"): [lambda tmp, g: sync.normalize("withings", _live("withings"), reproductive=True)],
    ("strava", "connect"): [lambda tmp, g: sync.normalize("strava", _live("strava"), reproductive=True)],
    ("polar", "connect"): [lambda tmp, g: sync.normalize("polar", _live("polar"), reproductive=True)],
    ("garmin", "connect"): [lambda tmp, g: sync.normalize("garmin", _live("garmin"), reproductive=True)],
    ("bodyspec", "connect"): [lambda tmp, g: sync.normalize("bodyspec", _live("bodyspec"), reproductive=True)],
    ("nightscout", "connect"): [lambda tmp, g: sync.normalize("nightscout", _live("nightscout"), reproductive=True)],
    ("wger", "connect"): [lambda tmp, g: sync.normalize("wger", _live("wger"), reproductive=True)],
    ("sparkyfitness", "connect"): [lambda tmp, g: sync.normalize("sparkyfitness", _live("sparkyfitness"), reproductive=True)],
    ("garmin", "file"): [lambda tmp, g: garmin.import_garmin(g, reproductive=True)],
    ("apple", "file"): [lambda tmp, g: apple.import_apple(FIXTURES / "apple" / "export.xml", reproductive=True), lambda tmp, g: _apple_cycle(tmp)],
    **{(source, "file"): [lambda tmp, g, s=source, f=f: KNOWN[s](KNOWN_DIR / f, tz="UTC", reproductive=True) for f in files] for source, files in {
        "lingo": ["lingo-glucose-data-2026-NOV-02.csv"], "libre": ["libre-mgdl-us.csv"], "omron": ["omron-connect.csv"],
        "openscale": ["openscale-v2.csv", "openscale-v3.csv"], "cronometer": ["cronometer-dailysummary.csv", "cronometer-servings.csv"],
        "hevy": ["hevy-workouts.csv"], "peloton": ["peloton-workouts.csv"]}.items()},
    ("macrofactor", "file"): [lambda tmp, g: KNOWN["macrofactor"](_macrofactor(tmp), tz="UTC", reproductive=True)],
    ("labreport", "file"): [lambda tmp, g: every_marker(tmp)],
    ("fhir", "file"): [lambda tmp, g: every_type(tmp)],
    ("fhir", "connect"): [lambda tmp, g: sync.normalize("fhir", {"resources": every_resource()}, reproductive=True)],
    ("activity_files", "file"): [lambda tmp, g: activity_files.import_activity_files(strava_zip(tmp / "strava.zip"), reproductive=True)],
    ("mirobody", "file"): [lambda tmp, g: every_mirobody_type(tmp)],
}

# A declared type no fixture reaches, with the line that writes it. Empty: every declared type is exercised.
UNEXERCISED: dict[tuple[str, str, str], str] = {}


def _declared() -> dict[tuple[str, str], set[str]]:
    block = schema._raw().get("supplies") or {}
    return {(source, route): set(types) for source, routes in block.items() for route, types in routes.items()}


def _written(key: tuple[str, str], tmp: Path, garmin_export: Path) -> set[str]:
    return {t for run in RUNS[key] for t in run(tmp, garmin_export).stats["types"]}


def test_every_route_in_the_block_has_runs_here():
    assert set(_declared()) == set(RUNS)


def test_the_block_names_only_registry_types():
    types = schema.registry().types
    for (source, route), declared in _declared().items():
        assert declared <= set(types), (source, route, declared - set(types))
        assert not [t for t in declared if types[t].shape == "annotation" or t.startswith("rating.")], (source, route)


@pytest.mark.parametrize("key", sorted(RUNS), ids=lambda k: f"{k[0]}-{k[1]}")
def test_an_importer_writes_nothing_the_block_lacks(key, tmp_path, garmin_export):
    missing = _written(key, tmp_path, garmin_export) - _declared()[key]
    assert not missing, f"{key[0]} {key[1]} writes {sorted(missing)}; add them to supplies in schema/types.yaml"


@pytest.mark.parametrize("key", sorted(RUNS), ids=lambda k: f"{k[0]}-{k[1]}")
def test_the_block_names_nothing_no_importer_writes(key, tmp_path, garmin_export):
    unwritten = _declared()[key] - _written(key, tmp_path, garmin_export) - {t for (s, r, t) in UNEXERCISED if (s, r) == key}
    assert not unwritten, f"supplies says {key[0]} {key[1]} writes {sorted(unwritten)}, which no fixture shows"
