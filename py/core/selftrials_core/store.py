"""Content-addressed Parquet chunks; a commit maps partitions (`source/shape/YYYY-MM`) to chunk hashes,
so a month nobody touched keeps its hash and costs nothing to store again.

A version's id is the hash of its manifest until `forget_source` rewrites the manifest in place without one vendor's data,
marking it `redacted`; `verify` still checks every chunk against its digest and reports such a manifest as redacted."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from selftrials_core import schema

_TIME_COLUMN = {"sample": "t", "interval": "start", "daily": "date", "annotation": "date", "result": "date"}
_COUNT_COLUMN = {"sample": "type", "interval": "type", "daily": "type", "annotation": "tag", "result": "type"}
_KEY_COLUMNS = {
    "sample": ["t", "type", "source", "device"],
    "interval": ["start", "end", "type", "source", "device"],
    "daily": ["date", "type", "source"],
    "annotation": ["date", "t", "tag", "source"],
    "result": ["date", "t", "type", "source", "attrs"],
}


@contextmanager
def record_lock(root: Path, repo: str) -> Iterator[None]:
    """The one lock every writer of a record's versions holds: an import's commit, a sync's, and the reproductive scrub."""
    path = Path(root) / "refs" / f"{repo}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def store_lock(root: Path, *, alone: bool = False) -> Iterator[None]:
    """Shared by every commit from its first chunk to its ref; held alone by whatever removes chunks, which so never
    takes one a commit has written or reused and not yet named."""
    path = Path(root) / "store.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
        yield


