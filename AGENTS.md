# AGENTS.md — Thermoshift

Notes for contributors and coding agents. Work in small phases; each phase
ends with green tests and is shippable on its own.

## Architecture

- Single HA custom integration at `custom_components/thermoshift/`.
- **Pure logic does not import `homeassistant`.** Price adapters' parsing,
  resampling, planners, the thermal model and the cost model take plain data
  (dicts, dataclasses, aware datetimes) so they are unit-testable anywhere,
  including on Windows without the HA test harness. Only the thin HA glue
  (`__init__.py`, `config_flow.py`, `controller.py`, entity platforms) imports
  HA.
- `custom_components/thermoshift/__init__.py` imports HA only under
  `TYPE_CHECKING` or inside functions: Python runs it on every submodule
  import, so a top-level HA import would break the pure-logic tests.
- The planner sees only `list[PriceSlot]`, never the source entity.
- `PriceSlot` times are aware **UTC**; convert to local only for calendar-day
  logic. (Aware datetimes sharing one `ZoneInfo` subtract as wall-clock time,
  which is wrong across DST.)
- `price_source/`: the config flow calls `detect(state)`, which tries adapters
  in priority order (`dynamic_energy_prices`, then `generic_list`), shows the
  preview and stores `detection.config` (auto-detected settings resolved, so
  runtime reads exactly what the user approved). Runtime does
  `build_adapter(config, hass_tz)` once and `read_slots(adapter, state)` on
  each state change. Error `code`s are the config-flow error keys;
  `sensor_unavailable` is transient (keep the last plan until it is stale).
- Items with a `None` price or start become gaps; only malformed values raise.

## Design rules

- **Sensor- and device-agnostic.** Every input is chosen by the user in the
  config flow: any price sensor with a list of future prices, any `weather`
  entity, any `climate` entity as a zone, and optional sensors (indoor
  temperature, heating power or energy, backup heater). Never hard-code an
  entity, brand or integration; a new price format is a new adapter.
- **Only room setpoints are written.** Thermoshift never writes to a heat
  pump's own controls (heating-curve shift, flow temperature, quiet mode, DHW).
  Those are often managed by the manufacturer or a third-party optimiser, and
  two controllers on the same knob fight each other.
- **Emitter type is per zone** (`underfloor` / `radiators`): many homes mix
  underfloor heating downstairs with radiators upstairs.
- **Quiet / low-noise modes are the user's policy.** A later planner may read
  "reduced capacity hours" as a constraint; Thermoshift never switches them.
- Heat source is stored in the entry (`heat_source: heat_pump`) even though
  only heat pumps are supported, so hybrid / gas boiler need no migration.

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
