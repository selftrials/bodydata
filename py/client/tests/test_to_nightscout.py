"""bodydata.to.nightscout against a local stand-in for Nightscout 15's entries API, which checks every entry's shape."""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import bodydata
from bodydata.to import nightscout
from bodydata.to.nightscout import NightscoutError

SECRET = "s" * 16


class FakeNightscout(ThreadingHTTPServer):
    """GET /api/v1/entries/sgv.json with find[date] bounds and POST /api/v1/entries, both behind the hashed secret;
    stores entries as Nightscout does, one per instant and type."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.stored: dict[tuple[int, str], dict] = {}
        self.posts: list[int] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    server: FakeNightscout

    def log_message(self, *args) -> None:
        pass

    def _reply(self, code: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self) -> bool:
        if (self.headers.get("api-secret") or "").lower() == hashlib.sha1(SECRET.encode()).hexdigest():
            return True
        self._reply(401, {"status": 401, "message": "Unauthorized"})
        return False

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/api/v1/entries/sgv.json":
            return self._reply(404, {})
        if not self._authorised():
            return
        q = dict(urllib.parse.parse_qsl(url.query))
        lo, hi, count = int(q["find[date][$gte]"]), int(q["find[date][$lte]"]), int(q.get("count", 10))
        found = sorted((e for e in self.server.stored.values() if e["type"] == "sgv" and lo <= e["date"] <= hi),
                       key=lambda e: -e["date"])
        self._reply(200, found[:count])

    def do_POST(self) -> None:
        if self.path != "/api/v1/entries":
            return self._reply(404, {})
        if not self._authorised():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        problems = [] if isinstance(body, list) and 0 < len(body) <= 10_000 else ["body must be 1 to 10,000 entries"]
        for e in body if not problems else []:
            if set(e) != {"type", "sgv", "date", "dateString", "device"} or e["type"] != "sgv":
                problems.append(f"bad keys or type: {e}")
            elif not (isinstance(e["sgv"], int) and 20 <= e["sgv"] <= 600 and isinstance(e["date"], int)):
                problems.append(f"sgv and date must be integers: {e}")
            elif int(datetime.fromisoformat(e["dateString"]).timestamp() * 1000) != e["date"]:
                problems.append(f"dateString and date disagree: {e}")
        if problems:
            return self._reply(400, {"status": 400, "message": problems[:3]})
        self.server.posts.append(len(body))
        for e in body:
            self.server.stored[(e["date"], e["type"])] = e
        self._reply(200, body)


@pytest.fixture
def server():
    fake = FakeNightscout()
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    yield fake
    fake.shutdown()
    fake.server_close()


def test_send_uploads_every_reading_in_batches(record_zip: Path, server: FakeNightscout):
    record = bodydata.open(record_zip)
    raw = record.samples("glucose")
    assert nightscout.send(record, server.url + "/", SECRET, batch=500) == {"sent": len(raw), "skipped": 0}
    assert server.posts == [500] * (len(raw) // 500) + [len(raw) % 500]
    first = server.stored[min(server.stored)]
    assert first == {"type": "sgv", "sgv": int(raw["value"].iloc[0]), "date": int(raw["t"].iloc[0].timestamp() * 1000),
                     "dateString": "2026-10-14T00:00:00.000-05:00", "device": "selftrials/dexcom"}


def test_a_second_send_adds_nothing(record_zip: Path, server: FakeNightscout):
    record = bodydata.open(record_zip)
    nightscout.send(record, server.url, SECRET)
    posts = len(server.posts)
    assert nightscout.send(record, server.url, SECRET) == {"sent": 0, "skipped": len(server.stored)}
    assert len(server.posts) == posts


def test_readings_nightscout_holds_are_skipped(record_zip: Path, server: FakeNightscout):
    record = bodydata.open(record_zip)
    held = nightscout.entries(record)[100:110]
    server.stored.update({(e["date"], "sgv"): e | {"device": "xDrip"} for e in held})
    result = nightscout.send(record, server.url, SECRET)
    assert result["skipped"] == 10 and result["sent"] == len(server.stored) - 10
    assert server.stored[(held[0]["date"], "sgv")]["device"] == "xDrip"


def test_a_wrong_secret_is_refused(record_zip: Path, server: FakeNightscout):
    with pytest.raises(NightscoutError, match="did not accept the API secret"):
        nightscout.send(bodydata.open(record_zip), server.url, "wrong")
    assert not server.stored


def test_the_secret_never_goes_over_public_plain_http(record_zip: Path):
    with pytest.raises(ValueError, match="plain http"):
        nightscout.send(bodydata.open(record_zip), "http://cgm.example.com", SECRET)
    with pytest.raises(ValueError, match="between 1 and 10000"):
        nightscout.send(bodydata.open(record_zip), "https://cgm.example.com", SECRET, batch=20_000)
