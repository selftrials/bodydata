"""The live-sync steps the web worker shells out to: `normalize` stages one fetched payload (JSON on stdin) as a
batch; `commit` folds every finished batch for a repo into that day's sync version ("Nov 12 sync: +1 night")."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from selftrials_core import reproductive as repro
from selftrials_core import schema
from selftrials_core.store import Store, fold, record_lock

from . import fhir, fitness_logs, live, open_wearables, oura
from .common import ImportResult, ParquetSink

NORMALIZERS: dict[str, Callable[[dict[str, list[dict]], bool], ImportResult]] = {
    "oura": oura.normalize_api,
    "open_wearables": open_wearables.normalize,
    "fhir": fhir.normalize,
    **live.NORMALIZERS,
    **fitness_logs.NORMALIZERS,
}


def _unwrap(docs: dict) -> dict[str, list[dict]]:
    return {k: (v.get("data", []) if isinstance(v, dict) else v) for k, v in docs.items()}


def normalize(provider: str, docs: dict, reproductive: bool = False) -> ImportResult:
    return NORMALIZERS[provider](_unwrap(docs), reproductive)


def stage(result: ImportResult, staging: Path, batch: str) -> dict:
    """Write a batch's four shapes, then summary.json last: a batch without one is still being written."""
    out = Path(staging) / batch
    sink = ParquetSink(out)
    for shape, table in result.tables.items():
        if table.num_rows:
            sink.write(shape, table)
    sink.close()
    summary = result.summary()
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False) + "\n")
    return summary


def _n(n: int, one: str, many: str | None = None) -> str:
    return f"+{n:,} {one if n == 1 else many or one + 's'}"


def describe(added: dict[str, int]) -> str:
    gained = {k: v for k, v in added.items() if v > 0}
    parts = []
    if nights := gained.get("sleep.duration") or gained.get("sleep.session"):
        parts.append(_n(nights, "night"))
    if n := gained.get("workout"):
        parts.append(_n(n, "workout"))
    # Only a DEXA scan measures bone density, and each scan also weighs the person.
    scans = gained.get("bone_density", 0)
    if scans:
        parts.append(_n(scans, "body scan"))
    if (n := gained.get("weight", 0) - scans) > 0:
        parts.append(_n(n, "weigh-in"))
    if n := gained.get("bp.systolic"):
        parts.append(_n(n, "blood pressure reading"))
    if n := gained.get("glucose"):
        parts.append(_n(n, "glucose reading"))
    if n := sum(v for k, v in gained.items() if k.startswith("#")):
        parts.append(_n(n, "tag"))
    types = schema.registry().types
    daily = [v for k, v in gained.items() if k in types and types[k].shape == "daily"]
    if not parts and daily:
        parts.append(_n(max(daily), "day of activity", "days of activity"))
    return ", ".join(parts) or "revised values"


def summarize(by_source: dict[str, dict[str, int]]) -> str:
    """One source reads "+1 night"; several are named, since two devices' nights are the same nights."""
    gained = {src: d for src, d in sorted(by_source.items()) if any(v > 0 for v in d.values())}
    if len(gained) <= 1:
        return describe(next(iter(gained.values()), {}))
    return " · ".join(f"{schema.source_name(src)} {describe(d)}" for src, d in gained.items())


def _without_category(shape: str, t: pa.Table) -> pa.Table:
    """A staged table without reproductive and sexual health rows, for a member who turned that off after it was staged."""
    if shape == "annotation":
        keep = [not repro.is_text(v or "") for v in t["tag"].to_pylist()]
    else:
        keep = [not repro.is_type(v or "") for v in t["type"].to_pylist()]
    return t.filter(pa.array(keep, type=pa.bool_()))