def write_atomic(path: Path, data: bytes) -> None:
    """Writes beside the file under a name no other writer shares, then renames over it, so a reader never sees half
    a file and a write cut off leaves nothing under the real name."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _loose(shape: str) -> pa.Schema:
    return pa.schema([f.with_nullable(True) for f in schema.SHAPES[shape]])


def _canonical(shape: str, t: pa.Table) -> pa.Table:
    """Distinct rows in a total order, so equal data always serialises to equal bytes."""
    t = t.cast(_loose(shape))
    t = t.group_by(t.schema.names, use_threads=False).aggregate([]).select(t.schema.names)
    return t.sort_by([(name, "ascending") for name in t.schema.names])


def _keys(shape: str, t: pa.Table) -> pa.Array:
    parts = [pc.fill_null(pc.cast(t[c], pa.string()), "\u2205") for c in _KEY_COLUMNS[shape]]
    return pc.binary_join_element_wise(*parts, "\x1f")


def _upsert(shape: str, old: pa.Table, new: pa.Table) -> pa.Table:
    """Rows in `new` replace rows in `old` with the same key: vendors revise scores after the fact."""
    keep = pc.invert(pc.is_in(_keys(shape, old), value_set=_keys(shape, new)))
    return pa.concat_tables([old.filter(keep), new])


def fold(shape: str, tables: list[pa.Table]) -> pa.Table:
    """Merge batches oldest first; a later row replaces an earlier one with the same key."""
    out = tables[0].cast(_loose(shape))
    for t in tables[1:]:
        out = _upsert(shape, out, t.cast(_loose(shape)))
    return out


def _months(shape: str, t: pa.Table) -> pa.Array:
    col = t[_TIME_COLUMN[shape]]
    return pc.strftime(col, format="%Y-%m")


def _counts(shape: str, t: pa.Table) -> dict[str, int]:
    prefix = "#" if shape == "annotation" else ""
    return {prefix + k: v for k, v in Counter(t[_COUNT_COLUMN[shape]].to_pylist()).items()}


class Store:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _chunk_path(self, digest: str) -> Path:
        return self.root / "chunks" / digest[:2] / f"{digest}.parquet"

    def put_chunk(self, t: pa.Table) -> str:
        buf = io.BytesIO()
        pq.write_table(t, buf, compression="zstd")
        data = buf.getvalue()
        digest = hashlib.sha256(data).hexdigest()[:32]
        path = self._chunk_path(digest)
        # A chunk torn by a build that wrote in place has the right name but not every byte: it is written again.
        if not path.exists() or path.stat().st_size != len(data):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, data)
        return digest

    def head(self, repo: str) -> str | None:
        ref = self.root / "refs" / repo
        return ref.read_text().strip() if ref.exists() else None

    def manifest(self, commit_id: str) -> dict:
        return json.loads((self.root / "commits" / f"{commit_id}.json").read_text())

    def commit(
        self, repo: str, tables: dict[str, pa.Table], message: str | Callable[[dict[str, int], dict[str, dict[str, int]]], str], *,
        at: datetime, allow_empty: bool = True, amend: bool = False, replace: bool = False,
    ) -> str | None:
        """Append `tables` (shape -> table) to the repo's head; returns the new commit id. With `allow_empty=False`, data
        the head already holds returns the head. `amend` folds them into the head instead (same parent), so a day of
        syncs reads as one version; the old manifest stays on disk."""
        with store_lock(self.root):
            return self._commit(repo, tables, message, at=at, allow_empty=allow_empty, amend=amend, replace=replace)

    def _commit(self, repo, tables, message, *, at, allow_empty, amend, replace):
        head = self.head(repo)
        parent = self.manifest(head)["parent"] if amend and head else head
        # `replace`: the version holds `tables` alone, still parented on the head, as a study's file read again must.
        kept = self.manifest(head) if head and not replace else {"chunks": {}, "counts": {}}
        chunks = dict(kept["chunks"])
        counts = dict(kept["counts"])
        for shape, t in tables.items():
            schema.validate(shape, t)
            for src in pc.unique(t["source"]).to_pylist():
                part_rows = t.filter(pc.equal(t["source"], src))
                months = _months(shape, part_rows)
                for month in sorted(pc.unique(months).to_pylist()):
                    key = f"{src}/{shape}/{month}"
                    new = part_rows.filter(pc.equal(months, month)).cast(_loose(shape))
                    if key in chunks:
                        new = _upsert(shape, pq.read_table(self._chunk_path(chunks[key])), new)
                    merged = _canonical(shape, new)
                    chunks[key] = self.put_chunk(merged)
                    counts[key] = _counts(shape, merged)
        if not allow_empty and chunks == (self.manifest(head)["chunks"] if head else {}):
            return head
        body = {
            "repo": repo,
            "parent": parent,
            "created_at": at.isoformat(),
            "chunks": dict(sorted(chunks.items())),
            "counts": dict(sorted(counts.items())),
        }
        body["added"] = self._delta(self.manifest(parent)["counts"] if parent else {}, body["counts"])
        if callable(message):
            before = self.manifest(parent)["counts"] if parent else {}
            sources = sorted({k.split("/")[0] for k in body["counts"]})
            by_source = {
                src: self._delta({k: v for k, v in before.items() if k.startswith(f"{src}/")},
                                 {k: v for k, v in body["counts"].items() if k.startswith(f"{src}/")})
                for src in sources
            }
            message = message(body["added"], {k: v for k, v in by_source.items() if v})
        body["message"] = message
        encoded = json.dumps(body, sort_keys=True).encode()
        commit_id = hashlib.sha256(encoded).hexdigest()[:40]
        (self.root / "commits").mkdir(parents=True, exist_ok=True)
        write_atomic(self.root / "commits" / f"{commit_id}.json", encoded)
        ref = self.root / "refs" / repo
        ref.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(ref, commit_id.encode())
        return commit_id

    @staticmethod
    def _delta(before: dict[str, dict[str, int]], after: dict[str, dict[str, int]]) -> dict[str, int]:
        totals: Counter[str] = Counter()
        for key, per_type in after.items():
            old = before.get(key, {})
            for type_, n in per_type.items():
                totals[type_] += n - old.get(type_, 0)
        return {k: v for k, v in sorted(totals.items()) if v}

    def diff(self, a: str | None, b: str) -> dict[str, int]:
        return self._delta(self.manifest(a)["counts"] if a else {}, self.manifest(b)["counts"])

    def chunk_paths(self, commit_id: str, shape: str, sources: list[str] | None = None) -> list[Path]:
        out = []
        for key, digest in self.manifest(commit_id)["chunks"].items():
            src, shp, _ = key.split("/")
            if shp == shape and (sources is None or src in sources):
                out.append(self._chunk_path(digest))
        return out

    def read(self, commit_id: str, shape: str, sources: list[str] | None = None) -> pa.Table:
        paths = self.chunk_paths(commit_id, shape, sources)
        if not paths:
            return schema.empty(shape)
        return pa.concat_tables([pq.read_table(p) for p in paths])

    def forget_source(self, repo: str, vendor: str, at: datetime, before: datetime | None = None) -> dict:
        """Removes every stream named `vendor` or `vendor.*` from a repo, under its lock: a new head without them, each earlier
        manifest rewritten in place under its id and marked `redacted`, and chunks no manifest names any more deleted with their
        cached copies. `before` keeps it to versions made before then, as a replay after a restore needs; idempotent."""
        vendor = vendor.strip().lower()
        with record_lock(self.root, repo):
            journal = self.root / "refs" / f"{repo}.forget-{vendor}.json"
            # A run cut short left its plan: finish exactly that one first, then this call's own, whatever each was asked.
            done = json.loads(journal.read_text()) if journal.exists() else None
            removed = self._finish(repo, vendor, done, journal) if done else 0
            manifests = self._manifests()
            mine = {i: m for i, m in manifests.items() if m.get("repo") == repo and (before is None or _created(m) < before)}
            stale = {i for i, m in mine.items() if _names(m, vendor)}
            if stale:
                head = self.head(repo)
                body = None
                if head in stale:
                    body = {"repo": repo, "parent": head, "created_at": at.isoformat(), "chunks": _keep(mine[head].get("chunks", {}), vendor),
                            "counts": _keep(mine[head].get("counts", {}), vendor), "added": {}, "removed": vendor,
                            "message": f"Removed {schema.source_name(vendor)} data", "redacted": [_stamp(mine[head], vendor, at)]}
                done = {"at": at.isoformat(), "before": before.isoformat() if before else None, "parent": head if body else None,
                        "head": _commit_id(body) if body else None, "body": body, "ids": sorted(stale),
                        "drop": sorted({d for i in stale for k, d in mine[i].get("chunks", {}).items() if _of_vendor(k, vendor)})}
                write_atomic(journal, json.dumps(done).encode())
                removed += self._finish(repo, vendor, done, journal)
            manifests = self._manifests()
            marked = {i: [r for r in m.get("redacted", []) if r["source"] == vendor] for i, m in manifests.items() if m.get("repo") == repo}
            now = self.head(repo)
        m = manifests.get(now, {}) if now else {}
        return {
            "commit": done["head"] if done else None, "at": done["at"] if done else at.isoformat(), "head": now, "parent": m.get("parent"),
            "message": m.get("message"), "created_at": m.get("created_at"),
            "types": sorted({t for per in m.get("counts", {}).values() for t in per if not t.startswith("#")}),
            "sources": sorted({k.split("/")[0] for k in m.get("counts", {})}),
            "rewritten": [{"id": i, "added": manifests[i].get("added", {})} for i, marks in sorted(marked.items()) if marks and _commit_id(manifests[i]) != i],
            "held": sorted({t for marks in marked.values() for r in marks for t in r.get("types", [])}),
            "removed": removed,
        }

    def _manifests(self) -> dict[str, dict]:
        return {p.stem: json.loads(p.read_text()) for p in (self.root / "commits").glob("*.json")}

    def _finish(self, repo: str, vendor: str, plan: dict, journal: Path) -> int:
        """Carries out one journaled plan as written: its versions, its time, its drop list. A plan from before plans named
        their versions takes those made before its own time, under its own `before`."""
        at = datetime.fromisoformat(plan["at"])
        manifests = self._manifests()
        if "ids" in plan:
            ids = plan["ids"]
        else:
            cut = min(at, datetime.fromisoformat(plan["before"])) if plan["before"] else at
            ids = [i for i, m in manifests.items() if m.get("repo") == repo and _created(m) <= cut]
        # Versions are written as a commit writes them; chunks go only under the store lock held alone, against every
        # version on disk then, so none a commit has just named or reused is taken.
        with store_lock(self.root):
            if plan["body"]:
                write_atomic(self.root / "commits" / f"{plan['head']}.json", json.dumps(plan["body"], sort_keys=True).encode())
                manifests[plan["head"]] = plan["body"]
            for commit_id in sorted(ids):
                m = manifests.get(commit_id)
                if m is None or not _names(m, vendor):
                    continue
                parent = manifests.get(m["parent"]) if m.get("parent") else None
                m = {**m, "chunks": _keep(m.get("chunks", {}), vendor), "counts": _keep(m.get("counts", {}), vendor), "redacted": [*m.get("redacted", []), _stamp(m, vendor, at)]}
                m["added"] = self._delta(_keep(parent.get("counts", {}), vendor) if parent else {}, m["counts"])
                write_atomic(self.root / "commits" / f"{commit_id}.json", json.dumps(m, sort_keys=True).encode())
                manifests[commit_id] = m
            if plan["head"] and self.head(repo) == plan["parent"]:
                write_atomic(self.root / "refs" / repo, plan["head"].encode())
        removed = 0
        with store_lock(self.root, alone=True):
            used = {d for m in self._manifests().values() for d in m.get("chunks", {}).values()}
            for digest in sorted(set(plan["drop"]) - used):
                self._chunk_path(digest).unlink(missing_ok=True)
                for copy in (self.root.parent / "cache" / "visible").glob(f"{digest}-*.parquet"):
                    copy.unlink(missing_ok=True)
                removed += 1
        journal.unlink()
        return removed

    def verify(self, commit_id: str) -> dict:
        """Whether a version still holds what it says: every chunk it names present and hashing to its digest, its manifest
        hashing to its id (one `forget_source` rewrote is reported as redacted instead), and no source it is marked redacted
        for still named in it."""
        raw = (self.root / "commits" / f"{commit_id}.json").read_bytes()
        m = json.loads(raw)
        missing, corrupt = [], []
        for key, digest in sorted(m["chunks"].items()):
            path = self._chunk_path(digest)
            if not path.exists():
                missing.append(key)
            elif hashlib.sha256(path.read_bytes()).hexdigest()[:32] != digest:
                corrupt.append(key)
        gone = {r["source"] for r in m.get("redacted", [])}
        still = sorted({k for k in [*m["chunks"], *m["counts"]] if any(_of_vendor(k, v) for v in gone)})
        manifest = "ok" if hashlib.sha256(raw).hexdigest()[:40] == commit_id else "redacted" if m.get("redacted") else "mismatch"
        return {"commit": commit_id, "manifest": manifest, "missing": missing, "corrupt": corrupt, "still_named": still,
                "ok": not missing and not corrupt and not still and manifest != "mismatch"}


def _keep(part: dict, vendor: str) -> dict:
    return {k: v for k, v in part.items() if not _of_vendor(k, vendor)}


def _names(m: dict, vendor: str) -> bool:
    return any(_of_vendor(k, vendor) for k in [*m.get("chunks", {}), *m.get("counts", {})])


def _stamp(m: dict, vendor: str, at: datetime) -> dict:
    """The types go in the mark so a restored database can still tell which of its rows held this vendor's values."""
    cut = {t for k, per in m.get("counts", {}).items() if _of_vendor(k, vendor) for t in per}
    return {"source": vendor, "at": at.isoformat(), "types": sorted(cut)}


