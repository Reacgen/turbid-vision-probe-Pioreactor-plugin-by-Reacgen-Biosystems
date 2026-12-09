# Troubleshooting

## No TVP data after starting OD reading

Check the OD reading log. ``Auxiliary OD device `turbidvision` detected and
attached`` means the probe was found. If it is missing:

- confirm the plugin is installed on that unit (`pio plugins list`);
- check the probe's power and reseat its cable at both ends;
- check `od.yaml` does not contain `auxiliary: none`;
- a warning that the probe was found but not attached means its firmware has no
  Pioreactor mode: update the probe from its dashboard.

## The TVP charts or overlays are missing

The chart can be hidden under the overview chart settings
(`tvp_optical_density`). If the chart or the orange lines are missing entirely,
reinstall the plugin on the leader and reload the page.

## TVP normalized OD and growth rate are absent

They are produced only while Growth rate runs. On the first start for an
experiment, the probe captures its reference over about 50 s first. If the log
shows that the growth reference is outside the range of the active
calibration, the normalized value can be missing: add standards covering that
range, or remove the calibration.

## A warning says a reading is outside the calibration's range

The probe extrapolates beyond its outermost standards. Add standards that cover
the readings you see, then run the calibration again from the Pioreactor.

## The probe dashboard will not let me change calibrations, the blank or the growth model

The probe is paired with a Pioreactor, which manages them. Use the Pioreactor
(Calibrations page, Blank, Growth rate), or unpair the probe under **System** on
its dashboard.

## A calibration measurement fails with "GPIO busy"

Another process holds stirring, for example a calibration running in another
terminal. Measure one standard at a time per sensor.

## The TVP part of Blank is refused

The log after **Blank** says why:

- Growth rate is running: stop it first;
- this experiment already has a TVP growth reference: start OD reading, clear
  the growth-rate cache, stop OD reading, then blank or delete the blank again
  (the blank must come before the reference);
- a TVP calibration is active: a blank is not combined with a calibration, as
  for the Eye-spy. Remove the TVP calibration if you need a blank.

The Eye-spy blank is kept in every case. Deleting the blank while OD reading
runs only warns that the TVP blank was not cleared: stop OD reading first.

## TVP readings below the blank, or normalized OD far from 1

With firmware 2.4.3 the log shows an error, `TVP readings have stayed below the
TVP blank` (`0x200E`), after readings stay below the blank for 30 s. The TVP
blank was taken on a sample that reads at or above the culture, often an empty
vial or the probe in air. Clear the growth-rate cache and the blank
as above, then blank again on clear medium before Growth rate starts.

## The probe dashboard address does not open

Start OD reading and look for `Turbid Vision Probe dashboard:` in its log.
Open the IP address if the `.local` name does not answer, from a browser on
the same network as the probe. If the log says the probe is in Wi-Fi setup
mode or not on a network, connect it to your network from its setup hotspot.
Dashboard problems do not affect measurements over I2C.

## Measurements stop unexpectedly

The OD reading log shows the probe failure once and, when the probe answers
again, its recovery. Eye-spy readings continue throughout. Check the probe
dashboard's active conditions if the probe does not recover.
