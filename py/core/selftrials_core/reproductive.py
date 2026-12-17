"""Reproductive and sexual health data as schema/reproductive.yaml defines it: the test every importer and normalizer
applies before a record is kept, and `scrub`, which takes what was collected back out of every version of a record."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from functools import cache, lru_cache
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from selftrials_core import schema
from selftrials_core.store import Store, _canonical, _counts, _loose, collect, record_lock, store_lock, write_atomic


def definition_path() -> Path:
    return schema.types_path().with_name("reproductive.yaml")


@cache
def _raw() -> dict:
    return yaml.safe_load(definition_path().read_text())


@cache
def types() -> frozenset[str]:
    return frozenset(t.name for t in schema.registry().types.values() if t.category == "reproductive")


def is_type(name: str) -> bool:
    return name in types()


@cache
def apple() -> frozenset[str]:
    return frozenset(_raw()["apple"])


def apple_tag(identifier: str) -> str:
    """HKCategoryTypeIdentifierSexualActivity -> sexual_activity, the tag such a record becomes when collected."""
    name = re.sub(r"^HK(Category|Quantity)TypeIdentifier", "", identifier)
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()).strip("_")


_INVISIBLE = re.compile("[\u00ad\u200b-\u200d\u2060\ufeff]")


def words(text: str) -> list[str]:
    """'Did you have your period?' -> did, you, have, your, period; 'IUDCheck' -> iud, check; 'PMS2' -> pms, 2.
    Compatibility forms are folded first (fullwidth letters, a no-break space) and invisible ones dropped."""
    text = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text).lower()
    return [w for w in re.split(r"[^a-z0-9]+|(?<=[a-z])(?=[0-9])|(?<=[0-9])(?=[a-z])", text) if w]


def _phrases(key: str) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(p.split("_")) for p in _raw()[key])


@cache
def _vocabulary():
    raw = _raw()
    phrases = _phrases("phrases")
    return (frozenset(raw["words"]) | {"".join(p) for p in phrases}, tuple(raw["prefixes"]), phrases, _phrases("except"),
            _phrases("still"), raw["same"])


def _covers(ws: list[str], i: int, phrases, same: dict[str, str]) -> bool:
    """Whether one of `phrases` sits in `ws` over the word at `i`."""
    return any(
        all(same.get(ws[s + k], ws[s + k]) == w for k, w in enumerate(p))
        for p in phrases for s in range(max(0, i - len(p) + 1), min(i, len(ws) - len(p)) + 1)
    )


def _occurs(ws: list[str], phrases) -> bool:
    return any(ws[s:s + len(p)] == list(p) for p in phrases for s in range(len(ws) - len(p) + 1))


@lru_cache(maxsize=8192)
def is_text(text: str) -> bool:
    """Whether a tag, journal question, column label or file name speaks of reproductive or sexual health."""
    exact, prefixes, phrases, unless, still, same = _vocabulary()
    ws = words(text)

    def counts(i: int, w: str) -> bool:
        if not (w in exact or w.startswith(prefixes)):
            return False
        return not _covers(ws, i, unless, same) or _covers(ws, i, still, same)

    return any(counts(i, w) for i, w in enumerate(ws)) or _occurs(ws, phrases)


@cache
def _brands() -> tuple[tuple[tuple[str, ...], ...], frozenset[str]]:
    brands = _phrases("brands")
    return brands, frozenset("".join(b) for b in brands)


@lru_cache(maxsize=8192)
def is_name(name: str) -> bool:
    """Whether a source or device name speaks of it: in its words, or by naming an app or maker known for it."""
    brands, joined = _brands()
    ws = words(name)
    return is_text(name) or _occurs(ws, brands) or any(w in joined for w in ws)


def neutral_message(message: str) -> str:
    """A version's message that named it, as one that doesn't: 'Nov 20 sync: Flo +1 night' -> 'Nov 20 sync'."""
    sync = re.match(r"[A-Z][a-z]{2} \d{1,2} sync", message)
    return sync.group(0) if sync else "Import a CSV file" if "csv" in message.lower() else "Import a file"


def neutral_source(source: str) -> str:
    """'apple.flo' -> 'apple.app': the vendor stays, the app's name goes."""
    return f"{source.split('.')[0]}.app" if "." in source else "app"


def is_oura_file(stem: str) -> bool:
    return any(part in stem.lower() for part in _raw()["oura_files"])


def _caught(shape: str, key: str) -> bool:
    return is_text(key[1:]) if shape == "annotation" else is_type(key)


