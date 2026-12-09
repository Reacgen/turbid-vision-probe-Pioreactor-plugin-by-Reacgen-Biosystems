# Turbid Vision Probe for Pioreactor

This plugin adds a Reacgen Biosystems Turbid Vision Probe (TVP) to a Pioreactor
as a second optical-density sensor. The Pioreactor's own OD sensor (Eye-spy)
keeps doing everything it does today: OD, normalized OD, growth rate, dosing
and turbidostat all follow it. The TVP is measured alongside it, logged to its
own table, and drawn on the Pioreactor charts in orange so the two can be
compared.

There is no separate job to start. When OD reading starts, the Pioreactor finds
the probe on I2C and runs it with the photodiodes. When Growth rate starts,
the probe captures (or reuses) its reference for the experiment, starts its
growth model and reports normalized OD and growth rate, as the Pioreactor's own
growth-rate job does for the Eye-spy. The plugin checks that the probe's growth
model is running during Growth rate and restarts the probe's growth session if
it is not. The Pioreactor's **Blank** also blanks the probe.

```mermaid
flowchart LR
    OD[OD reading job] -->|photodiodes| Native[Eye-spy OD, growth rate, automations]
    OD -->|auxiliary device| Probe[Turbid Vision Probe]
    Probe --> Topics[od_reading/aux_od1..3]
    Topics --> Table[(aux_od_readings)]
    Table --> Charts[TVP Optical Density chart and TVP lines on Normalized OD and Implied growth rate]
    GR[Growth rate job] -.->|start, stop, clear cache| Probe
```

For the details of each signal, the reference lifecycle and calibration, see
[Integration architecture](docs/INTEGRATION.md).

## Requirements

| Component | Requirement |
|---|---|
| Pioreactor | A version with auxiliary OD device support (`od.yaml` `auxiliary`, chart overlays, plugin time-series sources) |
| Probe firmware | 2.4.4 or newer recommended (per-experiment blank, below-blank error). 2.3 is the minimum to attach; calibrating from the Pioreactor needs 2.4.0 |
| Hardware | Probe on I2C bus 1 at address `0x69` |
| Dashboard access | A browser on the same network as the probe |

The wheel has no extra runtime dependencies.

## Installation

Install it on every unit that has a probe. From the Pioreactor UI's
**Plugins** page, or from the leader's command line:

```bash
pios plugins install turbidvision-pioreactor
```

