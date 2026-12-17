# The Body Data Standard, version 1.2.0

Written by `python -m selftrials_core.spec --write` (in `py/core`) from `schema/types.yaml`, `schema/labs.yaml` and `schema/mappings.yaml`. Change those files, never this one: a test fails when this file no longer matches them.

## Versions

This is version 1.2.0. A type is added only in a minor version (1.1.0 adds to 1.0.0) and renamed or removed only in a major one (2.0.0). Labels, notes and mappings to other standards can change in any version. Every value is stored in its type's unit; a vendor's own score carries the vendor's name at the end of its type.

## Shapes

Each row is one of five shapes. Timestamps are UTC; `tz_offset_min` holds the local offset from UTC in minutes when the row was captured.

### sample

A reading taken at one moment, such as a heart rate or a weight.

| Column | Type | Can be empty |
|---|---|---|
| `t` | timestamp_utc |  |
| `tz_offset_min` | int16 |  |
| `type` | string |  |
| `value` | float64 |  |
| `unit` | string |  |
| `source` | string |  |
| `device` | string | yes |

### interval

An amount over a span of time, or the span itself when value is empty, such as a sleep stage or a workout.

| Column | Type | Can be empty |
|---|---|---|
| `start` | timestamp_utc |  |
| `end` | timestamp_utc |  |
| `tz_offset_min` | int16 |  |
| `type` | string |  |
| `value` | float64 | yes |
| `unit` | string |  |
| `source` | string |  |
| `device` | string | yes |
| `attrs` | json | yes |

### daily

One value for a local day; a night belongs to the day you wake up.

| Column | Type | Can be empty |
|---|---|---|
| `date` | date |  |
| `type` | string |  |
| `value` | float64 |  |
| `unit` | string |  |
| `source` | string |  |

### annotation

A tag on a day, or on a moment in it, from a check-in or a log.

| Column | Type | Can be empty |
|---|---|---|
| `date` | date |  |
| `t` | timestamp_utc | yes |
| `tz_offset_min` | int16 | yes |
| `tag` | string |  |
| `value` | string | yes |
| `note` | string | yes |
| `source` | string |  |

### result

A lab value as the lab reported it, with its reference range; a type is a marker in labs.yaml.

| Column | Type | Can be empty |
|---|---|---|
| `date` | date |  |
| `t` | timestamp_utc | yes |
| `tz_offset_min` | int16 | yes |
| `type` | string |  |
| `value` | float64 | yes |
| `text` | string | yes |
| `comparator` | string | yes |
| `unit` | string |  |
| `ref_low` | float64 | yes |
| `ref_high` | float64 | yes |
| `source` | string |  |
| `attrs` | json | yes |

## The download

A zip holding manifest.json and, for each shape with rows, one zstd-compressed Parquet file named after the shape (sample.parquet, interval.parquet, daily.parquet, annotation.parquet, result.parquet). Each file has exactly its shape's columns, in the order above. A shape with no rows has no file, and result.parquet is there only when the owner chose to include lab results.

`manifest.json` holds:

| Key | What it holds |
|---|---|
| `spec_version` | The Body Data Standard version the files follow. A reader refuses a major version it doesn't know. |
| `handle` | The owner's handle on selftrials. |
| `data_version` | The version of the record the files were cut from; each import or sync makes a new one. |
| `exported_at` | When the download was made, in UTC (ISO 8601). |
| `dates_shifted` | True when every date and time was moved by the same number of days before export. |
| `files` | For each shape with a file: {file, rows, types}, where types lists its types (for annotation, its tags). |
| `sources` | Every source with rows in the files. |

## Units

| Unit | Meaning | UCUM |
|---|---|---|
| `bpm` | beats per minute | `/min` |
| `ms` | milliseconds | `ms` |
| `pct` | percent (0-100) | `%` |
| `breaths_min` | breaths per minute | `/min` |
| `degC` | degrees Celsius | `Cel` |
| `kg` | kilograms | `kg` |
| `mmHg` | millimetres of mercury | `mm[Hg]` |
| `mg_dL` | milligrams per decilitre | `mg/dL` |
| `ml_kg_min` | millilitres per kilogram per minute | `mL/kg/min` |
| `s` | seconds | `s` |
| `min` | minutes | `min` |
| `count` | count | `{count}` |
| `kcal` | kilocalories | `kcal` |
| `m` | metres | `m` |
| `score` | unitless score on the vendor's own scale | `{score}` |
| `level` | ordinal level, 0 = none | `{level}` |
| `yes_no` | 1 = yes, 0 = no for the day; a change is counted in days out of 28 | `{yes_no}` |
| `g` | grams | `g` |
| `mg` | milligrams | `mg` |
| `ml` | millilitres | `mL` |
| `g_cm2` | grams per square centimetre | `g/cm2` |
| `steps_min` | steps per minute | `{steps}/min` |
| `met` | metabolic equivalents (1 = resting) | `{MET}` |
| `uS` | microsiemens | `uS` |
| `per_h` | events per hour | `/h` |

## Types

Sensitive types stay private unless their owner opts each one in.

### sample (27)

| Type | Label | Unit | UCUM | Category | |
|---|---|---|---|---|---|
| `hr` | Heart rate | `bpm` | `/min` | heart |  |
| `hrv.rmssd` | HRV (RMSSD) | `ms` | `ms` | heart |  |
| `hrv.sdnn` | HRV (SDNN) | `ms` | `ms` | heart |  |
| `spo2` | Blood oxygen | `pct` | `%` | respiratory |  |
| `resp_rate` | Respiratory rate | `breaths_min` | `/min` | respiratory |  |
| `skin_temp` | Skin temperature | `degC` | `Cel` | body |  |
| `body_temp` | Body temperature | `degC` | `Cel` | body |  |
| `weight` | Weight | `kg` | `kg` | body |  |
| `body_fat` | Body fat | `pct` | `%` | body |  |
| `bp.systolic` | Blood pressure (systolic) | `mmHg` | `mm[Hg]` | heart |  |
| `bp.diastolic` | Blood pressure (diastolic) | `mmHg` | `mm[Hg]` | heart |  |
| `vo2max` | VO2 max | `ml_kg_min` | `mL/kg/min` | fitness |  |
| `glucose` | Glucose | `mg_dL` | `mg/dL` | metabolic | sensitive |
| `basal_body_temp` | Basal body temperature | `degC` | `Cel` | reproductive | sensitive |
| `lean_mass` | Lean mass | `kg` | `kg` | body |  |
| `fat_mass` | Fat mass | `kg` | `kg` | body |  |
| `muscle_mass` | Muscle mass | `kg` | `kg` | body |  |
| `bone_mass` | Bone mass | `kg` | `kg` | body |  |
| `bone_density` | Bone density | `g_cm2` | `g/cm2` | body |  |
| `body_water` | Body water | `pct` | `%` | body |  |
| `visceral_fat.mass` | Visceral fat | `kg` | `kg` | body |  |
| `visceral_fat_level.inbody` | InBody visceral fat level | `score` | `{score}` | score | vendor: inbody |
| `hr.beat_interval` | Beat-to-beat intervals | `ms` | `ms` | beats | sensitive |
| `hr.recovery` | Heart rate recovery | `bpm` | `/min` | heart |  |
| `cadence` | Cadence | `steps_min` | `{steps}/min` | activity |  |
| `met` | Effort in METs | `met` | `{MET}` | activity |  |
| `eda` | Skin conductance (EDA) | `uS` | `uS` | body |  |

### interval (22)

| Type | Label | Unit | UCUM | Category | |
|---|---|---|---|---|---|
| `sleep.session` | Sleep session | `s` | `s` | sleep |  |
| `sleep.stage.awake` | Awake | `s` | `s` | sleep |  |
| `sleep.stage.light` | Light sleep | `s` | `s` | sleep |  |
| `sleep.stage.deep` | Deep sleep | `s` | `s` | sleep |  |
| `sleep.stage.rem` | REM sleep | `s` | `s` | sleep |  |
| `sleep.stage.asleep` | Asleep, stage not given | `s` | `s` | sleep |  |
| `workout` | Workout | `s` | `s` | fitness |  |
| `steps` | Steps | `count` | `{count}` | activity |  |
| `active_energy` | Active energy | `kcal` | `kcal` | activity |  |
| `energy` | Energy burned, resting included | `kcal` | `kcal` | activity |  |
| `distance` | Distance | `m` | `m` | activity |  |
| `mindful` | Mindful minutes | `s` | `s` | mind |  |
| `route` | GPS route | `m` | `m` | location | sensitive |
| `ecg.recording` | ECG recording | `s` | `s` | ecg | sensitive |
| `rhythm.af` | Atrial fibrillation | `s` | `s` | ecg | sensitive |
| `rhythm.normal` | Normal rhythm | `s` | `s` | ecg | sensitive |
| `rhythm.other` | Another rhythm | `s` | `s` | ecg | sensitive |
| `rhythm.unreadable` | Rhythm not readable | `s` | `s` | ecg | sensitive |
| `rhythm.irregular_alert` | Irregular rhythm notification | `s` | `s` | ecg | sensitive |
| `cycle.phase.menstrual` | Menstrual phase | `s` | `s` | reproductive | sensitive |
| `cycle.phase.follicular` | Follicular phase | `s` | `s` | reproductive | sensitive |
| `cycle.phase.luteal` | Luteal phase | `s` | `s` | reproductive | sensitive |

