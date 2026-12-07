# li-charger bench: live dashboard

A local web dashboard for the emulated li-charger board. It starts one
QEMU instance through the test harness (`tests/licharger`) and shows the
board live:

- the power path, with current flow;
- the battery;
- the front panel;
- the GPIO ports;
- the serial console;
- charts.

You can also change the board while it runs, such as the supply, the
battery, the panel, or injected faults, and control the emulation itself.

The backend uses only the Python standard library. The frontend is plain
HTML, CSS and JavaScript with no external resources.

## Run

```sh
make dashboard                       # builds QEMU and the firmware if needed
# then open http://127.0.0.1:8765/

make dashboard DASHBOARD_ARGS="--port 9000 --speed max --cells 4"
python3 tools/dashboard/server.py --help
```

| Option | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Address to bind. Anything else gives full control of the emulation to whoever can reach the port; the server prints a warning. |
| `--port` | `8765` | HTTP port. |
| `--speed` | `1` | Virtual seconds per wall-clock second, or `max`. |
| `--cells` | `1` | Cells in series, for both the EEPROM configuration and the battery. |
| `--noise` | `1` | ADC noise in LSB, peak (`avr-adc.noise-lsb`). |
| `--history` | `36000` | Samples kept for the charts, at 10 per second (one hour). |
| `--firmware`, `--qemu` | build outputs | Other binaries to run. |
| `--workdir` | temporary | Directory for the QEMU runs. The default is a short temporary path, because QMP and serial sockets have a length limit. The temporary directory is deleted on exit unless you pass `--keep`. |
| `--verbose` | off | Log every HTTP request. |

Ctrl-C, SIGTERM and SIGHUP all stop QEMU before the server exits.

## The screen

The title bar shows:

- the charger state, read from the firmware console. The states are
  Waiting, Checking, Charging · CC 1.00 A, Charging · CV, Full and
  ERROR · reason.
- the virtual clock (T+), with the wall-clock time and the achieved speed;
- the speed selector (1×, 2× and Max);
- Pause, Reset (MCU reset) and Restart (a fresh QEMU with a new EEPROM and
  battery configuration);
- the theme toggle and the shortcut help.

The left column has two cards.

**Battery bay**
- The 18650 cell shows its state of charge. Packs get a ×N badge. A
  temperature tint appears only when the battery model reports a
  temperature.
- The stats are SoC, OCV, temperature and charge delivered.
- Insert and Eject buttons, and *Change model…*, which edits every
  parameter of the battery model.
- Presets set the cell's state of charge:
  - empty;
  - deep-discharged;
  - nearly full;
  - 20 mAh.
- Two presets restart QEMU, and ask for a second click to confirm:
  - a 4S pack;
  - a blank EEPROM.

**Supply & panel**
- Knobs for the supply voltage, the supply current limit and the extra
  load.
- The expansion panel:
  - four push buttons;
  - two potentiometers on ADC2 and ADC3;
  - the MCU temperature;
  - LEDs D13 and Aux 0–2.

The middle column has two cards.

**Power path**
- The schematic runs adapter → Q1 → D1 → cell → shunt, with live values.
- The dashes move faster and get thicker as the current rises.
- An output short is drawn in the fault colour.
- Below the schematic are big readouts of the charge current, the pack
  voltage and the gate duty.

**Signals**
- Charts of current and voltage, state of charge and gate duty, over
  virtual time.
- The window can be 10 s, 1 min, 10 min or All.
- Hover over a chart for a cursor that shows the values at that time in
  every chart.

The right column has three cards.

**Safety monitor**
- The 15 checks of the battery's safety monitor, each with its safe range.
- A check that is violated now is red. One that was violated earlier keeps
  a red ring and shows its worst value, count and total time.
- Hover over a check for its description, the requirement IDs and when it
  was first violated.
- A new violation raises a toast. *Reset* clears the monitor.

**Fault injection**
- The faults are:
  - output short;
  - battery removal;
  - overvoltage;
  - undervoltage;
  - supply lost;
  - sense drift.
- The first click arms a fault and the second fires it.
- Click an active fault to clear it.
- Each fault raises a toast with Undo.

**Console and details** has four tabs:
- the serial console, with command history (↑ and ↓), Follow, Copy, and the
  `.`, `r` and `h` commands;
- the GPIO ports, bit by bit, with the watchdog counters;
- the electrical measurements: the board's, then the pack's (EMF,
  resistance, peak current, charge in and out, protection state);
