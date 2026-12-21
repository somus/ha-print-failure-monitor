# Troubleshooting

## Common problems

Setup says the provider rejected the API key, or didn't answer the test question. Setup asks the
model one question before it continues. A rejected key is usually one for a different provider than
the one selected. "Didn't answer the test question" comes with the provider's own error, most
often a model ID it doesn't serve; leave Model empty to use the provider's default.

Many checks come back Unsure at the start of a print. The printer reports the print as running
while it levels, heats and purges, and those frames look odd. Set a
[stage sensor](setup.md#stage-sensor) if your printer has one.

Many checks are skipped as Plate not visible or Unsure during the print. Dark frames and low,
bed-level camera angles cause most of these. Turn the chamber or room light on, and set a
[plate area](setup.md#plate-area) so the plate fills more of the frame.

You got a "Print monitoring isn't working" notification. Five checks in a row failed, so the print
isn't being watched. The notification and the entry under Settings > Repairs show the last error;
see [When checks keep failing](alerts.md#when-checks-keep-failing).

A Bambu Lab printer has no camera to pick. ha-bambulab's Image Sensor Camera option replaces the
camera with an `image` entity, which this integration can't read. Turn that option off.

A Bambu Lab printer has no pause button. The button only exists when the printer accepts LAN
control; see the [printer guide](printers.md#bambu-lab).

An Elegoo print ends, or its alert clears, during a filament load. Add `preheating`, `leveling`,
`homing` and `auto_feeding` to the paused states; see the [printer guide](printers.md#elegoo).

Home Assistant is slow or busy during prints with [Early checks](tuning.md#early-checks) on. Check
`score_ms` in the diagnostics: scoring runs every 10 seconds, so several hundred milliseconds or
more keeps a slow machine busy. Turn Early checks off; the scheduled checks still catch failures.

## Diagnostics

To report a problem, download the diagnostics from the printer's menu under Settings > Devices &
services. They include the settings, the current state and recent checks, without the API key or
any images.

With [Early checks](tuning.md#early-checks) on, `on_device_model` shows what the on-device model has
learned on this printer:

| Field | Meaning |
|---|---|
| `frames` | Checked frames kept to learn from (up to 3,000) |
| `failures` | How many of those the decision model called a failure |
| `scheduled` | Frames from scheduled checks, as opposed to early checks or Check now |
| `held_out` | Clean frames from scheduled checks kept out of training to judge each refit |
| `fitted_on` | Frames the current fit used; 0 means it still uses the shipped model |
| `step` | How far the current fit moved from the shipped model (1 is all the way) |
| `score_ms` | Median time to score one frame on this machine, over the last 50 |
| `refit_ms` | How long the last refit after a print took |

`fitted_on` stays 0 until there are 100 frames, and also when every refit failed the
[safety checks](tuning.md#it-learns-your-printer).

Each recent check shows what started it in `trigger`: `scheduled`, `early` (the on-device model asked
for it) or `manual` (Check now). With Early checks on, `local` holds the on-device model's scores for
a frame taken up to 30 seconds before the check.

## Debug logging

```yaml
logger:
  logs:
    custom_components.print_failure_monitor: debug
```
