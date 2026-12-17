"""`python -m selftrials_ingest <file> --source apple|oura|whoop|garmin|labreport|fhir|mirobody|lingo|...|csv --out <dir>`; `--source labreport
--preview` prints what each confirmed lab row would become, one JSON line per row, and writes nothing.

Writes <dir>/{sample,interval,daily,annotation,result}.parquet and <dir>/summary.json; summary.json is written
last, so its absence means the import did not finish.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import IMPORTERS, ZONED, CsvMapping, ParquetSink, import_apple, import_csv, labreport


def _input_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() else path.stat().st_size


class _Progress:
    """`progress {"read": n, "total": N}` lines on stdout, at most four a second plus the last one."""

    def __init__(self):
        self.last = 0.0

    def __call__(self, read: int, total: int) -> None:
        now = time.perf_counter()
        if read < total and now - self.last < 0.25:
            return
        self.last = now
        print("progress " + json.dumps({"read": read, "total": total}), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m selftrials_ingest", description="Import a health-data export.")
    parser.add_argument("path", type=Path, help="export file, zip or unzipped folder")
    parser.add_argument("--source", required=True, choices=[*IMPORTERS, "csv"])
    parser.add_argument("--out", type=Path, help="directory for the Parquet files and summary.json")
    parser.add_argument("--mapping", help="column mapping for --source csv: inline JSON or a JSON file")
    parser.add_argument("--batch-rows", type=int, default=65_536, help="rows per Parquet row group")
    parser.add_argument("--progress", action="store_true", help="print 'progress {json}' lines while reading")
    parser.add_argument("--reproductive", choices=["skip", "collect"], default="skip",
                        help="collect reproductive and sexual health data only when the member has turned it on")
    parser.add_argument("--tz", help="the member's time zone (IANA), for a known file or FHIR record whose times have no UTC offset")
    parser.add_argument("--labs", choices=["skip", "collect"], default="skip",
                        help="--source apple: read lab results from Health Records only when the member asked for them")
    parser.add_argument("--preview", action="store_true", help="with --source labreport: print each row's reading, write nothing")
    args = parser.parse_args(argv)
    if args.preview:
        if args.source != "labreport":
            parser.error("--preview is for --source labreport")
        for row in labreport.preview(args.path, reproductive=args.reproductive == "collect"):
            print(json.dumps(row, ensure_ascii=False), flush=True)
        return 0
    if args.out is None:
        parser.error("--out is required")
    if args.source == "csv" and not args.mapping:
        parser.error("--source csv needs --mapping")
    started = time.perf_counter()
    (args.out / "summary.json").unlink(missing_ok=True)
    sink = ParquetSink(args.out)
    report = _Progress() if args.progress else None
    if report:
        report(0, _input_size(args.path))
    try:
        keep = args.reproductive == "collect"
        if args.source == "csv":
            result = import_csv(args.path, CsvMapping.from_json(args.mapping), sink=sink, batch_rows=args.batch_rows, reproductive=keep)
        elif args.source == "apple":
            result = import_apple(args.path, sink=sink, batch_rows=args.batch_rows, progress=report, reproductive=keep,
                                  labs=args.labs == "collect")
        elif args.source in ZONED:
            result = IMPORTERS[args.source](args.path, tz=args.tz, sink=sink, batch_rows=args.batch_rows, reproductive=keep)
        else:
            result = IMPORTERS[args.source](args.path, sink=sink, batch_rows=args.batch_rows, reproductive=keep)
    finally:
        sink.close()
    summary = {"input": args.path.name, **result.summary(), "seconds": round(time.perf_counter() - started, 2)}
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    for shape, count in summary["rows"].items():
        print(f"{shape:<11}{count:>12,} rows")
    span = summary["date_range"]
    print(f"{'dates':<11}{span['start']} .. {span['end']}" if span else "dates      none")
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"wrote {args.out}/summary.json in {summary['seconds']}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
