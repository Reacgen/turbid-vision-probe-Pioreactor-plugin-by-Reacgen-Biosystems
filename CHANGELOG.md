# Changelog

## 0.6.0 - 2026-12-08

The probe is now the Pioreactor's auxiliary OD device instead of a separate job.

- OD reading detects and runs the probe beside the photodiodes; Eye-spy data,
  growth rate and automations are unchanged.
- The probe runs in Pioreactor mode: sessions with heartbeat, pairing, a
  per-experiment reference that follows Growth rate, and normalized OD and
  growth rate computed on the probe.
- Readings are stored in the plugin's `aux_od_readings` table, shown on the
  TVP Optical Density chart and as orange TVP lines on Normalized optical
  density and Implied growth rate, and exportable as Turbid Vision Probe
  readings.
- Channel 1 is the unfiltered calibrated density whenever a calibration is
  active.
- New calibration protocol, *Turbid Vision Probe calibration using standards*;
  the active Pioreactor calibration is applied at every OD reading start.
- The Pioreactor's own Blank (and its delete) also blanks the probe; with
  firmware 2.4.3 the TVP blank is per experiment, must come before the growth
  reference, and is not combined with a calibration.
- The plugin checks the probe's growth model is running during Growth rate and
  restarts the probe's growth session if not.
- Probe diagnostics, including calibration extrapolation warnings, appear in
  the Pioreactor log.
- The probe dashboard's address is written to the OD reading log when the
  probe attaches and when Growth rate starts.
- Probe diagnostics of error severity are logged as errors; with firmware
  2.4.4 this includes TVP readings staying below the TVP blank.
- The TVP blank is cleared only on firmware that reports per-experiment
  blanks (2.4.3+); older firmware would take a blank instead.
- Installable by name from PyPI; each GitHub release publishes the wheel to
  PyPI and attaches it to the release.
- Removed the standalone `turbidvision_probe` job, its settings, the *Take TVP
  blank* activity, the leader dashboard proxy (lighttpd listeners, sudoers
  entry, discovery and sync timers, dashboard routes), and the clean-up of
  assets from development versions.

## 0.1.0 - 2026-08-31

Initial public-release candidate.

- Added one single-owner Turbid Vision Probe job with optional onboard growth
  modelling.
- Routed calibrated and uncalibrated outputs through native Pioreactor OD,
  normalized-OD, and growth-rate pathways.
- Added experiment-, unit-, and probe-specific starting-measurement storage so
  normalization remains consistent after job restarts.
- Added operator-facing probe diagnostics and safe stale/fault handling.
- Added direct per-unit dashboard links and a selector for controlling all
  assigned Pioreactors.
- Made automatic dashboard routing prefer each probe's `.local` name and fall
  back to its IP address when necessary.
- Removed the redundant per-worker dashboard address configuration.
- Removed development-only custom plots, tables, exports, and split jobs.
