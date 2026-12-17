# bodydata

Read a Body Data Standard record as pandas DataFrames, on your own machine. Any record downloaded from
[selftrials](https://selftrials.com) is one.

The package is not on PyPI yet. Until it is, install it from a copy of the bodydata repository, from its
root: `pip install ./py/client`, and an extra as `pip install "./py/client[prophet]"`. The commands below use the
names PyPI will take (`pip install "bodydata[prophet]"`).

```python
import bodydata
record = bodydata.open("record.zip")        # the zip from your record's download
glucose = record.samples("glucose")           # t (UTC), tz_offset_min, type, value, unit, source, device
```

Or fetch it straight from the site with a token that has the `download` scope:

```python
record = bodydata.open("@yourhandle", token="...")   # or set SELFTRIALS_TOKEN
```

## What a record holds

| Method | Shape | Rows |
|---|---|---|
| `record.samples(type)` | sample | Point readings: `glucose`, `hr`, `weight`, `hrv.sdnn`... |
| `record.intervals(type)` | interval | Spans with a start and an end: sleep stages, workouts, steps |
| `record.daily(type)` | daily | One value a day per source: `sleep.duration`, `hr.resting`... |
| `record.annotations()` | annotation | Tags logged for a day, such as `alcohol` or a protocol's adherence |
| `record.results(marker)` | result | Lab results, such as `lab.hba1c`; only the record's owner with the labs permission gets them |

Leave out the type to get every row of a shape. `record.types()` lists what the record holds, and
`record.types("annotation")` the tags. `record.manifest` is the download's own description: handle, data version,
export time and sources. A shape the record has no file for gives an empty frame with the right columns.
`examples/sample-record.zip` is a made-up month to try it on; `schema/FORMAT.md` describes every file in a download.

Every value is in its type's canonical unit, as `schema/types.yaml` defines it. Timestamps are tz-aware UTC, and
`tz_offset_min` keeps the wearer's local offset in minutes at the time, so local time is
`t + pd.to_timedelta(tz_offset_min, "min")`. Dates are the wearer's local calendar date. `attrs` is a JSON string.
When `manifest["dates_shifted"]` is true, every date was moved by the same number of days before export.

`record.validate()` checks each file's columns, their types and the manifest's counts against the spec, and raises
`bodydata.SpecError` listing every difference.

## Handing a record to other libraries

`bodydata.to.<library>` gives each library the input its own documentation describes, so you then call the
library the way its docs show. When two sources report the same thing, the day takes the one first in the site's
source order; pass `source="oura"` for one source, or `order={"hr.resting": ["oura"]}` for the order you set on the
site.

[Prophet](https://facebook.github.io/prophet/), from any daily type (`pip install "bodydata[prophet]"`):

```python
from prophet import Prophet
from bodydata.to import prophet
m = Prophet().fit(prophet.frame(record, "hr.resting"))   # forecast: m.predict(m.make_future_dataframe(periods=30))
```

[cgmquantify](https://github.com/brinnaebent/cgmquantify), from glucose readings. Its PyPI releases do not install,
so install it from GitHub: `pip install "cgmquantify @ git+https://github.com/brinnaebent/cgmquantify@96815f4d5fa6c6cf664bf73b64eaab4cfa1a071e"`.

```python
import cgmquantify as cgm
from bodydata.to import cgmquantify
mean, median, low, high, q1, q3 = cgm.summary(cgmquantify.frame(record))
```

[iglu](https://irinagain.github.io/iglu/), in R, from a CSV of glucose readings in its `id`, `time`, `gl` layout:

```python
from bodydata.to import iglu
iglu.write_csv(record, "glucose.csv")
# in R: library(iglu); all_metrics(read.csv("glucose.csv"), tz = "UTC")
```

[Nightscout](https://nightscout.github.io/): your glucose readings sent to your own site as entries, in batches,
skipping any it already holds. The address and secret are used for this call and never stored.

```python
from bodydata.to import nightscout
nightscout.send(record, "https://my-cgm.example.com", api_secret="...")   # {"sent": 4032, "skipped": 0}
```

**BioAge (R): Phenotypic Age from your lab results.** One row per panel date with the nine markers in BioAge's
units. You give your age, since the record stores none; a marker a panel lacks is left empty and named in `missing`.

```python
from bodydata.to import bioage
bioage.write_csv(record, "phenoage.csv", age=52)
open("phenoage.R", "w").write(bioage.rscript("phenoage.csv"))   # then: Rscript phenoage.R
```

**pyActigraphy: rest-activity rhythm from steps.** Steps per minute in local time. A day with no steps is masked,
never filled.

```python
from bodydata.to import pyactigraphy
raw = pyactigraphy.raw(record)
print(raw.IS(), raw.IV(), raw.RA())
```

pyActigraphy 1.2.2, the newest release on PyPI, needs scikit-learn 1.0.1, which doesn't install on recent Pythons.
Its 1.2.3 tag does, on Python 3.10 to 3.12:
`pip install "pyActigraphy @ git+https://github.com/ghammad/pyActigraphy@v1.2.3"`. Once 1.2.3 reaches PyPI,
`pip install "bodydata[pyactigraphy]"` will do the same. `pyactigraphy.frame(record)` gives the same minutes as a
DataFrame without pyActigraphy.

**FHIR R4: a Bundle of Observations.** Each value whose type has a LOINC code, with its UCUM unit, plus lab results.
`fhir.skipped(record)` counts the rows left out.

```python
import json
from bodydata.to import fhir
json.dump(fhir.bundle(record), open("record.fhir.json", "w"))
```

**Open mHealth and IEEE 1752.1: data points.** Each type in the schema `schema/mappings.yaml` names for it.
`openmhealth.skipped(record)` counts the rows no schema takes.

```python
import json
from bodydata.to import openmhealth
json.dump(openmhealth.points(record), open("record.omh.json", "w"))
```

The FHIR and Open mHealth exports take `types=[...]` to export only some types. Lab results are only in a download
made with the labs setting on.

## Versions

The Body Data Standard has its own version, `bodydata.SPEC_VERSION`, written into every download's manifest. Minor
versions only add types, so this package reads any `1.x` record. A record in another major version is refused with
a message saying which package release reads it.

## Heart-rate variability

`record.samples("hr.beat_interval")` holds the time between heartbeats, in milliseconds, stamped at the later beat.
An Apple Watch writes the beats of each minute-long HRV reading; intervals never span two readings. Each adapter cuts
them into readings and gives every reading in its library's own input, as a `Window` with `start`, `end`, `source` and
`data`. Install the library with its extra, such as `pip install "bodydata[neurokit2]"`.

```python
import neurokit2 as nk                          # pip install "bodydata[neurokit2]"
from bodydata.to import neurokit2
hrv = [nk.hrv_time(w.data) for w in neurokit2.windows(record)]          # data: {"RRI": ms, "RRI_Time": s}
```

```python
import heartpy as hp                            # pip install "bodydata[heartpy]"
from bodydata.to import heartpy
measures = [hp.process_rr(w.data, measures={}, working_data={})[1] for w in heartpy.windows(record)]
```

```python
from hrvanalysis import get_nn_intervals, get_time_domain_features   # pip install "bodydata[hrvanalysis]"
from bodydata.to import hrvanalysis
features = [get_time_domain_features(get_nn_intervals(w.data)) for w in hrvanalysis.windows(record)]
```

```python
import pyhrv.time_domain as td                 # pip install "bodydata[pyhrv]"
from bodydata.to import pyhrv
sdnn = [td.sdnn(nni=w.data)["sdnn"] for w in pyhrv.windows(record)]
```

```python
from systole.correction import correct_rr      # pip install "bodydata[systole]"
from systole.hrv import time_domain
from bodydata.to import systole
hrv = [time_domain(correct_rr(w.data, verbose=False)[0]) for w in systole.windows(record)]
```

HeartPy keeps one shared `measures` dict unless you pass fresh ones, as above. Apple writes each beat's time to a
hundredth of a second, so an interval can be off by up to 10 ms; that matters little for SDNN and more for RMSSD,
which is built from differences between neighbouring intervals. How closely HRV from a watch's beats agrees with a
chest strap's has not been measured yet.

## Measures: one algorithm, every recording

`bodydata.measures` is the contract an algorithm implements to be run on paired recordings: one function per
measure, so a heart-rate method written once runs on a watch, a ring or an armband, in the selftrials bench, a local
try or the API. An algorithm never reads a recording. It reads a **view**: one device's signals, built from the
recording on your own machine, holding no reference and none of the device's own answers for that measure.

```python
from bodydata import measures, recording

rec = recording.open("recordings/galaxyppg-2025-p02")
view = measures.build_view(rec, "heart-rate", device="galaxy-watch-5")
at = measures.grid_for(rec, {"kind": "windows", "width_s": 8, "step_s": 2})   # what to answer on
measures.write_inputs("in/galaxyppg-2025-p02", view, at)                      # view.npz, view.json, at.csv
```

```sh
python -m bodydata.measures run --in in --out out --measure heart-rate --call my_method:heart_rate --form simple
```

`run` writes `out/<recording>.csv` (`t,value`, one row per grid entry) and `out/missed.json` for recordings the
method's own library raised on. The file imports only numpy, so a container can copy it in whole.

| Measure | Answers on | Each answer | Simple form |
|---|---|---|---|
| `heart-rate` | windows | beats a minute | `heart_rate(ppg, accel, starts, hz, accel_hz, width=8)` |
| `hrv` | windows | RMSSD, ms | `rmssd(beat_t, beat_ms, starts, width)` |
| `sleep-wake` | 30-second epochs | 1 asleep, 0 awake | `sleep_wake(t, x, y, z, epochs)` |
| `sleep-stages` | 30-second epochs | wake, light, deep or rem | `sleep_stages(view, epochs)` |
| `steps` | spans | a whole number, or step times | `count_steps(t, x, y, z)` |
| and 13 more | | | `fn(view, at)` |

`measures.MEASURES` lists every measure with its grid, units, answer rules and the recording kinds it reads. A
view gives each signal as stamped (`view.stamped("ppg")`) and on an even grid at its nominal rate
(`view.even("ppg")`), with gaps over half a second marked; acceleration is always in g.

## Configuration

| Setting | Argument | Environment |
|---|---|---|
| Token | `token=` | `SELFTRIALS_TOKEN` |
| Site | `base_url=` | `SELFTRIALS_URL` (default `https://selftrials.com`) |

A handle is fetched from `<site>/<handle>/data/record.zip`. The token goes only to that address, over https (or
plain http to a private address, such as your own machine), and is never sent on to a redirect.

## Licence

Apache-2.0.
