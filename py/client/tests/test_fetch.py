"""Fetching a record by handle or URL, against a local stand-in for the site's download endpoint."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import bodydata
from bodydata import DownloadError

TOKEN = "st_test"


class FakeSite:
    """Serves /maya/data/record.zip to the right Bearer token, /moved/data/record.zip as a redirect to `elsewhere`."""

    def __init__(self, body: bytes):
        self.body, self.seen, self.elsewhere = body, [], ""
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/moved/data/record.zip":
                    self.send_response(302)
                    self.send_header("Location", site.elsewhere)
                    self.end_headers()
                    return
                if self.path == "/plain/data/record.zip":
                    return self._send(200, b"not a zip")
                if self.path == "/busy/data/record.zip":
                    return self._send(429, b"slow down")
                if self.path != "/maya/data/record.zip":
                    return self._send(404, b"not found")
                auth = self.headers.get("Authorization")
                if auth is None:
                    return self._send(401, b"token required")
                if auth != f"Bearer {TOKEN}":
                    return self._send(403 if auth == "Bearer scoped" else 401, b"no")
                self._send(200, site.body)

            def _send(self, code: int, body: bytes):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site(record_zip: Path) -> Iterator[FakeSite]:
    s = FakeSite(record_zip.read_bytes())
    yield s
    s.server.shutdown()


def test_handle_with_token(site: FakeSite):
    record = bodydata.open("@maya", token=TOKEN, base_url=site.url + "/")
    assert record.origin == f"{site.url}/maya/data/record.zip"
    assert len(record.samples("glucose")) > 100
    assert site.seen == [("/maya/data/record.zip", f"Bearer {TOKEN}")]


def test_full_url_and_environment(site: FakeSite, monkeypatch):
    assert bodydata.open(f"{site.url}/maya/data/record.zip", token=TOKEN).manifest["handle"] == "maya"
    monkeypatch.setenv("SELFTRIALS_URL", site.url)
    monkeypatch.setenv("SELFTRIALS_TOKEN", TOKEN)
    assert len(bodydata.open("maya").daily()) > 0


@pytest.mark.parametrize(("handle", "token", "says"), [
    ("maya", None, "wants a token"),
    ("maya", "wrong", "did not accept the token"),
    ("maya", "scoped", "needs the download scope"),
    ("nobody", TOKEN, "No record at"),
    ("plain", TOKEN, "did not return a record zip"),
    ("busy", TOKEN, "only a few downloads an hour"),
])
def test_refusals_say_why(site: FakeSite, monkeypatch, handle: str, token: str | None, says: str):
    monkeypatch.delenv("SELFTRIALS_TOKEN", raising=False)
    with pytest.raises(DownloadError, match=says):
        bodydata.open(handle, token=token, base_url=site.url)


def test_redirect_drops_the_token(site: FakeSite, record_zip: Path):
    storage = FakeSite(record_zip.read_bytes())
    try:
        site.elsewhere = f"{storage.url}/maya/data/record.zip"
        with pytest.raises(DownloadError, match="redirected to .* answered HTTP 401; the token is never sent"):
            bodydata.open("moved", token=TOKEN, base_url=site.url)
        assert storage.seen == [("/maya/data/record.zip", None)]
    finally:
        storage.server.shutdown()


def test_no_token_over_plain_http():
    with pytest.raises(DownloadError, match="plain http"):
        bodydata.open("maya", token=TOKEN, base_url="http://example.com")
    with pytest.raises(DownloadError, match="plain http"):
        bodydata.open("maya", token=TOKEN, base_url="http://8.8.8.8")
    for host in ("localhost", "127.0.0.1", "::1", "192.168.1.20", "100.64.0.1"):
        assert bodydata._private(host), host


def test_unreachable_site():
    with pytest.raises(DownloadError, match="Could not reach"):
        bodydata.open("maya", token=TOKEN, base_url="http://127.0.0.1:9")