def _commit_id(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:40]


def _of_vendor(key: str, vendor: str) -> bool:
    return key.split("/")[0].split(".")[0].strip().lower() == vendor


def _created(m: dict) -> datetime:
    return datetime.fromisoformat(m["created_at"]) if m.get("created_at") else datetime.min.replace(tzinfo=timezone.utc)


def collect(store: Store, forget: Callable[[str], bool] = lambda repo: False) -> dict:
    """Deletes every version whose record `forget` names, then every chunk no version names, a commit's that crashed
    before naming its own included, and the visible copies cut from those. A version that can't be read could name any
    chunk, so then no chunk goes, and `unreadable` lists it; the forgotten versions still do."""
    with store_lock(store.root, alone=True):
        commits = store.root / "commits"
        versions, unreadable = {}, []
        for f in sorted(commits.glob("*.json")) if commits.exists() else []:
            try:
                versions[f] = json.loads(f.read_text())
            except (OSError, ValueError):
                unreadable.append(f.stem)
        gone = [f for f, body in versions.items() if forget(body.get("repo", ""))]
        named = {d for f, body in versions.items() if f not in gone for d in body.get("chunks", {}).values()}
        for f in gone:
            f.unlink()
        chunks = [] if unreadable else [p for p in (store.root / "chunks").glob("*/*.parquet") if p.stem not in named]
        for p in chunks:
            p.unlink()
        visible = store.root.parent / "cache" / "visible"
        copies = [p for p in visible.iterdir() if p.name.split("-")[0] not in named] if visible.exists() and not unreadable else []
        for p in copies:
            p.unlink(missing_ok=True)
    return {"versions": len(gone), "chunks": len(chunks), "copies": len(copies), **({"unreadable": unreadable} if unreadable else {})}


