# Print Failure Monitor

A Home Assistant integration that watches a 3D printer's camera during a print and tells you when
it sees spaghetti, a part that came off the plate, or a blob on the nozzle. It can pause the
printer itself, or send a phone notification with Pause, Stop and Continue buttons.

Each check sends a camera frame to an image-capable decision model and asks four yes/no questions:
is the plate visible, is there spaghetti, has the part detached, and is there a blob on the nozzle.
It alerts only when several recent frames agree, so one wrong answer won't interrupt a print.

Optionally, a small model on the Home Assistant machine scores the camera every 10 seconds and asks
for a check early when a frame looks wrong. It learns your printer from the decision model's
answers after each print, stays on your machine, and never raises an alert itself. See
[Early checks](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/tuning.md#early-checks).

Any printer with a camera entity and a print status entity in Home Assistant works. The
[printer guide](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/printers.md) lists the entities for Bambu Lab, Klipper (Moonraker),
OctoPrint, PrusaLink, Creality and Elegoo.

![A checked frame showing spaghetti around the nozzle, with each question's probability: plate visible 92%, spaghetti 94%, detached 87%, nozzle blob 27%](https://raw.githubusercontent.com/somus/ha-print-failure-monitor/main/docs/images/frame.jpg)

The Print failures panel shows every check with its frame, so you can see what the model saw and
label what it got wrong.

![The Print failures panel with stats, a failure probability chart, frames per day and a gallery of checked frames](https://raw.githubusercontent.com/somus/ha-print-failure-monitor/main/docs/images/overview.jpg)

## Install

Requires Home Assistant 2026.9 or later.

1. In Home Assistant, open Marketplace (HACS on older versions) and search for Print Failure
   Monitor.
2. Install it and restart Home Assistant.
3. Go to Settings > Devices & services > Add integration > Print Failure Monitor.

## Quick start

1. Get an API key. The Gemini API free tier covers a lot of printing, and OpenRouter reaches the
   most models with one key. See [Providers and cost](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/providers.md).
2. Add the integration, name the printer, and enter the provider and key. The key is tried once
   before you continue.
3. Pick the printer's print status entity. The next step fills in the camera, the running states
   and the pause, resume and stop buttons from that entity's device; check them and fill in what's
   missing. The [printer guide](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/printers.md) has the entity names for each printer integration.
4. Open Print failures in the sidebar, choose Plate area, and drag a box over the plate and the
   space up to the nozzle.
5. Go to Settings > Devices & services > Print Failure Monitor, open the printer's Configure
   (the gear icon), and choose a notify service such as `notify.mobile_app_your_phone` so alerts
   reach your phone.

Leave auto-pause off for your first few prints and watch the failure probability on healthy ones.
Turn it on once you trust it on your printer.

## Documentation

| Page | What's in it |
|---|---|
| [Setup](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/setup.md) | Setup steps, plate area, camera placement, stage and layer sensors |
| [Printers](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/printers.md) | Entities, paused states and quirks for each printer integration |
| [Checks and alerts](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/alerts.md) | When checks run, notifications and their buttons, print reports, the daily limit |
| [Entities and panel](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/panel.md) | The entities each printer gets, the Print failures panel, labels, frame history |
| [Automations](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/automations.md) | The failure event, the `check` and `snooze` actions, example automations |
| [Tuning](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/tuning.md) | Where each setting lives, all options, choosing a model, customizing the questions |
| [On-device model](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/model.md) | The early-check model: training data, evaluation, how it learns each printer |
| [Providers and cost](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/providers.md) | Supported providers, what a check costs, what gets sent |
| [Troubleshooting](https://github.com/somus/ha-print-failure-monitor/blob/main/docs/troubleshooting.md) | Common problems, diagnostics, debug logging |

## Development

```sh
uv venv -p 3.14 .venv
uv pip install -p .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest
uvx ruff check . && uvx ruff format --check .
```

The tests run the integration in a test instance of Home Assistant with the camera and the model
mocked. They cover setup and options validation, the entities setup suggests, each provider's
request format, alerting, auto-pause, notification actions, snoozing, error handling, frame history
and cleanup, and the panel's API and image access.

The panel is a single plain JavaScript file,
`custom_components/print_failure_monitor/frontend/panel.js`, with no build step and no external
requests.