def commit_staged(
    store: Store, repo: str, staging: Path, *, day: date, at: datetime, amend_head: str | None = None, reproductive: bool = False,
) -> dict:
    """Fold finished batches oldest first into one version; amend `amend_head` if it is still the repo's head. Without
    `reproductive`, the category is dropped here too: a batch staged while it was on may be folded after it went off."""
    staging = Path(staging)
    batches = sorted(p for p in staging.iterdir() if (p / "summary.json").exists()) if staging.exists() else []
    out: dict = {"commit": None, "batches": len(batches)}
    if not batches:
        return out
    tables = {}
    for shape in schema.SHAPES:
        parts = [pq.read_table(b / f"{shape}.parquet") for b in batches if (b / f"{shape}.parquet").exists()]
        parts = [t if reproductive else _without_category(shape, t) for t in parts]
        parts = [t for t in parts if t.num_rows]
        if parts:
            tables[shape] = fold(shape, parts)
    spans = [s["date_range"] for b in batches if (s := json.loads((b / "summary.json").read_text()))["date_range"]]
    head = store.head(repo)
    amend = bool(amend_head) and head == amend_head
    label = f"{day:%b} {day.day} sync"
    commit = store.commit(
        repo, tables, lambda _, by_source: f"{label}: {summarize(by_source)}", at=at, amend=amend, allow_empty=amend,
    ) if tables else None
    for b in batches:
        shutil.rmtree(b)
    if commit is None or commit == head and not amend:
        return out
    m = store.manifest(commit)
    keys = [k.split("/") for k in m["counts"]]
    return {
        **out,
        "commit": commit,
        "parent": m["parent"],
        "amended": amend,
        "replaces": head if amend else None,
        "message": m["message"],
        "created_at": m["created_at"],
        "added": m["added"],
        "types": sorted({t for per in m["counts"].values() for t in per if not t.startswith("#")}),
        "sources": sorted({src for src, _, _ in keys}),
        "span": {"start": min(s["start"] for s in spans), "end": max(s["end"] for s in spans)} if spans else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m selftrials_ingest.sync")
    sub = parser.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("normalize", help="provider JSON on stdin -> <staging>/<batch>/")
    n.add_argument("--provider", required=True, choices=sorted(NORMALIZERS))
    n.add_argument("--staging", required=True, type=Path)
    n.add_argument("--batch", required=True)
    n.add_argument("--reproductive", choices=["skip", "collect"], default="skip",
                   help="collect reproductive and sexual health data only when the member has turned it on")
    c = sub.add_parser("commit", help="fold staged batches into the day's sync version")
    c.add_argument("--store", required=True, type=Path)
    c.add_argument("--repo", required=True)
    c.add_argument("--staging", required=True, type=Path)
    c.add_argument("--day", required=True, type=date.fromisoformat, help="the person's local date of the sync")
    c.add_argument("--at", required=True, type=datetime.fromisoformat)
    c.add_argument("--amend-head", help="the day's earlier sync version, amended if it is still the head")
    c.add_argument("--reproductive", choices=["skip", "collect"], default="skip",
                   help="keep reproductive and sexual health rows only while the member still has that turned on")
    f = sub.add_parser("forget", help="remove one vendor's streams from every version of a repo (Store.forget_source)")
    f.add_argument("--store", required=True, type=Path)
    f.add_argument("--repo", required=True)
    f.add_argument("--vendor", required=True)
    f.add_argument("--at", required=True, type=datetime.fromisoformat)
    f.add_argument("--before", type=datetime.fromisoformat, help="only versions made before then, as a replay after a restore")
    v = sub.add_parser("verify", help="whether versions still hold what they say (Store.verify), one JSON line each")
    v.add_argument("--store", required=True, type=Path)
    v.add_argument("commits", nargs="+")
    args = parser.parse_args(argv)
    if args.cmd == "verify":
        for commit_id in args.commits:
            print(json.dumps(Store(args.store).verify(commit_id)))
        return 0
    if args.cmd == "normalize":
        docs = json.load(sys.stdin)
        result = stage(normalize(args.provider, docs, args.reproductive == "collect"), args.staging, args.batch)
    elif args.cmd == "forget":
        result = Store(args.store).forget_source(args.repo, args.vendor, args.at, before=args.before)
    else:
        store = Store(args.store)
        with record_lock(store.root, args.repo):
            result = commit_staged(
                store, args.repo, args.staging, day=args.day, at=args.at, amend_head=args.amend_head,
                reproductive=args.reproductive == "collect",
            )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
