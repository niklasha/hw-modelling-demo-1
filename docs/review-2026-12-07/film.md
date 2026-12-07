# Charger Bench Demo (film): corrections

AI review, 7 December 2026, not verified by a human. Evidence was checked
against `third_party/li-charger/li-charger.ino`, `tools/dashboard/static/`,
`tests/test_faults.py` and `tests/test_panel.py`.

The film is an animated mock-up of `tools/dashboard`. All of its content is
in the artifact database:
- `modules/shared.js` holds the dashboard, the signal curves and the timings;
- `modules/scene-*.js` holds the captions and titles;
- `modules/scenes.json` holds the scene descriptions;
- `modules/base.css` holds the styles.

The scenes run on a simulated clock `s` in seconds: open 8–12, insert 12–17,
knobs 17–22, fault 22–27, end from 27.

## What is wrong

1. **The fault is named wrongly.** The film says "ERROR · output short" and
   "Output short detected". li-charger can only print "Overvolt", "Undervolt"
   or "Open circuit" before "ERROR". A short is reported as "Overvolt ERROR",
   because V1 − V2 wraps to about 4294944 mV. That is the project's own
   finding. The real toast is the firmware line with the sub-line "reported
   by the firmware", and the real pill reads "ERROR · Overvolt".
2. **The reaction is invented.** The toast says "MOSFET off after 112 ms.
   Charging stays off until the battery is removed." In fact:
   - DELAY_ERROR is 150 ms. The test bound is 250 ms, and one measurement
     gave 186 ms.
   - The dashboard shows no reaction time.
   - With the short still in place, the firmware returns to "Waiting for
     battery" 2 s later.
   - The current does not spike to 3.3 A: the model isolates the cell, so
     the battery current is 0 at once.
3. **The safety tag is invented.** "15 checks · 1 event logged" should be
   "15 checks · OK" throughout. The short isolates the cell, and the
   monitor stays clean.
4. **The Aux LEDs light up.** li-charger ignores the panel
   (`test_li_charger_leaves_aux_leds_dark`), so Aux 0 and Aux 1 must stay
   dark. The real pot readout is a percentage labelled "ADC2 pot".
5. **The console invents lines.** There is no "Battery detected" line and no
   "I 1006 mA V 3741 mV" line. The real sequence is:
   - "Waiting for battery";
   - "Charging", then "SoC = 20 %";
   - at the fault, a status block with "V      = 4294944mV", then
     "Overvolt ERROR";
   - "Waiting for battery" again 2 s later.
6. **Charging starts too fast.** In the film, charging starts 1.2 s after
   the cell goes in and reaches 1 A 0.25 s later, at 1×. The real check takes
   2 s, and the duty then ramps the current up over about 8 s (one step per
   20 ADC readings).
7. **Small values are off.**

   | Value | Film | Real |
   |---|---|---|
   | OCV at 30 % SoC | 3.68 V | 3.64 V |
   | Pack voltage at 1 A | 3.74 V | about 3.67 V |
   | Duty | 31 % | about 30 % |
   | Temperature | climbs to 25.6 °C | stays at 25.0 °C |
   | Float charge limit | 20 min | 15 min |
   | Error blink | 500/500 ms | 200/200 ms |

8. **Labels differ from the real dashboard.**

   | Film | Dashboard |
   |---|---|
   | "Waiting for battery", "Checking battery" | "Waiting", "Checking" |
   | `t 00:08.00` | `T+ 00:00:08.0` |
   | "Insert cell" | "Insert" |
   | "Supply and panel" | "Supply & panel" |
   | "Remove battery", "Supply off", "OCV offset +0.6 V" | "Battery removal", "Supply lost", "Overvoltage" |
   | "confirm to fire" | "arm, then confirm" |

9. **Titles.**
   - Open: "li-charger bench", with the line "A live dashboard for the
     emulated board, running li-charger v3.2.1".
   - End card: "The emulated li-charger board, live in a browser" in place of
     "Every pin, knob and fault…" (the stuck-gate fault is not on the
     dashboard).
   - End note: "Animated mock-up of tools/dashboard, not a screen recording ·
     December 2026" in place of "Concept mock".
10. **Captions.**
    - insert: "Drop in a cell: after a 2 s check, charging starts and the
      current ramps up."
    - knobs: "Press buttons, turn pots and rescale the charts; li-charger
      ignores the panel."
    - fault: "Short the output: the gate is off within 0.25 s, but the
      firmware reports Overvolt."
11. **Readability.**
    - The toast text is small in the frame. Raise it to 22/18 px.
    - Move the fault camera's `cy` down 20 px, so the last console line
      clears the caption bar.