def _collect_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m selftrials_core.store collect", description=collect.__doc__)
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--forget-repo", action="append", default=[], help="a record whose versions all go")
    ap.add_argument("--forget-owner", action="append", default=[], help="a handle whose records' versions all go")
    args = ap.parse_args(argv)
    owners = tuple(f"{h}/" for h in args.forget_owner)
    print(json.dumps(collect(Store(args.store), lambda repo: repo in args.forget_repo or repo.startswith(owners))))
    return 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _hold_main(argv: list[str]) -> int:
    """Holds the store lock shared, as a commit does, until `--until` exists or the process it watches is gone: the
    nightly backup copies the store meanwhile, so collection can't take a version or chunk the copy has yet to reach."""
    ap = argparse.ArgumentParser(prog="python -m selftrials_core.store hold", description=_hold_main.__doc__)
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--until", required=True, type=Path, help="a file whose appearing releases the lock")
    ap.add_argument("--watch", type=int, help="the pid of the process that asked, its parent's when not given")
    ap.add_argument("--most", type=float, default=3 * 3600, help="seconds after which it lets go anyway")
    args = ap.parse_args(argv)
    watch, deadline = args.watch or os.getppid(), time.monotonic() + args.most
    with store_lock(args.store):
        print("held", flush=True)
        while not args.until.exists() and _alive(watch) and time.monotonic() < deadline:
            time.sleep(0.05)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Commit an importer's `<shape>.parquet` folder onto a repo, but only if its head is still `--parent`; or, given
    `collect` first, collect what no version names; or, given `hold`, hold the store lock shared."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["collect"]:
        return _collect_main(argv[1:])
    if argv[:1] == ["hold"]:
        return _hold_main(argv[1:])
    ap = argparse.ArgumentParser(prog="python -m selftrials_core.store", description=main.__doc__)
    ap.add_argument("--store", required=True, type=Path)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tables", required=True, type=Path, help="folder holding one <shape>.parquet per shape in schema/types.yaml")
    ap.add_argument("--message", required=True)
    ap.add_argument("--at", required=True, type=datetime.fromisoformat, help="commit time, ISO 8601 with offset")
    ap.add_argument("--parent", required=True, help="the head the caller last saw, or 'none' for a first version")
    args = ap.parse_args(argv)
    store = Store(args.store)
    expected = None if args.parent == "none" else args.parent
    tables = {}
    for shape in schema.SHAPES:
        path = args.tables / f"{shape}.parquet"
        if path.exists() and pq.ParquetFile(path).metadata.num_rows:
            tables[shape] = pq.read_table(path)
    # Lab results name their lab or clinic as the stream; the record's public list of sources never carries them.
    sources = sorted({s for shape, t in tables.items() if shape != "result" for s in pc.unique(t["source"]).to_pylist()})
    with record_lock(store.root, args.repo):
        if store.head(args.repo) != expected:
            print(f"{args.repo} changed while this import ran: its head is {store.head(args.repo)}, "
                  f"not {expected}", file=sys.stderr)
            return 3
        commit = store.commit(args.repo, tables, args.message, at=args.at, allow_empty=False)
    changed = commit != expected
    added = store.manifest(commit)["added"] if changed else {}
    print(json.dumps({"commit": commit, "parent": expected, "changed": changed, "added": added, "sources": sources}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