This installs the latest release from PyPI. Without internet access, download
the wheel attached to the
[GitHub release](https://github.com/reacgen/turbid-vision-probe-Pioreactor-plugin-by-Reacgen-Biosystems/releases),
copy it to the leader and install it from the file (or from a USB drive on the
Plugins page):

```bash
pios plugins install turbidvision-pioreactor \
  --source /path/to/turbidvision_pioreactor-0.6.0-py3-none-any.whl
```

For a single unit, run `pio plugins install` with the same arguments on that
unit.

The installer:

- creates the `aux_od_readings` table and registers the plugin's database
  writer and chart data source;
- adds the **TVP Optical Density** chart (shown by default) and the TVP lines
  on **Normalized optical density** and **Implied growth rate**;
- adds the **Turbid Vision Probe readings** export;
- restarts the Pioreactor web server so the new chart data source and
  calibration protocol load.

No `od.yaml` edit is needed: the probe is detected when OD reading starts.
To turn detection off on a unit, add `auxiliary: none` to its `od.yaml`.

## What appears in the UI

| Where | TVP data |
|---|---|
| **TVP Optical Density** chart | Measured reflectance in ppm. With a calibration active: the probe's unfiltered calibrated density, labelled with the calibration's unit |
| **Normalized optical density** chart, orange dashed `pio (TVP)` | Filtered TVP value divided by its value at the experiment's reference. Only while Growth rate runs |
| **Implied growth rate** chart, orange dashed `pio (TVP)` | TVP growth rate in 1/h, relative when uncalibrated. Only while Growth rate runs |
| Logs | Probe attach, the probe dashboard's address, calibration in use, reference capture or reuse, blank results, and probe diagnostics (errors, such as readings below the blank, at ERROR level) |

Nothing acts on TVP data: dosing, turbidostat and the Pioreactor growth rate
use the Eye-spy only.

The probe's own dashboard can plot the same values on its Plotting page
(*Growth Model Normalized* and *Growth Rate μ (relative)*), and its device log
records them, in Pioreactor mode or not, whenever its growth model runs.

## Calibrating the probe

Use **Calibrations → Turbid Vision Probe calibration using standards** in the
Pioreactor UI, or `pio calibrations run --device turbidvision`. The protocol
measures two or more standards of known value (OD600, g/L, FNU or NTU) with
the probe, fits the curve, saves it under the `turbidvision` device and sends
it to the probe.

The calibration that is active in the Pioreactor is applied to the probe every
time OD reading starts. Stop OD reading and stirring before calibrating.

Once a probe has been used with a Pioreactor it is **paired** with that unit.
While paired, the probe's own dashboard can view and export calibrations but
refuses to create, edit, select or delete them; use the Pioreactor's
Calibrations page instead, or unpair the probe under **System** on its
dashboard. With firmware 2.4.3 the same applies to the probe's blank, initial
reference and growth model settings, which the Pioreactor manages.

If a reading, or the growth reference, falls outside the range of the active
calibration's standards, the probe still extrapolates and the Pioreactor log
shows a warning naming the problem. Add standards covering that range.

## Taking a blank

The Pioreactor's own **Blank** (`pio run od_blank`, with OD reading stopped)
blanks the Eye-spy and then the probe, and deleting the blank
(`pio run od_blank delete`) clears both. With firmware 2.4.3 the TVP blank
follows the same rules as the Eye-spy blank and the TVP reference:

- it is stored per experiment, so a new experiment starts without one;
- take it before Growth rate first runs in the experiment: once the experiment
  has a TVP growth reference the TVP blank can be neither taken nor cleared.
  To change it, start OD reading, clear the growth-rate cache, stop OD reading,
  then blank (or delete the blank) again;
- take it on clear medium that reads below the culture: a blank at or above
  the reference makes the uncalibrated TVP normalized OD and growth rate
  meaningless;
- it is not combined with a calibration: with a TVP calibration active, the
  Eye-spy is still blanked but the TVP blank is refused and logged;
- it only affects the uncalibrated TVP normalized OD and growth rate.

If the TVP part fails, the Eye-spy blank is kept and the log says why. Delete
the blank with OD reading stopped: while it runs, OD reading holds the probe and
the log warns that the TVP blank was not cleared.

## Settings

| Setting | Where | Default |
|---|---|---|
| Seconds between TVP reads | `[od_reading.config] auxiliary_seconds_between_readings` | same as the OD reading interval |
| Probe I2C address | `od.yaml` `auxiliary: {driver: turbidvision, options: {address: 0x69}}` | `0x69` |
| Show the TVP Optical Density chart | `[ui.overview.charts] tvp_optical_density` | `1` |

The probe measures continuously (about one reading every 0.7 s). Each read
stores the probe's latest reading, so the read interval sets how often TVP
points appear; readings in between are not stored.

## Probe dashboard

The probe serves its own dashboard over Wi-Fi. When OD reading starts, and
again when Growth rate starts, the OD reading log shows its address, for
example:

```
Turbid Vision Probe dashboard: http://turbidvision.local or http://192.168.1.42
```

Open either address from a browser on the same network. The `.local` name is
shared by every probe that has not been renamed, so use the IP address when
several probes are on one network. If the probe is not on a network, the log
says so: join the probe's Wi-Fi setup hotspot to connect it.

## Operating limits

- One probe per unit.
- The probe keeps one stored reference and one stored Pioreactor blank.
  Returning to an earlier experiment captures a new reference and starts
  without a TVP blank.
- TVP rows are timestamped when the Pioreactor reads them, up to one read
  interval after the probe measured.
- Multi-unit, multi-probe operation is implemented but not yet bench-tested.

See [Troubleshooting](docs/TROUBLESHOOTING.md).

## Uninstallation

```bash
pios plugins uninstall turbidvision-pioreactor
```

This removes the chart, overlays and export. The `aux_od_readings` table and
its data are kept. OD reading then runs the Eye-spy only.

## Releasing

Pushes to `main` and pull requests build the wheel and check that every asset
is packaged. To release, set the version in `setup.py` and
`turbidvision_pioreactor/__init__.py`, add it to the changelog, merge to
`main`, then publish a GitHub release tagged `v<version>`. The release workflow
publishes to PyPI through a trusted publisher (GitHub environment `pypi`) and
attaches the wheel and source archive to the release.

## License

MIT. See [LICENSE.txt](LICENSE.txt).
