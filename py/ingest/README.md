# selftrials-ingest

File importers. Each one turns a vendor export into `pyarrow` tables in the Body Data Standard's shapes (`sample`,
`interval`, `daily`, `annotation`, and `result` for lab results; `schema/FORMAT.md` describes them). Every batch is
checked with `selftrials_core.schema.validate` before it leaves the importer.

```bash
cd py/ingest
uv run pytest
uv run python -m selftrials_ingest export.zip --source apple --out out/   # --labs collect also reads lab results
uv run python -m selftrials_ingest body.csv --source csv --mapping mapping.json --out out/
uv run python -m selftrials_ingest.synth_apple --out /tmp/export.zip --days 1800   # a realistic ~2 GB export
uv run python scripts/bench_apple.py --days 1800 --zip
```

The CLI writes `out/{sample,interval,daily,annotation,result}.parquet` (zstd, all five shapes, even when one is
empty) and then `summary.json`: row counts, rows per type and tag, the local-day date range, warnings, and
importer counters. `summary.json` is written last, so if it is missing the import did not finish. It names
the input file but not its path, because paths often contain the owner's name. With `--progress` it also
prints `progress {"read": n, "total": N}` lines; for Apple Health these count bytes of the uncompressed
export.xml, so the web app can show how far a 2 GB import has got.

selftrials' own site runs this CLI, then `python -m selftrials_core.store` to commit the
Parquet folder onto the person's record. That commit refuses to land if the record's head moved meanwhile,
and returns the old head instead of an empty version when the import holds nothing new.

From Python: `import_apple(path)`, `import_oura(path)`, `import_whoop(path)`, `import_garmin(path)` and
`import_csv(path, CsvMapping(...))`. Each returns an `ImportResult(source, tables, stats, warnings)`.
Pass `sink=ParquetSink(dir)` to stream batches to disk instead of keeping them in memory (the CLI does this).

## What each importer covers