def _versions(store: Store, repo: str) -> list[str]:
    """Every version on disk whose manifest names this record, an amended-away one with no row and no child included, the
    head last: a scrub that stops partway leaves the record's head showing what is left, which is what the page reads."""
    out = []
    for f in sorted((store.root / "commits").glob("*.json")):
        if json.loads(f.read_text()).get("repo") == repo:
            out.append(f.stem)
    head = store.head(repo)
    return sorted(out, key=lambda cid: cid == head)


def scrub(store: Store, repo: str) -> dict[str, int]:
    """Rewrites each version in place, pinned ids kept, without the category's rows and tags or a source or device named
    for it ('apple.flo' becomes 'apple.app'); then collects every chunk nothing names, so running it again finishes a
    run that stopped after rewriting the versions."""
    with store_lock(store.root):
        report = _rewrite(store, repo)
    return {**report, "chunks_removed": collect(store)["chunks"]}


def _renamed(key: str) -> str:
    source, shape, month = key.split("/")
    return f"{neutral_source(source)}/{shape}/{month}" if is_name(source) else key


def _cleaned(store: Store, shape: str, digest: str, caught: bool) -> tuple[pa.Table | None, int]:
    """The chunk without the category's rows, sources or devices, and the rows taken out; None when nothing changes."""
    table = pq.read_table(store._chunk_path(digest))
    kept = table
    if caught:
        values = table["tag" if shape == "annotation" else "type"].to_pylist()
        keep = [not (is_text(v) if shape == "annotation" else is_type(v)) for v in values]
        kept = table.filter(pa.array(keep, type=pa.bool_()))
    if shape == "result":
        # An unlisted lab result is caught by the name it was printed under, which only its attrs keep.
        named = [is_text(json.loads(a).get("name") or "") if a else False for a in kept["attrs"].to_pylist()]
        if any(named):
            kept = kept.filter(pa.array([not n for n in named], type=pa.bool_()))
    names = {"source": lambda v: neutral_source(v) if is_name(v) else v, "device": lambda v: None if v is not None and is_name(v) else v}
    for column, rename in names.items():
        if column in kept.column_names:
            values = kept[column].to_pylist()
            new = [rename(v) for v in values]
            if new != values:
                kept = kept.set_column(kept.column_names.index(column), column, pa.array(new, type=kept.schema.field(column).type))
    return (None if kept is table else kept), table.num_rows - kept.num_rows


def _rewrite(store: Store, repo: str) -> dict[str, int]:
    cleaned: dict[str, pa.Table | None] = {}
    removed_rows = versions = 0
    for cid in _versions(store, repo):
        path = store.root / "commits" / f"{cid}.json"
        body = json.loads(path.read_text())
        groups: dict[str, list[tuple[str, str]]] = {}
        for key, digest in body["chunks"].items():
            groups.setdefault(_renamed(key), []).append((key, digest))
        chunks, counts, changed = {}, {}, False
        for new_key, parts in groups.items():
            shape = new_key.split("/")[1]
            for key, digest in parts:
                caught = any(_caught(shape, k) for k in body["counts"].get(key, {}))
                if digest not in cleaned and (caught or key != new_key or shape in ("sample", "interval", "result")):
                    cleaned[digest], removed = _cleaned(store, shape, digest, caught)
                    removed_rows += removed
            if len(parts) == 1 and cleaned.get(parts[0][1]) is None:
                chunks[new_key], counts[new_key] = parts[0][1], body["counts"][parts[0][0]]
                continue
            changed = True
            tables = [cleaned.get(d) if cleaned.get(d) is not None else pq.read_table(store._chunk_path(d)) for _, d in parts]
            merged = tables[0] if len(tables) == 1 else _canonical(shape, pa.concat_tables([t.cast(_loose(shape)) for t in tables]))
            if merged.num_rows:
                chunks[new_key], counts[new_key] = store.put_chunk(merged), _counts(shape, merged)
        if is_name(body.get("message", "")):
            body["message"] = neutral_message(body["message"])
            changed = True
        if changed:
            body["chunks"], body["counts"] = dict(sorted(chunks.items())), dict(sorted(counts.items()))
            body["added"] = {k: v for k, v in body["added"].items() if not _caught("annotation" if k.startswith("#") else "daily", k)}
            write_atomic(path, json.dumps(body, sort_keys=True).encode())
            versions += 1
    return {"versions": versions, "rows": removed_rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m selftrials_core.reproductive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scrub", help="take reproductive and sexual health data out of every version of one record")
    s.add_argument("--store", required=True, type=Path)
    s.add_argument("--repo", required=True)
    args = ap.parse_args(argv)
    store = Store(args.store)
    with record_lock(store.root, args.repo):
        report = scrub(store, args.repo)
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
