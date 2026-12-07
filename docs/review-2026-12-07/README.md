# Artifact review, 7 December 2026: fixes not yet applied

AI-generated review notes, not verified by a human.

Three public artifacts were created on the evening of 6 December by a
different Claude account (docs metadata: creator account `15a08fb3-…`).
The account this session uses can read them, but it cannot edit or republish
them:

| Artifact | URL | Error when writing |
|---|---|---|
| Li-ion Charger Firmware: Requirements Specification (Claude Doc) | https://claude.ai/artifact/KAYLqmc8juVKTR729YW4gr | "can view this doc, but not comment on it or edit it" |
| li-charger Mock Hardware | https://claude.ai/artifact/Qxk3vcyxUCK9FNiKSmZMh8 | publish: HTTP 403 "not a writer" |
| Charger Bench Demo (film) | https://claude.ai/artifact/QoyCC4Qru2NnD9wXWvyjYD | database writes: 404 "not found" |

Their corrections are kept here until they can be applied:

- **Mock Hardware.** Already fixed in the source, `docs/architecture.html`
  (the live page was identical to it before the fix). It only needs
  republishing.
- **Requirements Specification.** See [spec-doc.md](spec-doc.md).
- **Charger Bench Demo.** See [film.md](film.md).

Found outside the artifacts while checking them (since fixed in the working tree, not yet committed):

- `README.md:124` labels the BY255 as D1. The BOM and schematic say D2.
- `README.md:355` gives li-charger 214 passed / 69 / 18, which adds up to
  301 of 302 tests. Two clean runs show 215 passed. 214 comes from a run
  where `test_full_cycle[3S]` hit a load timeout.
- `tests/test_faults.py::test_output_short_reported_as_undervolt` is a strict
  xfail that assumes a short is always reported as "Overvolt". In one review
  run the same fault was reported as "Undervolt", so the test can XPASS and
  fail by chance.
- `tests/safety/requirements.py` uses CFG-001 for "Reject unsafe
  configuration", which is the spec's CFG-002.