| Source | Input | Imports | Skips (counted in `stats` / `warnings`) |
|---|---|---|---|
| Apple Health | `export.zip`, or `export.xml` streamed with `lxml.iterparse` (and the `electrocardiograms/` and `clinical-records/` folders beside it) | HR, HRV SDNN, SpO₂ (fraction → %), respiratory rate, VO₂max, weight, body fat, lean mass, blood pressure, body and wrist temperature, glucose (mmol with molar mass → mg/dL) as samples. Steps, active energy and walking/running distance as intervals. Sleep stages, mindful sessions, workouts (`attrs`: sport, kcal, distance_m, hr_avg/max, indoor, ascent_m). One `ecg.recording` per ECG file (length from samples ÷ sample rate; `attrs`: classification, sample_rate, symptoms, device). Food logged by any app (energy, protein, carbohydrate, fat, fibre, sugar, sodium, caffeine, water) summed into `nutrition.*` per local day and app. Derived dailies: `steps.total`, `active_energy.total`, `hr.resting`, `sleep.duration` and stage durations. With `--labs collect`, lab results from Health Records: each FHIR Observation (DSTU2 or R4) as a `result` row through `labs.reading`, the institution as the stream | Workout routes (GPS), unmapped HK types, `ActivitySummary`, Correlation wrappers (their child Records also appear at the top level, so they are counted once), the `Me` element (birth date and sex are never read), an ECG file's Name and Date of Birth lines and its waveform, every other kind of clinical record (counted under `clinical_records`, its file never opened), DiagnosticReports that only group observations, and withdrawn (`entered-in-error`) results |
| Oura | Membership-hub zip / `App Data` folder (`;`-separated CSV with JSON cells), or API v2 JSON (`{"sleep": {"data": [...]}, ...}`) | `readiness.oura`, `sleep_score.oura`, `activity_score.oura`, `steps.total`, `active_energy.total`, `skin_temp.deviation`, `spo2.nightly`, main-sleep dailies (duration, stages, latency, efficiency, `hrv.rmssd.nightly`, `hr.resting` = lowest HR, `resp_rate.nightly`). Sleep periods → `sleep.session` plus stage intervals from the 30 s hypnogram (5 min if that is all there is). HR samples (daytime file plus in-sleep 5-min series), HRV (RMSSD) samples, skin temperature, VO₂max, workouts, tags → annotations | `rest`/`deleted` periods, files with no mapping yet (stress, resilience, cycle phases, cardiovascular age, meals, battery). `Subscriptions/` (account, contact, payment method) is never opened |
| Whoop | Export zip or folder of `physiological_cycles.csv`, `sleeps.csv`, `workouts.csv`, `journal_entries.csv` | `recovery.whoop`, `strain.whoop`, `sleep_performance.whoop`, `hr.resting`, `hrv.rmssd.nightly`, `skin_temp.nightly`, `spo2.nightly`, `resp_rate.nightly`, sleep duration/stages/efficiency. Sleeps (naps flagged) → sessions. Workouts (`attrs.strain_whoop` stays namespaced). Journal → annotations (tag = question slug, value yes/no, note) | Sleep need/debt/consistency, HR zones, energy burned per cycle. The export has no steps |
| Garmin | Bulk "Export Your Data" zip or folder: FIT files (also inside nested `UploadedFiles_*.zip`), `UDSFile_*.json`, `*_sleepData.json` | FIT `record` HR → samples, FIT `session` → workouts (sport, distance, kcal, HR, ascent). Dailies: steps, active kcal, resting HR, `body_battery.garmin` (the day's HIGHEST stat), sleep duration/stages, `resp_rate.nightly`, `sleep_score.garmin` | GPS positions in FIT records, GPX/TCX files, non-activity FIT files (monitoring), sleep rows that are `UNCONFIRMED`/`OFF_WRIST`, stress, HRV status |
| Known files (`known_files.py`) | Lingo and LibreView glucose CSVs, Omron Connect and openScale CSVs, Cronometer's daily summary or servings CSV, MacroFactor's export workbook, Hevy and Peloton workout CSVs; `--tz` gives the member's zone for times written without one | `glucose`; `bp.systolic`, `bp.diastolic`, `hr`; `weight`, `body_fat`, `body_water`, `muscle_mass` (openScale's percent times weight), `lean_mass`, `bone_mass`; `nutrition.*` per local day; MacroFactor weigh-ins at local noon; Hevy sessions as `workout` (`attrs`: sport `strength`, sets, reps, volume_kg) and a daily `strength.volume`; Peloton classes as `workout` (sport, kcal, distance_m, hr_avg), meditations as `mindful` | Days with no energy logged, warm-up sets, Omron's failed readings, openScale's 0 for a measure not taken, visceral fat (a scale maker's own index). A file of another kind is refused in one sentence |
| Generic CSV | Any CSV plus a `CsvMapping` (JSON) | One value per row: fixed `type` or a `type_column` (+ `type_map`), fixed `unit` or `unit_column`, converted from a small unit table. Timestamps are ISO, or `format` (strptime / `epoch_s` / `epoch_ms`), localized with `tz` (IANA or `+02:00`) when naive. Sample types → samples, interval types (optional `end` column) → intervals, daily types → the local day | Blank cells, non-numeric values, unmapped types, unconvertible units, unreadable times (counted). A naive timestamp with no `tz` is an error, not a guess |

## Decisions worth knowing

- **Times**: `t`/`start`/`end` are UTC, and `tz_offset_min` is the offset at capture. Apple, Oura and
  Whoop give the offset per record. Oura heart-rate/temperature rows and Garmin sleep rows are stamped in
  UTC only, so they take the offset from the nearest earlier stamped record (Oura) or that day's wellness
  summary (Garmin). For FIT files the offset comes from `activity.local_timestamp`.
- **Days are local, and a night belongs to the day you wake up.** When a day has several sleeps, the daily
  sleep rows come from the longest one; naps only appear as intervals. Apple sleep records from one source
  merge into a session when the gap is at most 90 minutes.
- **Sources are never merged.** Apple Health streams are `apple.<app>` (`apple.apple_watch`,
  `apple.iphone`, `apple.oura`, ...), and each gets its own dailies. Duplicates are left to the resolved
  view, which picks one source per day by the order in `schema/types.yaml`. The owner's name
  (`Avery’s Apple Watch`) is stripped before it becomes a stream name.
- **Vendor scores stay namespaced** (`readiness.oura`, `strain.whoop`, `body_battery.garmin`). Whoop
  workout strain goes in `attrs.strain_whoop`, never in a shared column.
- **Whoop journal**: answers are attached to the cycle whose recovery they affect, so an annotation is
  dated the day before that cycle's sleep: the local date of (cycle start − 12 h). This is inferred from
  real exports, not from Whoop documentation.
- **Reproductive and sexual health data is dropped at parse** unless `--reproductive collect` says the member turned
  collection on (`schema/reproductive.yaml` defines it). Every importer and normalizer hands rows to one `Collector`,
  which drops the category's types and tags; `summary.json` counts what was left out under `reproductive`, never by name.
- **GPS is never imported.** Routes, FIT positions and GPX files are only counted, and the count appears in
  the warnings.
- **Broken Apple exports**: iOS 16 shipped a malformed internal DTD and duplicated `startDate` attributes.
  The DTD is dropped before parsing (nothing in it is needed, and dropping it also rules out entity
  tricks), and lxml's recover mode keeps the record and counts the error.

## Performance

`selftrials_ingest.synth_apple` writes a realistic export, type by type as iOS does: an Apple Watch (upgraded
halfway), an iPhone, a Withings scale, Clock and Calm, over `--days` of history with US daylight saving,
trips abroad, illness and wear gaps. Per day that is about 570 HR records (5-second samples in workouts),
700 active and 470 basal energy records, overlapping Watch and iPhone steps and distance, HRV with its
beat-to-beat lists, sleep stages, SpO₂, respiratory rate, wrist temperature, stand hours, audio exposure,
walking metrics, meals logged by a food app, and workouts with routes, then `ActivitySummary` rows, plus lab
results (an R4 panel every 90 days, a DSTU2 clinic visit a year) with their FHIR files and a 30-second ECG every
few weeks. 1,800 days is 4.9M records and 2.0 GB.

`scripts/bench_apple.py` generates that file in a temp dir, runs each import in its own process and reads
peak RSS from `wait4`. Measured on this Mac (Apple Silicon, Python 3.12, lxml 6.1), 1,800 days:

| File | Mode | Seconds | MB/s | Records/s | Peak RSS |
|---|---|---|---|---|---|
| 2,015 MB xml | stream to Parquet (CLI) | 23.0 | 88 | 214k | 166 MB |
| 2,015 MB xml, 90 MB zip | stream to Parquet (CLI) | 22.8 | 88 | 215k | 184 MB |
| 2,015 MB xml | in-memory tables | 21.7 | 93 | 226k | 498 MB |

The PLAN target is a 2 GB export in under 5 minutes. Through the web app (upload, queue, import, commit)
the 2 GB `export.xml` took 31 s end to end on this machine: about 4 s to upload locally, 22 s to parse and
3 s to commit. The commit step reads the importer's Parquet back into memory and peaked at 870 MB for this
file, so it, not the XML parse, sets the memory ceiling.

## Format sources

Fixtures copy the headers, key names, units and value formats of real exports found in public repos, with
synthetic values.

- **Apple Health**: the DTD that ships inside `export.xml` (HealthKit Export Version 14); real
  `Workout`/`WorkoutStatistics`/Correlation snippets in
  [ashtom/hkimport](https://github.com/ashtom/hkimport) tests; the iOS 16 DTD and duplicate-attribute
  bugs in [dogsheep/healthkit-to-sqlite#24](https://github.com/dogsheep/healthkit-to-sqlite/issues/24)
  and the [Apple Community thread](https://discussions.apple.com/thread/254202523) it cites.
- **Oura**: a 2025 membership-hub export in
  [addymmoran/data](https://github.com/addymmoran/data) (`oura/…/App Data/*.csv`) for file names, the `;`
  separator, JSON-in-cell columns and `Subscriptions/`. Field names follow the
  [Oura API v2](https://cloud.ouraring.com/v2/docs) models. The hypnogram codes (1 deep, 2 light, 3 REM,
  4 awake) were checked against that export: on 40 real nights, the 30 s phase counts reproduce
  `deep/light/rem_sleep_duration` and `awake_time`.
- **Whoop**: export CSVs in [tanarchytan/whoop-dataset](https://github.com/tanarchytan/whoop-dataset),
  [maxwellpatt/whoop-thereitis](https://github.com/maxwellpatt/whoop-thereitis) (journal),
  [celiamorse/Machine-Learning-Final-Project](https://github.com/celiamorse/Machine-Learning-Final-Project)
  (workouts with distance/altitude) and
  [gmelikian/whoopmetrics-codespace](https://github.com/gmelikian/whoopmetrics-codespace) (workouts without
  "Activity name"). Those files confirm that times are local wall-clock with "Cycle timezone" `UTC±HH:MM`.
- **Garmin**: `UDSFile_*.json` and `*_sleepData.json` in
  [pianoholic0120/IoT](https://github.com/pianoholic0120/IoT) and
  [Ragazoor/SleepProject](https://github.com/Ragazoor/SleepProject) (UNCONFIRMED/OFF_WRIST rows); folder
  layout in [oliviermirat/MyAIGuide](https://github.com/oliviermirat/MyAIGuide); nested
  `UploadedFiles_0-_Part1.zip` per Garmin forum and
  [intervals.icu](https://forum.intervals.icu/t/which-files-are-needed-for-importing-all-garmin-data/97571)
  threads. The FIT fixture is encoded at test time (`tests/conftest.py`) and decoded by `fitdecode`, which
  checks its CRC.
- **LibreView CSV** (generic-CSV fixture): the header in
  [Warren8824/cgm-data-processor](https://github.com/Warren8824/cgm-data-processor) `sample_data/`.
- **Known files** (`tests/fixtures/known`): Lingo's header in
  [nhanduahau/glucoseTrends](https://github.com/nhanduahau/glucoseTrends); LibreView's US layout in
  [staskh/iglu_python](https://github.com/staskh/iglu_python) `tests/data`; Omron Connect's in
  [padrian2s/bp_ui](https://github.com/padrian2s/bp_ui); openScale's from its own exporter at v2.5.4 and v3.1
  ([oliexdev/openScale](https://github.com/oliexdev/openScale)); Cronometer's daily summary and servings in
  [wilyanse/dev_blog_notebooks](https://github.com/wilyanse/dev_blog_notebooks) `data/`; MacroFactor's sheet and column
  names from [larssondaniel/gauge](https://github.com/larssondaniel/gauge)'s parser (no real workbook found); Hevy's in
  [TonyTromp/HevyConnect](https://github.com/TonyTromp/HevyConnect); Peloton's in
  [jack-cao-623/peloton_workouts](https://github.com/jack-cao-623/peloton_workouts).

## Known gaps

- The legacy Oura Cloud v1 JSON export (pre-2024 `summary_date`/`hypnogram_5min`) is not read.
- Apple: `ActivitySummary` rings, cycling/swimming distance, walking HR average, the ECG waveform, audiogram
  data, clinical records other than lab results, vitamins and minerals, and state-of-mind are skipped. `InBed`-only
  sessions (iPhone bedtime) are counted but not emitted. ECG files with a localized header (not English) are
  counted as unreadable. The layout of `clinical-records/` and `electrocardiograms/` is user-reported, not
  checked against a real export yet.
- Garmin: no per-epoch sleep stages (the export has totals only), stress, HRV status, Pulse Ox, or the
  `summarizedActivities.json` fallback for activities without a FIT file.
- Annotations carry no sensitivity flag, but Whoop and Oura tags can be sensitive (sex, cannabis,
  period). The publish-review step has to decide which tags are private by default.
- Raw vendor payloads are not kept here. The caller still has the original file.