### daily (71)

| Type | Label | Unit | UCUM | Category | |
|---|---|---|---|---|---|
| `steps.total` | Steps | `count` | `{count}` | activity |  |
| `active_energy.total` | Active energy | `kcal` | `kcal` | activity |  |
| `sleep.duration` | Total sleep | `min` | `min` | sleep |  |
| `sleep.stage.deep.duration` | Deep sleep | `min` | `min` | sleep |  |
| `sleep.stage.rem.duration` | REM sleep | `min` | `min` | sleep |  |
| `sleep.stage.light.duration` | Light sleep | `min` | `min` | sleep |  |
| `sleep.latency` | Time to fall asleep | `min` | `min` | sleep |  |
| `sleep.efficiency` | Sleep efficiency | `pct` | `%` | sleep |  |
| `sleep.midpoint` | Sleep midpoint | `min` | `min` | sleep |  |
| `hrv.rmssd.nightly` | Nightly HRV | `ms` | `ms` | heart |  |
| `hr.resting` | Resting heart rate | `bpm` | `/min` | heart |  |
| `hr.lowest.nightly` | Lowest heart rate at night | `bpm` | `/min` | heart |  |
| `rhythm.af_burden` | AF burden | `pct` | `%` | ecg | sensitive |
| `resp_rate.nightly` | Nightly respiratory rate | `breaths_min` | `/min` | respiratory |  |
| `skin_temp.deviation` | Skin temperature deviation | `degC` | `Cel` | body |  |
| `readiness.oura` | Oura readiness | `score` | `{score}` | score | vendor: oura |
| `sleep_score.oura` | Oura sleep score | `score` | `{score}` | score | vendor: oura |
| `activity_score.oura` | Oura activity score | `score` | `{score}` | score | vendor: oura |
| `recovery.whoop` | Whoop recovery | `pct` | `%` | score | vendor: whoop |
| `strain.whoop` | Whoop strain | `score` | `{score}` | score | vendor: whoop |
| `sleep_performance.whoop` | Whoop sleep performance | `pct` | `%` | score | vendor: whoop |
| `body_battery.garmin` | Garmin body battery | `score` | `{score}` | score | vendor: garmin |
| `menstrual.flow` | Menstrual flow | `level` | `{level}` | reproductive | sensitive |
| `mood` | Mood | `level` | `{level}` | mind | sensitive |
| `strength.volume` | Strength volume | `kg` | `kg` | fitness |  |
| `energy.total` | Energy burned | `kcal` | `kcal` | activity |  |
| `active_minutes` | Active minutes | `min` | `min` | activity |  |
| `active_zone_minutes.fitbit` | Fitbit Active Zone Minutes | `min` | `min` | activity | vendor: fitbit |
| `intensity_minutes.garmin` | Garmin intensity minutes | `min` | `min` | activity | vendor: garmin |
| `exercise_minutes.apple` | Apple exercise minutes | `min` | `min` | activity | vendor: apple |
| `sleep.waso` | Awake after first falling asleep | `min` | `min` | sleep |  |
| `sleep.in_bed` | Time in bed | `min` | `min` | sleep |  |
| `ahi` | Breathing pauses an hour (AHI) | `per_h` | `/h` | respiratory |  |
| `odi` | Oxygen dips an hour (ODI) | `per_h` | `/h` | respiratory |  |
| `ovulation.lh_test` | LH test | `level` | `{level}` | reproductive | sensitive |
| `ovulation.day` | Ovulation day | `level` | `{level}` | reproductive | sensitive |
| `nutrition.energy` | Food energy | `kcal` | `kcal` | nutrition |  |
| `nutrition.protein` | Protein | `g` | `g` | nutrition |  |
| `nutrition.carbs` | Carbohydrate | `g` | `g` | nutrition |  |
| `nutrition.fat` | Fat | `g` | `g` | nutrition |  |
| `nutrition.fiber` | Fibre | `g` | `g` | nutrition |  |
| `nutrition.sugar` | Sugar | `g` | `g` | nutrition |  |
| `nutrition.alcohol` | Alcohol | `g` | `g` | nutrition | sensitive |
| `nutrition.sodium` | Sodium | `mg` | `mg` | nutrition |  |
| `nutrition.caffeine` | Caffeine | `mg` | `mg` | nutrition |  |
| `nutrition.water` | Water | `ml` | `mL` | nutrition |  |
| `rating.energy` | Energy | `level` | `{level}` | mind |  |
| `rating.focus` | Focus | `level` | `{level}` | mind |  |
| `rating.soreness` | Soreness | `level` | `{level}` | body |  |
| `rating.stress` | Stress | `level` | `{level}` | mind | sensitive |
| `rating.sleep_quality` | Sleep quality | `level` | `{level}` | sleep |  |
| `rating.bloating` | Bloating | `level` | `{level}` | symptoms | sensitive |
| `rating.heartburn` | Heartburn | `level` | `{level}` | symptoms | sensitive |
| `rating.aches` | Aches | `level` | `{level}` | symptoms | sensitive |
| `rating.itch` | Itchy skin | `level` | `{level}` | symptoms | sensitive |
| `rating.headache_day` | Headache days | `yes_no` | `{yes_no}` | symptoms | sensitive |
| `spo2.nightly` | Nightly blood oxygen | `pct` | `%` | respiratory |  |
| `skin_temp.nightly` | Nightly skin temperature | `degC` | `Cel` | body |  |
| `sleep_score.garmin` | Garmin sleep score | `score` | `{score}` | score | vendor: garmin |
| `sleep_score.polar` | Polar sleep score | `score` | `{score}` | score | vendor: polar |
| `nightly_recharge.polar` | Polar Nightly Recharge | `score` | `{score}` | score | vendor: polar |
| `ans_charge.polar` | Polar ANS charge | `score` | `{score}` | score | vendor: polar |
| `stress.garmin` | Garmin stress | `score` | `{score}` | score | sensitive, vendor: garmin |
| `stress.fitbit` | Fitbit Stress Management Score | `score` | `{score}` | score | sensitive, vendor: fitbit |
| `stress.samsung` | Samsung stress | `score` | `{score}` | score | sensitive, vendor: samsung |
| `stress.whoop` | Whoop stress | `score` | `{score}` | score | sensitive, vendor: whoop |
| `readiness.fitbit` | Fitbit Daily Readiness | `score` | `{score}` | score | vendor: fitbit |
| `energy_score.samsung` | Samsung Energy Score | `score` | `{score}` | score | vendor: samsung |
| `training_readiness.garmin` | Garmin Training Readiness | `score` | `{score}` | score | vendor: garmin |
| `training_load.garmin` | Garmin acute training load | `score` | `{score}` | score | vendor: garmin |
| `training_load.polar` | Polar cardio load | `score` | `{score}` | score | vendor: polar |

### Each maker's window

Where a type alone can't say how a nightly number was worked out, how each maker does it. A row's source names its maker.

| Type | Maker | Window |
|---|---|---|
| `hrv.rmssd.nightly` | oura | The mean of the 5-minute values taken while asleep |
| `hrv.rmssd.nightly` | whoop | During sleep, weighted toward the last slow-wave sleep, by WHOOP's research notes; no formula is published |
| `hrv.rmssd.nightly` | garmin | An overnight value from wrist readings during sleep |
| `hrv.rmssd.nightly` | polar | Over about the first four hours of sleep, as part of Nightly Recharge |
| `hrv.rmssd.nightly` | fitbit | RMSSD over the night's sleep; the window is not stated |
| `hr.resting` | oura | The average of values taken every 10 minutes during the night |
| `hr.resting` | whoop | Taken during sleep, weighted toward slow-wave sleep and later in the night; no formula is published |
| `hr.resting` | garmin | The lowest 30-minute average in 24 hours |
| `hr.resting` | fitbit | Taken while still and well rested; the window is not stated |
| `hr.lowest.nightly` | oura | The lowest of the values taken every 10 minutes during the night |

## Translation table

The nearest equivalent of each type in four other standards, checked against each one's own reference on 2026-12-10. A blank cell has no equivalent; types with none at all are listed after the table.

