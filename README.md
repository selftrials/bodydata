# bodydata

The Body Data Standard is an open format for one person's health record: readings from wearables, glucose
sensors, scales and cuffs, sleep and workouts, daily values, tags and lab results, each in one fixed unit. This
repository holds the standard, `bodydata` (a reader that opens a record in a few lines of Python and hands it to the
libraries people already use for heart rate, glucose, sleep and activity), the importers that turn device exports into
the standard, and three open scores. It is maintained by [selftrials](https://selftrials.com), an open platform for
health wearables, where every record download is a Body Data Standard file. Apache-2.0.

## Read a record

You need Python 3.10 or newer. Nothing is on PyPI yet, so install the reader from a copy of this repository:

```bash
git clone https://github.com/selftrials/bodydata.git bodydata
cd bodydata
python3 -m venv .venv && . .venv/bin/activate
pip install ./py/client
```

With [uv](https://docs.astral.sh/uv/), `uv venv && uv pip install ./py/client` does the same. The reader needs only
pandas and pyarrow.

Your record is the zip from the Download button on your record's page on selftrials. If you don't have one, use
`py/client/examples/sample-record.zip`: a made-up month of one person's watch, glucose sensor, blood pressure cuff and
two lab panels. Every value in it is synthetic.

```python
import bodydata

record = bodydata.open("py/client/examples/sample-record.zip")   # or the zip you downloaded
print(record)                                                        # what it holds, by shape
resting = record.daily("hr.resting")       # one row a day: date, type, value, unit, source
glucose = record.samples("glucose")        # every reading: t (UTC), tz_offset_min, value in mg/dL, source
```

Every method returns a pandas DataFrame with every value in its type's one unit, so a frame from an Oura ring and one
from an Apple Watch line up without conversion.

## Hand it to a library

`bodydata.to.<library>` gives each library the input its own documentation asks for. Then you call the library as
its documentation shows. A forecast of resting heart rate with [Prophet](https://facebook.github.io/prophet/):

```bash
pip install prophet
```

```python
import bodydata
from prophet import Prophet
from bodydata.to import prophet

record = bodydata.open("py/client/examples/sample-record.zip")
model = Prophet().fit(prophet.frame(record, "hr.resting"))
forecast = model.predict(model.make_future_dataframe(periods=7))
print(forecast.set_index("ds")[["yhat", "yhat_lower", "yhat_upper"]].tail(3).round(1))
```

The same way, the reader hands glucose to [cgmquantify](https://github.com/brinnaebent/cgmquantify) and, as a CSV,
to [iglu](https://irinagain.github.io/iglu/) in R; heartbeat intervals to [NeuroKit2](https://neuropsychology.github.io/NeuroKit/),
[HeartPy](https://python-heart-rate-analysis-toolkit.readthedocs.io/), [hrv-analysis](https://aura-healthcare.github.io/hrv-analysis/)
and [pyHRV](https://pyhrv.readthedocs.io/); steps to [pyActigraphy](https://ghammad.github.io/pyActigraphy/); lab
results to [BioAge](https://github.com/dayoonkwon/BioAge) in R; glucose readings to your own
[Nightscout](https://nightscout.github.io/) site; and the whole record to FHIR R4 and to Open mHealth and IEEE 1752.1
data points. [py/client/README.md](py/client/README.md) has each one's few lines, and how to install the libraries
whose releases need care.

Those projects are not part of selftrials and don't endorse it. Each library keeps its own licence, which applies
when you install and run it; nothing from them is copied into this repository.

## The format

[schema/FORMAT.md](schema/FORMAT.md) is the Body Data Standard in one document: what the download holds, the five row
shapes and their columns, every unit, every type, each type's equivalent in Open mHealth, FHIR (LOINC), HealthKit and
Health Connect, and the lab markers. It is written from three files, and a test fails when it no longer matches them:

| File | What it is |
|---|---|
| `schema/types.yaml` | The contract: units, the five shapes, every type with its sensitive flag, the default order of sources, and the download's layout. |
| `schema/mappings.yaml` | Each type's nearest equivalent in four other standards, or why it has none. |
| `schema/labs.yaml` | Lab markers: the LOINC codes that mean each, the names labs print for it, and unit conversions. |

The standard has a version (`bodydata.SPEC_VERSION`, and `spec_version` in every download). A type is added only in a
minor version and renamed or removed only in a major one, so this reader reads any `1.x` record.

## The importers

`py/ingest` turns the files people export from their own accounts into the format: Apple Health (with its ECGs, lab
results and food), Oura, WHOOP, Garmin's bulk export, FIT, GPX and TCX files and Strava's bulk export, FHIR health
records, lab results typed from a report, Lingo, LibreView, Omron, openScale, Cronometer, MacroFactor, Hevy and Peloton files, and any CSV
with a column mapping. It also normalises the payloads a live sync receives from a device maker's API; it never holds
a key or signs in anywhere.

```bash
cd py/ingest
uv run python -m selftrials_ingest export.zip --source apple --out out/   # Parquet files in the five shapes
```

Without uv, `pip install ./py/core ./py/ingest` and run `python -m selftrials_ingest` the same way.
[py/ingest/README.md](py/ingest/README.md) says what each importer reads and what it leaves out. `py/core` validates
tables against the contract and stores them as versioned Parquet chunks.

## The scores

`ts` is `@selftrials/methods`: selftrials' own sleep, recovery and load scores, the maths of a person's usual range,
and the formula language for custom metrics. They are pure functions of one person's days, safe in a browser. The
package isn't on npm: build it and import from `ts/dist`, or point a bundler at `ts/src`.

```ts
import { SCORES } from "./ts/dist/scores.js";

// Points are { date: "2026-03-01", value: 412, source: "oura" }: one value a day per type.
const recovery = SCORES.find((s) => s.id === "recovery.selftrials")!;
recovery.compute({ series: { "hrv.rmssd.nightly": hrv, "hr.resting": restingHr } }, "2026-03-31"); // null until it has enough nights
```

A score never stands in for a device maker's own score, and a missing input gives no value rather than a zero. A
changed method is a new version, so a result keeps the version it was worked out with.

## What this is not

- **Not the site.** Accounts, sharing and privacy settings, the live connections to device makers and the pages stay
  in selftrials' own repository.
- **Not medical advice, and not a medical device.** The scores are conventions with every constant printed on their
  method card. None has been validated against a health outcome.
- **No one's data.** Every fixture and sample is synthetic, made by hand or by code here. See NOTICE for the few
  files that follow a published format or example.
- **Not an official client of any device maker.** The importers read files people download from their own accounts.

## Development

Python, with [uv](https://docs.astral.sh/uv/) (it fetches Python 3.12 for you):

```bash
for d in py/*/; do (cd "$d" && uv run --locked pytest -q) || break; done
```

TypeScript, with Node 22 or newer and pnpm:

```bash
cd ts
pnpm install --frozen-lockfile
pnpm run typecheck && pnpm run build && pnpm test
```

CI runs both on every pull request (`.github/workflows/ci.yml`).

This repository is a one-way mirror. Changes land in selftrials' own repository first, and each sync replaces this
tree with a fresh copy, so its history is a series of syncs. Pull requests are welcome all the same: a maintainer
applies an accepted one there, keeping you as its author, and the next sync brings it here. See
[CONTRIBUTING.md](CONTRIBUTING.md). Two things read differently because of that:

- **Method cards name files as selftrials lays them out.** `web/lib/metrics/scores.ts` is `ts/src/scores.ts` here,
  `formula.ts` and `usual.ts` likewise; `py/` and `schema/` keep their paths.
- **Some test files are written by the site's own tests**, so the Python, the TypeScript and the pages provably agree:
  `py/client/tests/golden_sources.json`, `py/ingest/tests/fixtures/csv/import_units.json` and `preview_golden.json`.
  Change one only together with the code that reads it.

`ts/src/shared.ts` stands in for the few things the scores take from the rest of the site: the shape of one day's
value, a method card, and the order sources are read in. Its test holds that order equal to `schema/types.yaml` and
to the reader's.

## Licence

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). Security reports: [SECURITY.md](SECURITY.md).

