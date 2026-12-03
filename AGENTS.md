# AGENTS.md — Thermoshift

The design and phase plan live in
`C:/Projects/future-plans/smart-heating-balance/PLAN.md`. Work phase by phase;
each phase ends with green tests and is shippable on its own.

## Architecture

- Single HA custom integration at `custom_components/thermoshift/`.
- **Pure logic does not import `homeassistant`.** Price adapters' parsing,
  resampling, planners, the thermal model and the cost model take plain data
  (dicts, dataclasses, aware datetimes) so they are unit-testable anywhere,
  including on Windows without the HA test harness. Only the thin HA glue
  (`__init__.py`, `config_flow.py`, `controller.py`, entity platforms) imports
  HA.
- The planner sees only `list[PriceSlot]`, never the source entity.
- Heat source is stored in the entry (`heat_source: heat_pump`) even though
  the MVP supports nothing else, so Phase 6 needs no migration.

## Tests

```bash
pytest -v                       # all; HA-harness tests skip if it is missing
pytest tests/test_<name>.py -v
```

- Mark tests that need the real `hass` fixture with
  `pytestmark = requires_ha` (from `tests/conftest.py`). They are skipped
  locally when `pytest-homeassistant-custom-component` is not installed, and
  always run on CI.
- `tzdata` required on Windows for `ZoneInfo("Europe/Amsterdam")`.
- **Don't install `pytest-aiohttp`** — it causes thread-cleanup errors.
- Never call real thermostats; mock `climate.set_temperature` and assert calls.
- Use `Europe/Amsterdam` fixtures including the DST switch days.

## CI / Validation

- `.github/workflows/test.yaml` — pytest on push/PR (Python 3.12, 3.13).
- `.github/workflows/validate.yaml` — hassfest + HACS validation.
- **hassfest** requires `manifest.json` keys in order: `domain`, `name`, then
  alphabetically. `tests/test_manifest.py` checks this locally.
- **HACS** requires `hacs.json` with `content_in_root: false` and no
  `filename`, a brand icon at `custom_components/<domain>/brand/icon.png`, and
  at least one HACS-relevant GitHub topic (`hacs`, `home-assistant`).
- No linter, formatter, pre-commit, or typechecker configured.

## Release

Same flow as `energy-api-integrations`: release only when a change warrants
it; bump `manifest.json` version, commit, tag `vX.Y.Z`, push, and create the
GitHub release with **only** that version's changelog section below as notes.

## Changelog

### v0.0.1

- Project scaffold: integration skeleton, placeholder config flow, brand
  icon, CI (pytest, hassfest, HACS).