- **Open mHealth / IEEE 1752.1** (https://github.com/openmhealth/schemas): An Open mHealth schema id (omh:<name>:<version>), or the IEEE 1752.1 schema that replaced a deprecated one (opensource.ieee.org/omh/1752)
- **FHIR Observation (LOINC)** (https://loinc.org): The LOINC code a FHIR Observation carries as its code, with LOINC's long common name; its valueQuantity takes the UCUM code of the type's unit. Checked against LOINC 2.83 on tx.fhir.org
- **Apple HealthKit** (https://developer.apple.com/documentation/healthkit): The identifier's raw string, as Health's export.xml writes it; Swift names it in lower camel case (HKQuantityTypeIdentifierHeartRate is .heartRate)
- **Android Health Connect** (https://developer.android.com/reference/kotlin/androidx/health/connect/client/records/package-summary): A record class in androidx.health.connect.client.records

| Type | Open mHealth / IEEE 1752.1 | FHIR Observation (LOINC) | Apple HealthKit | Android Health Connect |
|---|---|---|---|---|
| `hr` | `omh:heart-rate:3.0` | `8867-4` Heart rate | `HKQuantityTypeIdentifierHeartRate` | `HeartRateRecord` |
| `hrv.rmssd` |  |  | `HKQuantityTypeIdentifierHeartRateVariabilityRMSSD` (New in iOS 27) | `HeartRateVariabilityRmssdRecord` |
| `hrv.sdnn` |  | `112429-6` Heart rate variability SDNN [Time] | `HKQuantityTypeIdentifierHeartRateVariabilitySDNN` |  |
| `spo2` | `omh:oxygen-saturation:3.0` | `59408-5` Oxygen saturation in Arterial blood by Pulse oximetry | `HKQuantityTypeIdentifierOxygenSaturation` (HealthKit stores a fraction from 0 to 1) | `OxygenSaturationRecord` |
| `resp_rate` | `omh:respiratory-rate:3.0` | `9279-1` Respiratory rate | `HKQuantityTypeIdentifierRespiratoryRate` | `RespiratoryRateRecord` |
| `skin_temp` | `omh:body-temperature:4.0`<br>field: `measurement_location`<br>value: `wrist` | `39106-0` Temperature of Skin | `HKQuantityTypeIdentifierAppleSleepingWristTemperature` (Taken during sleep only) |  |
| `body_temp` | `omh:body-temperature:4.0` | `8310-5` Body temperature | `HKQuantityTypeIdentifierBodyTemperature` | `BodyTemperatureRecord` |
| `weight` | `omh:body-weight:3.0` | `29463-7` Body weight | `HKQuantityTypeIdentifierBodyMass` | `WeightRecord` |
| `body_fat` | `omh:body-fat-percentage:2.0` | `41982-0` Percentage of body fat Measured | `HKQuantityTypeIdentifierBodyFatPercentage` (HealthKit stores a fraction from 0 to 1) | `BodyFatRecord` |
| `bp.systolic` | `omh:blood-pressure:4.0`<br>field: `systolic_blood_pressure` | `8480-6` Systolic blood pressure | `HKQuantityTypeIdentifierBloodPressureSystolic` | `BloodPressureRecord`<br>field: `systolic` |
| `bp.diastolic` | `omh:blood-pressure:4.0`<br>field: `diastolic_blood_pressure` | `8462-4` Diastolic blood pressure | `HKQuantityTypeIdentifierBloodPressureDiastolic` | `BloodPressureRecord`<br>field: `diastolic` |
| `vo2max` |  | `94122-9` Oxygen consumption (VO2)/Body weight [Volume Rate Content] --peak during exercise (Watches estimate it rather than measure a peak) | `HKQuantityTypeIdentifierVO2Max` | `Vo2MaxRecord` |
| `glucose` | `omh:blood-glucose:4.0` | `99504-3` Glucose [Mass/volume] in Interstitial fluid (A continuous monitor reads interstitial fluid; a fingerstick reading is 2339-0, Glucose [Mass/volume] in Blood) | `HKQuantityTypeIdentifierBloodGlucose` | `BloodGlucoseRecord` |
| `basal_body_temp` | `omh:body-temperature:4.0`<br>field: `temporal_relationship_to_sleep`<br>value: `on waking` | `8310-5` Body temperature (LOINC has no code for a basal temperature; this one is taken on waking) | `HKQuantityTypeIdentifierBasalBodyTemperature` | `BasalBodyTemperatureRecord` |
| `lean_mass` |  | `91557-9` Lean body weight | `HKQuantityTypeIdentifierLeanBodyMass` | `LeanBodyMassRecord` |
| `fat_mass` |  | `73708-0` Body fat [Mass] Calculated |  |  |
| `muscle_mass` |  | `73964-9` Body muscle mass Calculated |  |  |
| `bone_mass` |  | `101685-6` Body bone mass |  | `BoneMassRecord` |
| `bone_density` |  | `46383-6` DXA Bone [Mass/Area] Bone density |  |  |
| `body_water` |  | `101684-9` Percentage of body water |  |  |
| `hr.beat_interval` | `omh:rr-interval:2.0`<br>field: `rr_interval` | `8637-1` R-R interval by EKG (A watch times beats by light at the wrist, not by EKG) | `HKDataTypeIdentifierHeartbeatSeries` (Health's export.xml writes the beats as InstantaneousBeatsPerMinute inside each HKQuantityTypeIdentifierHeartRateVariabilitySDNN record) |  |
| `sleep.session` | [IEEE sleep-episode](https://w3id.org/ieee/ieee-1752-schema/sleep-episode.json) | `93832-4` Sleep duration | `HKCategoryTypeIdentifierSleepAnalysis` | `SleepSessionRecord` |
| `sleep.stage.awake` | [IEEE sleep-stage-summary](https://w3id.org/ieee/ieee-1752-schema/sleep-stage-summary.json)<br>field: `sleep_stage_episodes`<br>value: `Awake` |  | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAwake` | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_AWAKE` |
| `sleep.stage.light` | [IEEE sleep-stage-summary](https://w3id.org/ieee/ieee-1752-schema/sleep-stage-summary.json)<br>field: `sleep_stage_episodes`<br>value: `Light_sleep` | `93830-8` Light sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepCore` (Apple calls light sleep core) | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_LIGHT` |
| `sleep.stage.deep` | [IEEE sleep-stage-summary](https://w3id.org/ieee/ieee-1752-schema/sleep-stage-summary.json)<br>field: `sleep_stage_episodes`<br>value: `Deep_sleep` | `93831-6` Deep sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepDeep` | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_DEEP` |
| `sleep.stage.rem` | [IEEE sleep-stage-summary](https://w3id.org/ieee/ieee-1752-schema/sleep-stage-summary.json)<br>field: `sleep_stage_episodes`<br>value: `REM_sleep` | `93829-0` REM sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepREM` | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_REM` |
| `workout` | [IEEE physical-activity](https://w3id.org/ieee/ieee-1752-schema/physical-activity.json) | `55411-3` Exercise duration | `HKWorkoutTypeIdentifier` | `ExerciseSessionRecord` |
| `steps` | [IEEE physical-activity](https://w3id.org/ieee/ieee-1752-schema/physical-activity.json)<br>field: `base_movement_quantity`<br>value: `steps` | `55423-8` Number of steps in unspecified time Pedometer | `HKQuantityTypeIdentifierStepCount` | `StepsRecord` |
| `active_energy` | `omh:calories-burned:3.0` | `41981-2` Calories burned | `HKQuantityTypeIdentifierActiveEnergyBurned` | `ActiveCaloriesBurnedRecord` |
| `distance` | [IEEE physical-activity](https://w3id.org/ieee/ieee-1752-schema/physical-activity.json)<br>field: `distance` | `112427-0` Distance walking or running | `HKQuantityTypeIdentifierDistanceWalkingRunning` (Apple keeps cycling and swimming distance apart) | `DistanceRecord` |
| `mindful` |  |  | `HKCategoryTypeIdentifierMindfulSession` | `MindfulnessSessionRecord` |
| `route` | `omh:geoposition:2.0` (One data point per position) |  | `HKWorkoutRouteTypeIdentifier` | `ExerciseSessionRecord`<br>field: `exerciseRouteResult` |
| `ecg.recording` |  | `11524-6` EKG study (The value here is the recording's length; the waveform is not kept) | `HKElectrocardiogramType` (A sample type rather than an identifier string: HKObjectType.electrocardiogramType()) |  |
| `steps.total` | [IEEE physical-activity](https://w3id.org/ieee/ieee-1752-schema/physical-activity.json)<br>field: `base_movement_quantity`<br>value: `steps` (Summed over the day) | `41950-7` Number of steps in 24 hour Measured | `HKQuantityTypeIdentifierStepCount` (Summed over the day) | `StepsRecord` (The COUNT_TOTAL aggregate over the day) |
| `active_energy.total` | `omh:calories-burned:3.0` | `41981-2` Calories burned | `HKQuantityTypeIdentifierActiveEnergyBurned` (Summed over the day) | `ActiveCaloriesBurnedRecord` (The ACTIVE_CALORIES_TOTAL aggregate over the day) |
| `sleep.duration` | [IEEE total-sleep-time](https://w3id.org/ieee/ieee-1752-schema/total-sleep-time.json) | `93832-4` Sleep duration | `HKCategoryTypeIdentifierSleepAnalysis` (The asleep stages summed over the night) | `SleepSessionRecord` (The SLEEP_DURATION_TOTAL aggregate over the night) |
| `sleep.stage.deep.duration` | [IEEE deep-sleep](https://w3id.org/ieee/ieee-1752-schema/deep-sleep.json) | `93831-6` Deep sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepDeep` (Summed over the night) | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_DEEP` (Summed over the night) |
| `sleep.stage.rem.duration` | [IEEE sleep-episode](https://w3id.org/ieee/ieee-1752-schema/sleep-episode.json)<br>field: `rem_sleep_duration` | `93829-0` REM sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepREM` (Summed over the night) | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_REM` (Summed over the night) |
| `sleep.stage.light.duration` | [IEEE light-sleep](https://w3id.org/ieee/ieee-1752-schema/light-sleep.json) | `93830-8` Light sleep duration | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepCore` (Summed over the night) | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_LIGHT` (Summed over the night) |
| `sleep.latency` | [IEEE sleep-onset-latency](https://w3id.org/ieee/ieee-1752-schema/sleep-onset-latency.json) |  |  |  |
| `sleep.efficiency` | [IEEE sleep-episode](https://w3id.org/ieee/ieee-1752-schema/sleep-episode.json)<br>field: `sleep_efficiency_percentage` |  |  |  |
| `hrv.rmssd.nightly` |  |  | `HKQuantityTypeIdentifierHeartRateVariabilityRMSSD` (New in iOS 27; readings taken in the night) | `HeartRateVariabilityRmssdRecord` (Readings taken in the night) |
| `hr.resting` | `omh:heart-rate:3.0`<br>field: `temporal_relationship_to_physical_activity`<br>value: `at rest` | `40443-4` Heart rate --resting | `HKQuantityTypeIdentifierRestingHeartRate` | `RestingHeartRateRecord` |
| `resp_rate.nightly` | `omh:respiratory-rate:3.0` | `9279-1` Respiratory rate | `HKQuantityTypeIdentifierRespiratoryRate` (Readings taken in the night) | `RespiratoryRateRecord` (Readings taken in the night) |
| `skin_temp.deviation` |  |  |  | `SkinTemperatureRecord`<br>field: `deltas` |
| `menstrual.flow` |  |  | `HKCategoryTypeIdentifierMenstrualFlow` (Its categories map to levels 0 to 3) | `MenstruationFlowRecord` (Its FLOW_ constants map to levels 1 to 3) |
| `mood` |  |  | `HKDataTypeIdentifierStateOfMind` (A valence from -1 to 1 rather than a level) |  |
| `nutrition.energy` |  | `75302-0` Calorie intake 24 hour | `HKQuantityTypeIdentifierDietaryEnergyConsumed` | `NutritionRecord`<br>field: `energy` |
| `nutrition.protein` |  | `9085-2` Protein intake 24 hour | `HKQuantityTypeIdentifierDietaryProtein` | `NutritionRecord`<br>field: `protein` |
| `nutrition.carbs` |  | `9065-4` Carbohydrate intake 24 hour | `HKQuantityTypeIdentifierDietaryCarbohydrates` | `NutritionRecord`<br>field: `totalCarbohydrate` |
| `nutrition.fat` |  | `9072-0` Fat intake 24 hour | `HKQuantityTypeIdentifierDietaryFatTotal` | `NutritionRecord`<br>field: `totalFat` |
| `nutrition.fiber` |  | `81133-1` Fiber intake 24 hour Estimated | `HKQuantityTypeIdentifierDietaryFiber` | `NutritionRecord`<br>field: `dietaryFiber` |
| `nutrition.sugar` |  |  | `HKQuantityTypeIdentifierDietarySugar` | `NutritionRecord`<br>field: `sugar` |
| `nutrition.sodium` |  | `81011-9` Sodium intake 24 hour Estimated | `HKQuantityTypeIdentifierDietarySodium` | `NutritionRecord`<br>field: `sodium` |
| `nutrition.caffeine` |  | `80489-8` Caffeine intake 24 hour Estimated | `HKQuantityTypeIdentifierDietaryCaffeine` | `NutritionRecord`<br>field: `caffeine` |
| `nutrition.water` |  | `8990-4` Fluid intake 24 hour (Every drink counts as fluid, not only water) | `HKQuantityTypeIdentifierDietaryWater` | `HydrationRecord` |
| `rating.bloating` |  |  | `HKCategoryTypeIdentifierBloating` (Apple's severity runs not present, mild, moderate, severe) |  |
| `rating.heartburn` |  |  | `HKCategoryTypeIdentifierHeartburn` (Apple's severity runs not present, mild, moderate, severe) |  |
| `rating.aches` |  |  | `HKCategoryTypeIdentifierGeneralizedBodyAche` (Apple's severity runs not present, mild, moderate, severe) |  |
| `rating.headache_day` |  |  | `HKCategoryTypeIdentifierHeadache` (A day is yes when it has a headache sample above not present) |  |
| `spo2.nightly` | `omh:oxygen-saturation:3.0` | `59408-5` Oxygen saturation in Arterial blood by Pulse oximetry | `HKQuantityTypeIdentifierOxygenSaturation` (A fraction from 0 to 1; readings taken in the night) | `OxygenSaturationRecord` (Readings taken in the night) |
| `skin_temp.nightly` | `omh:body-temperature:4.0`<br>field: `temporal_relationship_to_sleep`<br>value: `during sleep` | `39106-0` Temperature of Skin | `HKQuantityTypeIdentifierAppleSleepingWristTemperature` |  |
| `hr.recovery` |  |  | `HKQuantityTypeIdentifierHeartRateRecoveryOneMinute` |  |
| `cadence` |  |  |  | `StepsCadenceRecord` |
| `met` |  |  | `HKQuantityTypeIdentifierPhysicalEffort` (Apple's unit, kcal per kg per hour, is one MET) |  |
| `eda` |  |  | `HKQuantityTypeIdentifierElectrodermalActivity` (HealthKit stores siemens) |  |
| `sleep.stage.asleep` |  |  | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisAsleepUnspecified` | `SleepSessionRecord`<br>field: `stages`<br>value: `STAGE_TYPE_SLEEPING` |
| `energy` |  |  |  | `TotalCaloriesBurnedRecord` |
| `rhythm.af` |  |  | `HKElectrocardiogramType`<br>field: `classification`<br>value: `atrialFibrillation` (One call for a 30-second recording) |  |
| `rhythm.normal` |  |  | `HKElectrocardiogramType`<br>field: `classification`<br>value: `sinusRhythm` (One call for a 30-second recording) |  |
| `rhythm.unreadable` |  |  | `HKElectrocardiogramType`<br>field: `classification`<br>value: `inconclusivePoorReading` (One call for a 30-second recording) |  |
| `rhythm.irregular_alert` |  |  | `HKCategoryTypeIdentifierIrregularHeartRhythmEvent` |  |
| `rhythm.af_burden` |  |  | `HKQuantityTypeIdentifierAtrialFibrillationBurden` (Weekly) |  |
| `energy.total` |  |  |  | `TotalCaloriesBurnedRecord` (The ENERGY_TOTAL aggregate over the day) |
| `exercise_minutes.apple` |  |  | `HKQuantityTypeIdentifierAppleExerciseTime` (Summed over the day) |  |
| `sleep.waso` | [IEEE sleep-episode](https://w3id.org/ieee/ieee-1752-schema/sleep-episode.json)<br>field: `wake_after_sleep_onset` |  |  |  |
| `sleep.in_bed` | [IEEE time-in-bed](https://w3id.org/ieee/ieee-1752-schema/time-in-bed.json) |  | `HKCategoryTypeIdentifierSleepAnalysis`<br>value: `HKCategoryValueSleepAnalysisInBed` (Summed over the night) |  |
| `ahi` |  | `69990-0` Apnea hypopnea index 24 hour (A night's index counts over the hours asleep) |  |  |
| `odi` |  | `90567-9` Oxygen desaturation index |  |  |
| `ovulation.lh_test` |  |  | `HKCategoryTypeIdentifierOvulationTestResult` (Negative, estrogen surge and LH surge map to levels 0, 1 and 2) | `OvulationTestRecord` (RESULT_NEGATIVE, RESULT_HIGH and RESULT_POSITIVE map to levels 0, 1 and 2) |

### No equivalent

- `visceral_fat.mass`: No standard records visceral fat as a mass; LOINC's visceral fat code is an area on a scan
- `visceral_fat_level.inbody`: InBody's own level on its own scale, which no standard carries
- `sleep.midpoint`: A selftrials measure, minutes after local midnight, that no standard defines
- `readiness.oura`: Oura's own score on its own scale, which no standard carries
- `sleep_score.oura`: Oura's own score on its own scale, which no standard carries
- `activity_score.oura`: Oura's own score on its own scale, which no standard carries
- `recovery.whoop`: WHOOP's own score on its own scale, which no standard carries
- `strain.whoop`: WHOOP's own score on its own scale, which no standard carries
- `sleep_performance.whoop`: WHOOP's own score on its own scale, which no standard carries
- `body_battery.garmin`: Garmin's own score on its own scale, which no standard carries
- `strength.volume`: Weight times repetitions summed over a day, which no standard defines
- `nutrition.alcohol`: HealthKit counts drinks rather than grams, and LOINC's daily alcohol code covers spirits only
- `rating.energy`: A 1 to 5 rating from the selftrials check-in, which no standard defines
- `rating.focus`: A 1 to 5 rating from the selftrials check-in, which no standard defines
- `rating.soreness`: A 1 to 5 rating from the selftrials check-in, which no standard defines
- `rating.stress`: A 1 to 5 rating from the selftrials check-in, which no standard defines
- `rating.sleep_quality`: A 1 to 5 rating from the selftrials check-in, which no standard defines
- `rating.itch`: A 1 to 5 rating from the selftrials check-in; Apple has symptoms for dry skin but none for itching
- `sleep_score.garmin`: Garmin's own score on its own scale, which no standard carries
- `sleep_score.polar`: Polar's own score on its own scale, which no standard carries
- `nightly_recharge.polar`: Polar's own score on its own scale, which no standard carries
- `ans_charge.polar`: Polar's own score on its own scale, which no standard carries
- `rhythm.other`: A rhythm that is neither normal nor AF; Apple's calls fold it into inconclusive or unrecognized
- `cycle.phase.menstrual`: A maker's own call of the cycle's phase, which no standard carries
- `cycle.phase.follicular`: A maker's own call of the cycle's phase, which no standard carries
- `cycle.phase.luteal`: A maker's own call of the cycle's phase, which no standard carries
- `hr.lowest.nightly`: Each maker's lowest heart rate of the night by its own window, which no standard defines
- `active_minutes`: Minutes at 3 METs or more; every standard that counts active minutes counts them by its maker's own rule
- `active_zone_minutes.fitbit`: Fitbit's own count by its own heart-rate zones, which no standard carries
- `intensity_minutes.garmin`: Garmin's own count by its own rule, which no standard carries
- `ovulation.day`: An estimated day; HealthKit and Health Connect keep test results, not the day itself
- `stress.garmin`: Garmin's own score on its own scale, which no standard carries
- `stress.fitbit`: Fitbit's own score on its own scale, which no standard carries
- `stress.samsung`: Samsung's own score on its own scale, which no standard carries
- `stress.whoop`: WHOOP's own score on its own scale, which no standard carries
- `readiness.fitbit`: Fitbit's own score on its own scale, which no standard carries
- `energy_score.samsung`: Samsung's own score on its own scale, which no standard carries
- `training_readiness.garmin`: Garmin's own score on its own scale, which no standard carries
- `training_load.garmin`: Garmin's own load on its own scale, which no standard carries
- `training_load.polar`: Polar's own load on its own scale, which no standard carries

## Lab markers (187)

A `result` row's type is one of these markers, or `lab.loinc.<code>` / `lab.other` for a result no marker matches, which keeps the unit the lab printed. Each marker's LOINC codes (the FHIR Observation code) come from `schema/labs.yaml`; a value in another unit is converted with the factor listed there.

| Marker | Label | Unit | UCUM | LOINC |
|---|---|---|---|---|
| `lab.cholesterol_total` | Total cholesterol | `mg_dL` | `mg/dL` | `2093-3`, `14647-2` |
| `lab.ldl_c` | LDL cholesterol | `mg_dL` | `mg/dL` | `13457-7`, `18262-6`, `2089-1`, `96259-7`, `22748-8`, `39469-2`, `69419-0`, `96258-9` |
| `lab.hdl_c` | HDL cholesterol | `mg_dL` | `mg/dL` | `2085-9`, `14646-4` |
| `lab.triglycerides` | Triglycerides | `mg_dL` | `mg/dL` | `2571-8`, `14927-8`, `3048-6`, `1644-4`, `47210-0`, `30524-3`, `12951-0` |
| `lab.non_hdl_c` | Non-HDL cholesterol | `mg_dL` | `mg/dL` | `43396-1`, `70204-3` |
| `lab.vldl_c` | VLDL cholesterol | `mg_dL` | `mg/dL` | `13458-5`, `2091-7`, `25371-6`, `66126-4` |
| `lab.chol_hdl_ratio` | Cholesterol to HDL ratio | `ratio` | `{ratio}` | `9830-1`, `32309-7` |
| `lab.ldl_hdl_ratio` | LDL to HDL ratio | `ratio` | `{ratio}` | `11054-4`, `44915-7` |
| `lab.tg_hdl_ratio` | Triglyceride to HDL ratio | `ratio` | `{ratio}` | `44733-4` |
| `lab.apob` | Apolipoprotein B | `mg_dL` | `mg/dL` | `1884-6`, `1871-3` |
| `lab.apoa1` | Apolipoprotein A1 | `mg_dL` | `mg/dL` | `1869-7` |
| `lab.apob_apoa1_ratio` | ApoB to ApoA1 ratio | `ratio` | `{ratio}` | `1874-7` |
| `lab.lpa` | Lipoprotein(a), molar | `nmol_L` | `nmol/L` | `43583-4` |
| `lab.lpa_mass` | Lipoprotein(a), by mass | `mg_dL` | `mg/dL` | `10835-7` |
| `lab.ldl_p` | LDL particle number | `nmol_L` | `nmol/L` | `54434-6` |
| `lab.small_ldl_p` | Small LDL particles | `nmol_L` | `nmol/L` | `43727-7` |
| `lab.medium_ldl_p` | Medium LDL particles | `nmol_L` | `nmol/L` | `96735-6` |
| `lab.ldl_size` | LDL particle size | `nm` | `nm` | `17782-4` |
| `lab.glucose` | Glucose | `mg_dL` | `mg/dL` | `2345-7`, `2339-0`, `1558-6`, `14749-6`, `15074-8`, `14771-0`, `41653-7` |
| `lab.bun` | Blood urea nitrogen | `mg_dL` | `mg/dL` | `3094-0`, `6299-2`, `22664-7` |
| `lab.creatinine` | Creatinine | `mg_dL` | `mg/dL` | `2160-0`, `38483-4`, `14682-9`, `77140-2` |
| `lab.egfr` | eGFR (creatinine) | `mL_min_1_73m2` | `mL/min/{1.73_m2}` | `98979-8`, `62238-1`, `33914-3`, `48642-3`, `48643-1`, `77147-7`, `88293-6`, `88294-4`, `69405-9`, `50044-7`, `70969-1` |
| `lab.egfr_cystatin_c` | eGFR (cystatin C) | `mL_min_1_73m2` | `mL/min/{1.73_m2}` | `50210-4`, `98980-6`, `94677-2` |
| `lab.bun_creatinine_ratio` | BUN to creatinine ratio | `ratio` | `{ratio}` | `3097-3`, `44734-2` |
| `lab.sodium` | Sodium | `mmol_L` | `mmol/L` | `2951-2`, `2947-0` |
| `lab.potassium` | Potassium | `mmol_L` | `mmol/L` | `2823-3`, `6298-4` |
| `lab.chloride` | Chloride | `mmol_L` | `mmol/L` | `2075-0`, `2069-3` |
| `lab.co2` | Carbon dioxide (bicarbonate) | `mmol_L` | `mmol/L` | `2028-9`, `1963-8`, `20565-8` |
| `lab.anion_gap` | Anion gap | `mmol_L` | `mmol/L` | `33037-3`, `10466-1`, `1863-0`, `41276-7` |
| `lab.calcium` | Calcium | `mg_dL` | `mg/dL` | `17861-6`, `2000-8`, `49765-1` |
| `lab.calcium_ionized` | Ionized calcium | `mg_dL` | `mg/dL` | `17863-2`, `1995-0`, `1994-3`, `38230-9` |
| `lab.protein_total` | Total protein | `g_dL` | `g/dL` | `2885-2` |
| `lab.albumin` | Albumin | `g_dL` | `g/dL` | `1751-7`, `61151-7`, `61152-5` |
| `lab.globulin` | Globulin | `g_dL` | `g/dL` | `10834-0`, `2336-6`, `13536-8` |
| `lab.ag_ratio` | Albumin to globulin ratio | `ratio` | `{ratio}` | `1759-0` |
| `lab.magnesium` | Magnesium | `mg_dL` | `mg/dL` | `19123-9`, `2601-3` |
| `lab.magnesium_rbc` | Magnesium, red blood cells | `mg_dL` | `mg/dL` | `26746-8`, `2597-3` |
| `lab.phosphorus` | Phosphorus | `mg_dL` | `mg/dL` | `2777-1`, `14879-1` |
| `lab.uric_acid` | Uric acid | `mg_dL` | `mg/dL` | `3084-1`, `14933-6` |
| `lab.cystatin_c` | Cystatin C | `mg_L` | `mg/L` | `33863-2` |
| `lab.bilirubin_total` | Total bilirubin | `mg_dL` | `mg/dL` | `1975-2`, `14631-6` |
| `lab.bilirubin_direct` | Direct bilirubin | `mg_dL` | `mg/dL` | `1968-7`, `14629-0`, `15152-2`, `29760-6` |
| `lab.bilirubin_indirect` | Indirect bilirubin | `mg_dL` | `mg/dL` | `1971-1`, `14630-8` |
| `lab.alp` | Alkaline phosphatase | `U_L` | `U/L` | `6768-6`, `77141-0` |
| `lab.ast` | AST | `U_L` | `U/L` | `1920-8`, `30239-8`, `88112-8` |
| `lab.alt` | ALT | `U_L` | `U/L` | `1742-6`, `1743-4`, `1744-2`, `77144-4` |
| `lab.ggt` | GGT | `U_L` | `U/L` | `2324-2` |
| `lab.ldh` | LDH | `U_L` | `U/L` | `2532-0`, `14804-9`, `14805-6` |
| `lab.ck` | Creatine kinase | `U_L` | `U/L` | `2157-6` |
| `lab.amylase` | Amylase | `U_L` | `U/L` | `1798-8` |
| `lab.lipase` | Lipase | `U_L` | `U/L` | `3040-3` |
| `lab.wbc` | White blood cells | `x10e3_uL` | `10*3/uL` | `6690-2`, `26464-8`, `804-5` |
| `lab.rbc` | Red blood cells | `x10e6_uL` | `10*6/uL` | `789-8`, `26453-1` |
| `lab.hemoglobin` | Hemoglobin | `g_dL` | `g/dL` | `718-7`, `20509-6`, `59260-0` |
| `lab.hematocrit` | Hematocrit | `pct` | `%` | `4544-3`, `20570-8`, `71833-8` |
| `lab.mcv` | MCV | `fL` | `fL` | `787-2`, `30428-7` |
| `lab.mch` | MCH | `pg` | `pg` | `785-6`, `28539-5` |
| `lab.mchc` | MCHC | `g_dL` | `g/dL` | `786-4`, `28540-3` |
| `lab.rdw` | RDW | `pct` | `%` | `788-0`, `30385-9` |
| `lab.platelets` | Platelets | `x10e3_uL` | `10*3/uL` | `777-3`, `26515-7` |
| `lab.mpv` | Mean platelet volume | `fL` | `fL` | `32623-1`, `28542-9` |
| `lab.neutrophils_abs` | Neutrophils (count) | `x10e3_uL` | `10*3/uL` | `751-8`, `26499-4`, `753-4` |
| `lab.neutrophils_pct` | Neutrophils (percent) | `pct` | `%` | `770-8`, `26511-6`, `23761-0` |
| `lab.lymphocytes_abs` | Lymphocytes (count) | `x10e3_uL` | `10*3/uL` | `731-0`, `26474-7`, `732-8` |
| `lab.lymphocytes_pct` | Lymphocytes (percent) | `pct` | `%` | `736-9`, `26478-8`, `737-7` |
| `lab.monocytes_abs` | Monocytes (count) | `x10e3_uL` | `10*3/uL` | `742-7`, `26484-6`, `743-5` |
| `lab.monocytes_pct` | Monocytes (percent) | `pct` | `%` | `5905-5`, `26485-3`, `744-3` |
| `lab.eosinophils_abs` | Eosinophils (count) | `x10e3_uL` | `10*3/uL` | `711-2`, `26449-9`, `712-0` |
| `lab.eosinophils_pct` | Eosinophils (percent) | `pct` | `%` | `713-8`, `26450-7`, `714-6` |
| `lab.basophils_abs` | Basophils (count) | `x10e3_uL` | `10*3/uL` | `704-7`, `26444-0`, `705-4` |
| `lab.basophils_pct` | Basophils (percent) | `pct` | `%` | `706-2`, `30180-4`, `707-0` |
| `lab.immature_granulocytes_abs` | Immature granulocytes (count) | `x10e3_uL` | `10*3/uL` | `53115-2`, `51584-1` |
| `lab.immature_granulocytes_pct` | Immature granulocytes (percent) | `pct` | `%` | `71695-1`, `38518-7` |
| `lab.hba1c` | HbA1c | `pct` | `%` | `4548-4`, `17856-6`, `4549-2`, `17855-8` |
| `lab.eag` | Estimated average glucose | `mg_dL` | `mg/dL` | `27353-2`, `53553-4` |
| `lab.insulin` | Insulin | `uIU_mL` | `u[IU]/mL` | `20448-7`, `14796-7` |
| `lab.c_peptide` | C-peptide | `ng_mL` | `ng/mL` | `1986-9`, `14633-2` |
| `lab.fructosamine` | Fructosamine | `umol_L` | `umol/L` | `15069-8` |
| `lab.tsh` | TSH | `mIU_L` | `m[IU]/L` | `3016-3`, `11580-8` |
| `lab.free_t4` | Free T4 | `ng_dL` | `ng/dL` | `3024-7`, `14920-3` |
| `lab.free_t3` | Free T3 | `pg_mL` | `pg/mL` | `3051-0`, `14928-6` |
| `lab.t4_total` | Total T4 | `ug_dL` | `ug/dL` | `3026-2`, `14921-1` |
| `lab.t3_total` | Total T3 | `ng_dL` | `ng/dL` | `3053-6`, `14930-2` |
| `lab.reverse_t3` | Reverse T3 | `ng_dL` | `ng/dL` | `3052-8`, `14929-4` |
| `lab.t3_uptake` | T3 uptake | `pct` | `%` | `3050-2` |
| `lab.tpo_ab` | Thyroid peroxidase antibodies | `IU_mL` | `[IU]/mL` | `8099-4`, `56477-3`, `5382-7` |
| `lab.tg_ab` | Thyroglobulin antibodies | `IU_mL` | `[IU]/mL` | `8098-6`, `56536-6`, `5380-1` |
| `lab.iron` | Iron | `ug_dL` | `ug/dL` | `2498-4`, `14798-3` |
| `lab.tibc` | Total iron-binding capacity | `ug_dL` | `ug/dL` | `2500-7`, `14800-7` |
| `lab.uibc` | Unsaturated iron-binding capacity | `ug_dL` | `ug/dL` | `2501-5`, `22753-8` |
| `lab.transferrin_saturation` | Transferrin saturation | `pct` | `%` | `2502-3`, `14801-5` |
| `lab.ferritin` | Ferritin | `ng_mL` | `ng/mL` | `2276-4`, `20567-4`, `24373-3` |
| `lab.transferrin` | Transferrin | `mg_dL` | `mg/dL` | `3034-6` |
| `lab.vitamin_b12` | Vitamin B12 | `pg_mL` | `pg/mL` | `2132-9`, `14685-2` |
| `lab.folate` | Folate | `ng_mL` | `ng/mL` | `2284-8`, `14732-2` |
| `lab.folate_rbc` | Folate, red blood cells | `ng_mL` | `ng/mL` | `2283-0`, `14731-4` |
| `lab.vitamin_d_25oh` | Vitamin D (25-hydroxy) | `ng_mL` | `ng/mL` | `62292-8`, `83070-3`, `68438-1`, `83071-1` |
| `lab.vitamin_d3_25oh` | Vitamin D3 (25-hydroxy) | `ng_mL` | `ng/mL` | `1989-3`, `14635-7` |
| `lab.vitamin_d2_25oh` | Vitamin D2 (25-hydroxy) | `ng_mL` | `ng/mL` | `49054-0`, `46269-7` |
| `lab.vitamin_d_125` | Vitamin D (1,25-dihydroxy) | `pg_mL` | `pg/mL` | `1649-3`, `14566-4` |
| `lab.mma` | Methylmalonic acid | `nmol_L` | `nmol/L` | `13964-2` |
| `lab.homocysteine` | Homocysteine | `umol_L` | `umol/L` | `13965-9` |
| `lab.zinc` | Zinc | `ug_dL` | `ug/dL` | `5763-8` |
| `lab.copper` | Copper | `ug_dL` | `ug/dL` | `5631-7` |
| `lab.selenium` | Selenium | `ug_L` | `ug/L` | `5724-0`, `25521-6` |
| `lab.vitamin_a` | Vitamin A | `ug_dL` | `ug/dL` | `2923-1`, `14905-4` |
| `lab.vitamin_e` | Vitamin E | `mg_L` | `mg/L` | `1823-4`, `14590-4` |
| `lab.vitamin_b6` | Vitamin B6 | `ug_L` | `ug/L` | `30552-4`, `62236-5` |
| `lab.vitamin_c` | Vitamin C | `mg_dL` | `mg/dL` | `1903-4`, `14622-5` |
| `lab.omega3_index` | Omega-3 index | `pct` | `%` | `88998-0` |
| `lab.omega3_total` | Omega-3 total | `pct` | `%` | `90911-9` |
| `lab.omega6_omega3_ratio` | Omega-6 to omega-3 ratio | `ratio` | `{ratio}` | `90910-1` |
| `lab.aa_epa_ratio` | Arachidonic acid to EPA ratio | `ratio` | `{ratio}` | `90909-3` |
| `lab.hs_crp` | hs-CRP | `mg_L` | `mg/L` | `30522-7`, `71426-1` |
| `lab.crp` | C-reactive protein | `mg_L` | `mg/L` | `1988-5`, `105126-7` |
| `lab.esr` | Sedimentation rate | `mm_h` | `mm/h` | `4537-7`, `30341-2` |
| `lab.fibrinogen` | Fibrinogen | `mg_dL` | `mg/dL` | `3255-7` |
| `lab.ana` | Antinuclear antibodies | `text` |  | `8061-4` |
| `lab.rheumatoid_factor` | Rheumatoid factor | `IU_mL` | `[IU]/mL` | `11572-5` |
| `lab.ccp_ab` | Cyclic citrullinated peptide antibodies | `U_mL` | `U/mL` | `32218-0`, `53027-9` |
| `lab.ttg_iga` | Tissue transglutaminase IgA | `U_mL` | `U/mL` | `31017-7` |
| `lab.iga` | Immunoglobulin A | `mg_dL` | `mg/dL` | `2458-8` |
| `lab.ige` | Immunoglobulin E | `IU_mL` | `[IU]/mL` | `19113-0` |
| `lab.testosterone_total` | Total testosterone | `ng_dL` | `ng/dL` | `2986-8`, `14913-8`, `105121-8`, `83115-6` |
| `lab.testosterone_free` | Free testosterone | `pg_mL` | `pg/mL` | `2991-8`, `14914-6`, `103227-5`, `96559-0`, `49042-5` |
| `lab.testosterone_bioavailable` | Bioavailable testosterone | `ng_dL` | `ng/dL` | `2990-0`, `41018-3` |
| `lab.shbg` | Sex hormone-binding globulin | `nmol_L` | `nmol/L` | `13967-5` |
| `lab.dhea_s` | DHEA-S | `ug_dL` | `ug/dL` | `2191-5`, `14688-6`, `107494-7` |
| `lab.dht` | Dihydrotestosterone | `ng_dL` | `ng/dL` | `1848-1`, `15057-3` |
| `lab.cortisol` | Cortisol | `ug_dL` | `ug/dL` | `2143-6`, `14675-3`, `83088-5`, `9813-7` |
| `lab.estradiol` | Estradiol | `pg_mL` | `pg/mL` | `2243-4`, `14715-7`, `35384-7` |
| `lab.progesterone` | Progesterone | `ng_mL` | `ng/mL` | `2839-9`, `14890-8`, `83109-9` |
| `lab.fsh` | FSH | `mIU_mL` | `m[IU]/mL` | `15067-2`, `20433-9`, `83098-4` |
| `lab.lh` | LH | `mIU_mL` | `m[IU]/mL` | `10501-5`, `83103-2`, `20419-8` |
| `lab.prolactin` | Prolactin | `ng_mL` | `ng/mL` | `2842-3`, `20568-2` |
| `lab.amh` | Anti-Müllerian hormone | `ng_mL` | `ng/mL` | `38476-8`, `83104-0`, `48377-6`, `83105-7` |
| `lab.hcg` | hCG (quantitative) | `mIU_mL` | `m[IU]/mL` | `21198-7`, `19080-1`, `83086-9` |
| `lab.hcg_qual` | Pregnancy test | `text` |  | `2118-8`, `2106-3` |
| `lab.igf1` | IGF-1 | `ng_mL` | `ng/mL` | `2484-4`, `29775-4` |
| `lab.pth` | Parathyroid hormone | `pg_mL` | `pg/mL` | `2731-8`, `14866-8`, `90741-0` |
| `lab.psa_total` | PSA | `ng_mL` | `ng/mL` | `2857-1`, `35741-8`, `83112-3` |
| `lab.psa_free` | Free PSA | `ng_mL` | `ng/mL` | `10886-0` |
| `lab.psa_free_pct` | Free PSA (percent) | `pct` | `%` | `12841-3` |
| `lab.nt_probnp` | NT-proBNP | `pg_mL` | `pg/mL` | `33762-6`, `71425-3` |
| `lab.bnp` | BNP | `pg_mL` | `pg/mL` | `30934-4`, `42637-9` |
| `lab.troponin_i_hs` | Troponin I (high sensitivity) | `ng_L` | `ng/L` | `89579-7` |
| `lab.troponin_t_hs` | Troponin T (high sensitivity) | `ng_L` | `ng/L` | `67151-1` |
| `lab.leptin` | Leptin | `ng_mL` | `ng/mL` | `21365-2` |
| `lab.adiponectin` | Adiponectin | `ug_mL` | `ug/mL` | `47828-9` |
| `lab.pt` | Prothrombin time | `s` | `s` | `5902-2`, `5964-2` |
| `lab.inr` | INR | `ratio` | `{ratio}` | `6301-6`, `34714-6` |
| `lab.aptt` | Partial thromboplastin time | `s` | `s` | `14979-9`, `3173-2` |
| `lab.urine_specific_gravity` | Urine specific gravity | `sg` | `1` | `5811-5`, `2965-2` |
| `lab.urine_ph` | Urine pH | `pH` | `[pH]` | `5803-2`, `2756-5` |
| `lab.urine_protein` | Urine protein (dipstick) | `text` |  | `5804-0`, `20454-5` |
| `lab.urine_glucose` | Urine glucose (dipstick) | `text` |  | `5792-7`, `25428-4` |
| `lab.urine_ketones` | Urine ketones (dipstick) | `text` |  | `5797-6`, `2514-8` |
| `lab.urine_blood` | Urine blood (dipstick) | `text` |  | `5794-3`, `105906-2` |
| `lab.urine_leukocyte_esterase` | Urine leukocyte esterase | `text` |  | `5799-2` |
| `lab.urine_nitrite` | Urine nitrite | `text` |  | `5802-4` |
| `lab.urine_bilirubin` | Urine bilirubin | `text` |  | `5770-3` |
| `lab.urine_urobilinogen` | Urine urobilinogen | `text` |  | `5818-0`, `20405-7` |
| `lab.urine_color` | Urine colour | `text` |  | `5778-6` |
| `lab.urine_appearance` | Urine appearance | `text` |  | `5767-9` |
| `lab.urine_wbc` | Urine white cells (microscopy) | `text` |  | `5821-4` |
| `lab.urine_rbc` | Urine red cells (microscopy) | `text` |  | `13945-1` |
| `lab.urine_albumin` | Urine albumin | `mg_L` | `mg/L` | `14957-5`, `1754-1` |
| `lab.urine_creatinine` | Urine creatinine | `mg_dL` | `mg/dL` | `2161-8`, `14683-7` |
| `lab.urine_acr` | Urine albumin to creatinine ratio | `mg_g` | `mg/g` | `9318-7`, `14959-1`, `32294-1`, `30000-4`, `14958-3` |
| `lab.hiv` | HIV test | `text` |  | `56888-1`, `105080-6`, `31201-7`, `7918-6`, `48345-3`, `40733-8` |
| `lab.rpr` | RPR or VDRL (syphilis screen) | `text` |  | `20507-0`, `5292-8` |
| `lab.syphilis_tp_ab` | Syphilis antibodies (treponemal) | `text` |  | `47236-5`, `24110-9`, `22587-0`, `47238-1`, `8041-6` |
| `lab.chlamydia` | Chlamydia test | `text` |  | `43304-5`, `21613-5`, `42931-6`, `6357-8`, `53926-2`, `50387-0`, `21190-4` |
| `lab.gonorrhea` | Gonorrhea test | `text` |  | `43305-2`, `24111-7`, `60256-5`, `21416-3`, `53879-3`, `50388-8`, `96599-6` |
| `lab.hsv1_igg` | Herpes simplex 1 antibodies (IgG) | `text` |  | `51916-5`, `17850-9` |
| `lab.hsv2_igg` | Herpes simplex 2 antibodies (IgG) | `text` |  | `43180-9`, `17851-7` |
| `lab.hpv_high_risk` | HPV (high risk) | `text` |  | `30167-1`, `59420-0`, `69002-4`, `21440-3` |
| `lab.trichomonas` | Trichomonas test | `text` |  | `46154-1`, `69937-1`, `70167-2`, `92685-7`, `70165-6` |
| `lab.hep_b_sag` | Hepatitis B surface antigen | `text` |  | `5196-1`, `5195-3`, `75410-1` |
| `lab.hep_b_sab` | Hepatitis B surface antibodies | `text` |  | `10900-9`, `22322-2` |
| `lab.hep_c_ab` | Hepatitis C antibodies | `text` |  | `13955-0`, `16128-1`, `72376-7` |
| `lab.blood_type` | Blood type (ABO and Rh) | `text` |  | `882-1` |
| `lab.abo` | ABO group | `text` |  | `883-9` |
| `lab.rh` | Rh type | `text` |  | `10331-7` |
| `lab.lead` | Lead (blood) | `ug_dL` | `ug/dL` | `5671-3`, `77307-7` |
| `lab.mercury` | Mercury (blood) | `ug_L` | `ug/L` | `5685-3` |
| `lab.apoe_genotype` | APOE genotype | `text` |  | `21619-2` |

## Paired recordings, format 0.2.0

The raw side of the standard, from `schema/recording.yaml`: one person's night or session worn with several devices beside a reference, as a folder of `recording.json` and one Parquet table per stream. `docs/paired-recording.md` explains each field; `schema/recording.schema.json` is the description's JSON Schema. A reader takes `0.1.0`, `0.2.0`.

| List | Values |
|---|---|
| Placement `site` | `finger`, `wrist`, `forearm`, `upper-arm`, `chest`, `waist`, `hip`, `lower-back`, `thigh`, `ankle`, `head`, `ear`, `other` |
| `form_factor` | `ring`, `watch`, `band`, `armband`, `chest-strap`, `patch`, `headband`, `earbud`, `clip`, `research-logger`, `bedside`, `annotation` |
| Sensor `kind` | `ppg`, `imu`, `ecg`, `temperature`, `eda`, `eeg`, `respiration`, `gas-analyser`, `other` |
| PPG channel `light` | `green`, `red`, `infrared`, `ambient` |
| Stream `processing` | `raw`, `device-filtered`, `unknown` |
| PPG `polarity` | `pulse-up`, `pulse-down`, `unknown` |
| Session `setting` | `lab`, `home`, `free-living` |
| `scored_by.kind` | `psg`, `eeg-headband` |
| `condition` | `sleep`, `rest`, `sedentary`, `walk`, `run`, `cycle`, `stairs`, `household`, `stress-task`, `free-living`, `other` |
| Respiratory `event` | `apnea-obstructive`, `apnea-central`, `apnea-mixed`, `hypopnea`, `desaturation`, `arousal`, `unknown` |
| Energy `part` | `active`, `total` |

Sleep stages, and what each collapses to on four stages: `wake` → `wake`, `n1` → `light`, `n2` → `light`, `n3` → `deep`, `light` → `light`, `deep` → `deep`, `rem` → `rem`, `asleep` → `asleep`, `unknown` → `unknown`.

Heart rhythms, and the record type each is: `sinus` → `rhythm.normal`, `sinus-bradycardia` → `rhythm.normal`, `atrial-fibrillation` → `rhythm.af`, `atrial-flutter` → `rhythm.other`, `atrial-bigeminy` → `rhythm.other`, `supraventricular-tachycardia` → `rhythm.other`, `junctional` → `rhythm.other`, `ventricular-bigeminy` → `rhythm.other`, `ventricular-trigeminy` → `rhythm.other`, `ventricular-tachycardia` → `rhythm.other`, `idioventricular` → `rhythm.other`, `paced` → `rhythm.other`, `other` → `rhythm.other`, `noise` → `rhythm.unreadable`, `unknown` → `rhythm.unreadable`.

| Kind | What it holds | Columns after `t` | Unit | Timing | Record type | Since |
|---|---|---|---|---|---|---|
| `heart-rate` | Heart rate | `value` | `bpm` | grain | `hr` | 0.1.0 |
| `beat-intervals` | Beat-to-beat intervals | `ms` | `ms` | beats | `hr.beat_interval` | 0.1.0 |
| `hrv-rmssd` | A device's own HRV over its own windows | `value` | `ms` | grain | `hrv.rmssd` | 0.1.0 |
| `ppg` | Raw light (PPG) | one per channel | each channel's own | rate |  | 0.1.0 |
| `ecg` | ECG | one per channel | `uV`, `mV` | rate |  | 0.1.0 |
| `motion` | Acceleration | `x`, `y`, `z` | `g`, `mg`, `m/s2`, `g/64` | rate |  | 0.1.0 |
| `sleep-stage` | Sleep stages | `end`, `stage` | `stage` | spans | `sleep.stage.awake`, `sleep.stage.light`, `sleep.stage.deep`, `sleep.stage.rem`, `sleep.stage.asleep` | 0.1.0 |
| `spo2` | Blood oxygen | `value` | `%` | grain | `spo2` | 0.1.0 |
| `skin-temperature` | Skin temperature | `value` | `degC` | grain | `skin_temp` | 0.1.0 |
| `gyro` | Rotation (gyroscope) | `x`, `y`, `z` | `deg/s`, `rad/s` | rate |  | 0.2.0 |
| `eda` | Skin conductance (EDA) | `value` | `uS` | rate | `eda` | 0.2.0 |
| `eeg` | EEG | one per channel | `uV`, `mV` | rate |  | 0.2.0 |
| `steps` | Steps counted over each grain | `value` | `count` | grain | `steps` | 0.2.0 |
| `step-events` | The moment of each step, such as observers counting video | none | `step` | events |  | 0.2.0 |
| `resp-rate` | Breathing rate | `value` | `breaths/min` | grain | `resp_rate` | 0.2.0 |
| `breathing` | Breathing waveform (belt, flow or nasal pressure) | one per channel | each channel's own | rate |  | 0.2.0 |
| `respiratory-event` | Breathing events (apneas, hypopneas, desaturations) | `end`, `event` | `event` | spans |  | 0.2.0 |
| `energy` | Energy burned over each grain | `value` | `kcal` | grain | `active_energy`, `energy` | 0.2.0 |
| `gas-exchange` | Oxygen taken up and carbon dioxide breathed out, per breath or per average the cart wrote | `vo2`, `vco2` | `mL/min` | events |  | 0.2.0 |
| `condition` | What the person was doing, from a fixed list, with the dataset's own words beside it | `end`, `condition`, `words` (may be empty) | `condition` | spans |  | 0.2.0 |
| `rhythm` | Heart rhythm over each span, from a fixed list, with the annotator's own code beside it | `end`, `rhythm`, `words` (may be empty) | `rhythm` | spans | `rhythm.af`, `rhythm.normal`, `rhythm.other`, `rhythm.unreadable` | 0.2.0 |
| `label` | Labelled spans in a named vocabulary (activity codes, protocol phases, rhythm annotations) | `end`, `label` | `label` | spans |  | 0.2.0 |
| `rating` | A rating the person gave at a moment, on the scale the entry gives | `value` | `level` | events |  | 0.2.0 |
| `record` | A device's own numbers as Body Data Standard rows, typed from types.yaml | `end` (may be empty), `date` (may be empty), `type`, `value` (may be empty), `unit`, `attrs` (may be empty) | `record` | records | each row's own `type` | 0.2.0 |

Timing: **grain**: each value covers grain_s seconds, stamped at the start or end of them (stamp); **rate**: samples come about rate_hz a second, each with its own time; **beats**: each row is one beat, stamped at the beat that closes the interval; **spans**: each row runs from t to end; **events**: each row happens at t; **records**: body data standard rows, each laid out by its own type's shape.

### Placement in other standards

Each `site` beside HealthKit's heart-rate sensor location (`HKMetadataKeyHeartRateSensorLocation`) and Health Connect's measurement locations.

| Site | HealthKit | Health Connect |
|---|---|---|
| `finger` | `HKHeartRateSensorLocationFinger` | `MEASUREMENT_LOCATION_FINGER` (SkinTemperatureRecord and BodyTemperatureMeasurementLocation) |
| `wrist` | `HKHeartRateSensorLocationWrist` | `MEASUREMENT_LOCATION_WRIST` (SkinTemperatureRecord and BodyTemperatureMeasurementLocation; BloodPressureRecord splits it into LEFT_WRIST and RIGHT_WRIST by side) |
| `forearm` | `HKHeartRateSensorLocationOther` |  |
| `upper-arm` | `HKHeartRateSensorLocationOther` | `MEASUREMENT_LOCATION_LEFT_UPPER_ARM` (BloodPressureRecord only; MEASUREMENT_LOCATION_RIGHT_UPPER_ARM for the right side) |
| `chest` | `HKHeartRateSensorLocationChest` |  |
| `waist` | `HKHeartRateSensorLocationOther` |  |
| `hip` | `HKHeartRateSensorLocationOther` |  |
| `lower-back` | `HKHeartRateSensorLocationOther` |  |
| `thigh` | `HKHeartRateSensorLocationOther` |  |
| `ankle` | `HKHeartRateSensorLocationOther` (Apple's foot is nearest) |  |
| `head` | `HKHeartRateSensorLocationOther` | `MEASUREMENT_LOCATION_FOREHEAD` (BodyTemperatureMeasurementLocation only) |
| `ear` | `HKHeartRateSensorLocationEarLobe` | `MEASUREMENT_LOCATION_EAR` (BodyTemperatureMeasurementLocation only) |
| `other` | `HKHeartRateSensorLocationOther` |  |

## Notice

This material contains content from LOINC (http://loinc.org). LOINC is copyright © Regenstrief Institute, Inc. and the Logical Observation Identifiers Names and Codes (LOINC) Committee and is available at no cost under the license at http://loinc.org/license. LOINC® is a registered United States trademark of Regenstrief Institute, Inc.
