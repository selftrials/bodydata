"""Benchmark the Apple Health importer on a synthetic export.xml written to a temp dir (never the repo).

    uv run python scripts/bench_apple.py --days 1800 [--zip] [--keep]   # 1800 days is about 2 GB

Each import runs in its own child process so peak RSS (from wait4) belongs to that import alone.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from selftrials_ingest.synth_apple import generate

IN_MEMORY = "import sys; from selftrials_ingest import import_apple; r = import_apple(sys.argv[1]); print(r.stats['rows'])"


def measure(cmd: list[str]) -> tuple[float, float, str]:
    """(wall seconds, peak RSS in MB, stdout) of one child process."""
    started = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    out = proc.stdout.read()
    _, status, usage = os.wait4(proc.pid, 0)
    if status:
        raise SystemExit(f"{cmd} failed with status {status}")
    rss = usage.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)
    return time.perf_counter() - started, rss, out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=400, help="days of synthetic history (1800 is about 2 GB)")
    parser.add_argument("--zip", action="store_true", help="also import the same export as export.zip")
    parser.add_argument("--skip-memory-mode", action="store_true", help="only run the streaming CLI path")
    parser.add_argument("--keep", action="store_true", help="leave the temp dir behind")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="selftrials-bench-"))
    try:
        xml = work / "export.xml"
        started = time.perf_counter()
        records = generate(xml, args.days)["records"]
        size_mb = xml.stat().st_size / 1e6
        print(f"generated {records:,} records, {size_mb:,.0f} MB in {time.perf_counter() - started:.0f}s ({work})")
        inputs = [xml]
        if args.zip:
            archive = work / "export.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                z.write(xml, "apple_health_export/export.xml")
            inputs.append(archive)
        print(f"{'mode':<22}{'seconds':>9}{'MB/s':>8}{'records/s':>12}{'peak RSS MB':>13}{'2 GB est.':>11}")
        for path in inputs:
            modes = [("stream to parquet", [sys.executable, "-m", "selftrials_ingest", str(path), "--source", "apple",
                                            "--out", str(work / "out")])]
            if not args.skip_memory_mode:
                modes.append(("in-memory tables", [sys.executable, "-c", IN_MEMORY, str(path)]))
            for label, cmd in modes:
                seconds, rss, _ = measure(cmd)
                name = f"{label} ({path.suffix[1:]})"
                print(f"{name:<22}{seconds:>9.1f}{size_mb / seconds:>8.1f}{records / seconds:>12,.0f}"
                      f"{rss:>13,.0f}{2000 / (size_mb / seconds):>10.0f}s")
    finally:
        if not args.keep:
            shutil.rmtree(work)


if __name__ == "__main__":
    main()