- the thermal state: cell and ambient temperature, heat, heating rate,
  thermal mass and resistance, and the time constant.

You can undo every parameter change with Ctrl+Z or the toast's Undo
button. Firmware ERROR lines, battery removal, watchdog resets and a QEMU
that stops each raise a toast.

## Keyboard

| Key | Action |
|---|---|
| Space | Pause or resume |
| R | Reset the MCU |
| 1–4 | Hold panel buttons 1–4. Shift-click a button to latch it. |
| Ctrl+Z | Undo the last parameter change |
| T | Light or dark theme |
| / | Focus the console input |
| ? | Shortcut help |

Knobs:
- To change a value, drag up or down, scroll, or use the arrow keys. Hold
  Shift for fine steps.
- To type a value, double-click the knob or press Enter on it.

## Feature detection

The server asks QEMU what it supports and never fakes missing data. The
results are in `features` in `/api/info`.

| Feature | Detected by | Without it |
|---|---|---|
| `qom_list_get` | `qom-list-get` is in `query-commands` | One `qom-get` per property. This is slower. |
| `panel` | The board has a `button0` property | The panel controls are disabled. |
| `battery_types` | `qom-list-types implements=li-ion-battery` | The board's built-in battery (`battery-*` properties) is used. |
| `battery_link` | The board has a `battery` link property | As above. |
| `battery_model` | `qom` if both types and the link exist, else `board` | — |
| `thermal`, `safety` | li-ion-battery types exist | The cards say "Not available in this QEMU build". |

With the QOM battery models, the battery API changes:
- *add* uses `object-add`;
- *remove* uses `object-del`;
- *insert* and *eject* set the board's `battery` link.

The current QEMU build has both models (`li-ion-battery-ecm` and
`li-ion-battery-tremblay`), so the dashboard uses the QOM model and shows
the thermal and safety views. The board's default pack is
`/objects/battery0`.

## HTTP API

All bodies are JSON.

| Endpoint | |
|---|---|
| `GET /api/info` | Features, EEPROM configuration, board arguments, property descriptions and run status. |
| `GET /api/state` | The latest snapshot: status, the watched QOM objects (board, GPIO ports B/C/D, watchdog) and the batteries. |
| `GET /api/stream` | Server-sent events. `state` arrives at about 10 Hz. `serial` carries new console text with its offset. `status` reports run-state changes. On connect, the stream starts with the status, the whole console log and the latest state. |
| `GET /api/history?since=<vtime>` | Sampled time series for the charts. |
| `GET /api/serial?since=<offset>` | Console output from an offset. |
| `POST /api/serial` `{"line": "."}` | Send a line to the firmware. The limit is 200 characters, with no CR. |
| `POST /api/set` `{"path", "property", "value"}` | `qom-set` on a scalar property. Only paths under `/machine/` and `/objects/` are allowed. |
| `POST /api/control` `{"action": ...}` | The actions are `pause`, `resume`, `reset`, `speed` (with `"speed": 2` or `"max"`) and `restart`. A restart can take `"eeprom"` (`config`, `keep`, `blank` or `corrupt`), `"config"` (NvmConfig fields) and `"board"` (board properties). |
| `GET /api/batteries` | The abstract battery list: model, types, and per battery its id, type, path, whether it is inserted and its properties. |
| `POST /api/batteries` `{"action", "id", ...}` | The actions are `insert`, `eject`, `set` (with `properties`), `add` (with `type` and `properties`; QOM model only) and `remove`. |

Speed pacing uses QMP `stop` and `cont`. The server keeps the virtual time
at *speed × wall time*. If the emulation falls more than 0.5 s behind, the
server takes the current time as the new reference instead of catching
up.

## Security

The dashboard controls an emulator and runs no code from requests. It is
still locked down:

- It binds to 127.0.0.1 by default.
- It rejects requests whose Host header is not a loopback name with the
  right port. This blocks DNS rebinding.
- POST requests must be `Content-Type: application/json`. This forces a
  CORS preflight, which the server never answers, so other web pages
  cannot drive it.
- Request bodies are limited to 64 KiB.
- Responses carry these headers:
  - `Content-Security-Policy: default-src 'self'`, so there are no inline
    scripts or styles;
  - `X-Content-Type-Options: nosniff`;
  - `Referrer-Policy: no-referrer`;
  - `frame-ancestors 'none'`.
