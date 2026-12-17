"""Send glucose readings to your own Nightscout as entries.

    from bodydata.to import nightscout
    nightscout.send(record, "https://my-cgm.example.com", api_secret="...")   # {"sent": 4032, "skipped": 0}

Nightscout 15.0.9 (https://github.com/nightscout/cgm-remote-monitor, lib/server/swagger.yaml and
lib/api/entries/index.js) takes `POST /api/v1/entries` with a JSON array of Entry objects, at most 10,000 a request,
and the SHA-1 hex digest of API_SECRET in the `api-secret` header. A glucose reading is an `sgv` entry: `sgv` in mg/dL,
`date` in epoch milliseconds and `dateString` in ISO 8601, from whose offset Nightscout keeps `utcOffset`.

The address and secret are used for this call only and never stored. Readings take one source a day by the site's
source order (see bodydata.to.prophet.frame for `source` and `order`) and one reading an instant. A reading whose
`date` Nightscout already holds is skipped, so sending the same record twice adds nothing.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta, timezone
from typing import Any

import pandas as pd

from .. import __version__, _private
from ._sources import SourceOrder, glucose

__all__ = ["entries", "send", "NightscoutError", "MAX_BATCH"]

MAX_BATCH = 10_000


class NightscoutError(OSError):
    """Nightscout refused the request or could not be reached."""


def entries(record, *, source: str | None = None, order: SourceOrder | None = None) -> list[dict[str, Any]]:
    """The record's glucose readings as Nightscout `sgv` entries, in time order."""
    g = glucose(record, source, order)
    ms = (g["t"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)
    out = []
    for t, offset, value, date, src in zip(g["t"], g["tz_offset_min"], g["value"], ms, g["source"]):
        local = t.to_pydatetime().astimezone(timezone(timedelta(minutes=int(offset))))
        out.append({"type": "sgv", "sgv": int(round(value)), "date": int(date),
                    "dateString": local.isoformat(timespec="milliseconds"), "device": f"selftrials/{src}"})
    return out


def send(record, url: str, api_secret: str, *, source: str | None = None, order: SourceOrder | None = None,
         batch: int = 1000, timeout: float = 30) -> dict[str, int]:
    """Upload the record's glucose readings to the Nightscout at `url`, `batch` entries a request; returns how many
    were sent and how many Nightscout already held."""
    if not 1 <= batch <= MAX_BATCH:
        raise ValueError(f"batch must be between 1 and {MAX_BATCH}, Nightscout's limit per request.")
    base = _base(url)
    secret = hashlib.sha1(api_secret.encode()).hexdigest()
    readings = entries(record, source=source, order=order)
    sent = skipped = 0
    for i in range(0, len(readings), batch):
        chunk = readings[i:i + batch]
        held = _held(base, secret, chunk[0]["date"], chunk[-1]["date"], timeout)
        new = [e for e in chunk if e["date"] not in held]
        skipped += len(chunk) - len(new)
        if new:
            _call("POST", f"{base}/api/v1/entries", secret, timeout, new)
            sent += len(new)
    return {"sent": sent, "skipped": skipped}


def _base(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{url!r} is not a Nightscout address; give one such as https://my-cgm.example.com")
    if parts.scheme == "http" and not _private(parts.hostname):
        raise ValueError(f"Refusing to send the API secret over plain http to {parts.hostname}; use its https address.")
    return url.strip().rstrip("/")


def _held(base: str, secret: str, first: int, last: int, timeout: float) -> set[int]:
    query = urllib.parse.urlencode({"find[date][$gte]": first, "find[date][$lte]": last, "count": MAX_BATCH})
    found = _call("GET", f"{base}/api/v1/entries/sgv.json?{query}", secret, timeout)
    return {int(e["date"]) for e in found if isinstance(e, dict) and e.get("date") is not None}


def _call(method: str, url: str, secret: str, timeout: float, body: Any = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", "Content-Type": "application/json", "User-Agent": f"selftrials-python/{__version__}"})
    request.add_unredirected_header("api-secret", secret)
    where = url.split("?", 1)[0]
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise NightscoutError(f"Nightscout at {where} did not accept the API secret.") from None
        detail = e.read()[:300].decode(errors="replace")
        raise NightscoutError(f"Nightscout at {where} answered HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise NightscoutError(f"Could not reach Nightscout at {where}: {e.reason}") from None
    return json.loads(text) if text.strip() else None
