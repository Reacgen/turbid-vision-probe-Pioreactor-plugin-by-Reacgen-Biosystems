# Integration architecture

This document is for readers familiar with Pioreactor jobs, experiments,
storage and the frontend. It describes how the plugin connects the Turbid
Vision Probe to a Pioreactor, and which parts belong to the Pioreactor and
which to the plugin.

## Division of work

| Part | Owner |
|---|---|
| Running a second OD device inside `od_reading`, publishing `od_reading/aux_od1..4` and `aux_ods`, isolating its failures, forwarding Growth rate start/stop/clear-cache to it, calling its blank hooks from `od_blank` | Pioreactor (auxiliary OD device support) |
| `AuxODReading` payload: an `ODReading` plus `source` (driver) and `signal` (output name) | Pioreactor |
| Chart features: `channels` filter, `partition_by_sensor`, overlays, overlay files from plugins, time-series sources registered by plugins | Pioreactor |
| The probe driver, detection, sessions, references, blank, calibration staging, diagnostics | Plugin |
| `aux_od_readings` table, its database writer and its chart data source | Plugin (`additional_sql.sql`, `storage.py`) |
| TVP Optical Density chart, TVP overlays, export, chart setting | Plugin (`ui/charts`, `ui/chart_overlays`, `exportable_datasets`, `additional_config.ini`) |
| Calibration protocol and `turbidvision` calibration type | Plugin (`calibration.py`) |
| TVP blank through the Pioreactor's *Blank*: `take_blank` / `clear_blank` hooks called by `od_blank` | Plugin (`od_device.py`); the hook call is core |
| Probe dashboard address in the log | Plugin (`od_device.py`) |

## Attaching the probe

The plugin registers the `turbidvision` OD driver with a detector. When OD
reading starts and the unit's `od.yaml` has no `auxiliary` key, the Pioreactor
asks each registered detector whether its device is present. The TVP detector
takes the probe I2C lock, checks for protocol 2 and Pioreactor-mode support,
and releases the lock. `auxiliary: none` disables detection;
`auxiliary: {driver: turbidvision, options: {address: ...}}` attaches it
explicitly.

```mermaid
flowchart TD
    Start[OD reading starts] --> Detect{Probe detected?}
    Detect -- No --> Eye[Eye-spy only]
    Detect -- Yes --> Lock[Take the probe I2C lock]
    Lock --> Stage[Stage the active Pioreactor TVP calibration, if any]
    Stage --> Open[Open a Pioreactor session: unit name and experiment hash]
    Open --> Pair[Probe pairs with the unit and starts measuring]
    Pair --> Poll[Read the Pioreactor data block every read interval]
```

While the session is open the probe's dashboard and USB console cannot start,
stop or reconfigure measurement. The Pioreactor sends a heartbeat with every
read; if it stops, the probe ends the session after its timeout and turns the
laser off. Pausing OD reading closes the session; resuming reopens it.

A failure to start, read or close the probe is logged once and never stops
the Eye-spy. A recovered probe is logged as recovered.

## Signals

| Channel | Signal | Value |
|---|---|---|
| 1 | `measured_reflectance` | Measured reflectance × 10⁶ (ppm), when no calibration is active |
| 1 | `density` | Unfiltered calibrated density in the calibration's unit, from the first reading, when a calibration is active (`calibrated: 1`) |
| 2 | `normalized_filtered` | Filtered value divided by its value at the reference. Uncalibrated: filtered reflectance ÷ reference reflectance. Calibrated: filtered density ÷ the reference converted through the active calibration. Only while Growth rate runs and the reference is ready |
| 3 | `growth_rate` | Specific growth rate in 1/h from the probe's filter. `calibrated: 1` on a density basis, `0` on a relative basis. Only while Growth rate runs |

The probe's own dashboard plots the same channel 2 and 3 values (*Growth Model
Normalized*, *Growth Rate μ (relative)*) and records them in its device log
(`normalized_filtered`, `reflectance_trend_per_h`) since firmware 2.4.3,
whenever its growth model runs.

All signals use angle 180. Rows are written to `aux_od_readings` with the
channel, `calibrated`, `source` and `signal`. The TVP Optical Density chart
draws channel 1; the overlays draw channel 2 on Normalized optical density and
channel 3 on Implied growth rate.

## Reference and growth rate

The probe owns the reference used for TVP normalized OD and growth rate. It is
stored on the probe with the experiment's hash.

The probe's growth model follows the Pioreactor's growth-rate job, as the
Eye-spy's growth filter does: it starts with Growth rate, seeded from the
current reading (after the reference capture when there is one), with growth
rate starting from zero.

When Growth rate starts the plugin notes whether the model was already
running. If, during Growth rate with the reference ready, the probe reports
the model not running for three readings, the plugin logs a warning and ends
and begins the growth session again, which turns the model on.

| Event | Probe behaviour |
|---|---|
| Growth rate starts, no stored reference for this experiment | Captures a reference over 60 readings (about 50 s), then publishes channels 2 and 3 |
| Growth rate starts, reference stored for this experiment | Reuses it, also after a probe power cycle |
| Growth rate stops | Channels 2 and 3 stop |
| Growth rate cache cleared with OD reading running | Forgets the reference; the next start captures again |
| New experiment | Different hash, so a new capture |

The basis is logged at each start: "density-based (probe calibration)" or
"relative (no probe calibration)".

## Calibration

`TurbidVisionCalibration` is a Pioreactor calibration type for the
`turbidvision` device. The *tvp_standards* protocol measures each standard
with the probe (averaging the chosen number of readings, about 14 s each, with
stirring on), fits a curve for review, saves it in the Pioreactor and sends
it to the probe.

At every OD reading start the plugin stages the Pioreactor's active TVP
calibration on the probe before opening the session:

- if the probe already has a calibration with the same content, it is selected;
- otherwise it is imported and selected;
- if the Pioreactor has no active TVP calibration, a calibration the
  Pioreactor previously installed is deactivated, and one chosen on the
  probe's dashboard is left alone.

The log states what happened and which calibration is in use.

While paired with a Pioreactor (since firmware 2.4.2), the probe refuses
calibration changes from its dashboard and USB console with
`request.pioreactor_paired`. Viewing and export stay available.

The probe's calibration curve extrapolates linearly beyond its standards. The
probe raises `measurement.calibration_extrapolated` while a reading is outside
the measured range and `measurement.reference_extrapolated` while the growth
reference is. The plugin logs each once when it becomes active.

## Blank

The Pioreactor's `od_blank` action, which requires OD reading to be stopped,
blanks the photodiodes and then calls the auxiliary device's `take_blank`
hook; `od_blank delete` calls `clear_blank`. The plugin opens a session for
the experiment, writes the blank op and closes the session. Since firmware
2.4.3 the probe keeps the blank like the reference:

| Rule | Eye-spy | TVP |
|---|---|---|
| Scope | Per experiment | Per experiment hash, one slot on the probe |
| When | OD reading stopped | OD reading stopped (through `od_blank`) |
| Order | Before the growth reference is cached | Taking and clearing are refused once the experiment has a TVP reference (`request.pioreactor_reference_set`) |
| With a calibration | Refused | Refused (`request.blank_with_calibration`) |
| Effect | Subtracted from the OD before normalization | Subtracted in normalized reflectance only (uncalibrated outputs) |
| Clearing | `od_blank delete` | Same command (`clear_blank`), with OD reading stopped; while it runs `od_blank` logs a warning and skips the device |

A TVP failure is logged and never undoes the Eye-spy blank. Older firmware
(2.3–2.4.2) keeps one probe-wide blank and only refuses during Growth rate;
on it `od_blank delete` leaves the TVP blank alone and logs that 2.4.3 is
needed, because that firmware cannot clear a blank over I2C.

## Diagnostics

When the probe's status reports an active condition, the plugin reads its
diagnostic records and logs each new warning or error once, as
`Turbid Vision Probe diagnostic active: <text> (<code>)` with the recovery
step, at WARNING or ERROR level to match the probe's severity. Since firmware
2.4.4 the probe raises `measurement.below_blank` (`0x200E`, error) when its
readings stay below the active blank for 30 s. The text table is in `diagnostics.py`.

## Probe dashboard address

The probe dashboard runs on the probe over Wi-Fi, independently of I2C. The
plugin does not proxy it. When the probe attaches at OD reading start, and
again at each Growth rate start, the plugin reads the probe's network register
(`0x27`) and logs one line:

| Probe network state | Log |
|---|---|
| Connected | `Turbid Vision Probe dashboard: http://<hostname>.local or http://<ip>` |
| Wi-Fi setup hotspot | The dashboard is in Wi-Fi setup mode |
| No Wi-Fi | The dashboard is not on a network |

The read happens while OD reading holds the probe I2C lock, so it never
competes with another process for the bus.
