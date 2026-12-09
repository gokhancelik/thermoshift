# AGENTS.md — Thermoshift

Notes for contributors and coding agents. Work in small phases; each phase
ends with green tests and is shippable on its own.

## Architecture

- Single HA custom integration at `custom_components/thermoshift/`.
- **Pure logic does not import `homeassistant`.** Price adapters' parsing,
  resampling, planners, the thermal model and the cost model take plain data
  (dicts, dataclasses, aware datetimes) so they are unit-testable anywhere,
  including on Windows without the HA test harness. Only the thin HA glue
  (`__init__.py`, `config_flow.py`, `runtime.py`, entity platforms) imports
  HA; `controller/`, `settings.py`, `comfort.py` and `persistence.py` are pure.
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
  `read_slots` turns any other exception into `invalid_price_data`: callers
  only ever handle `PriceSourceError`.
- `planner/`: a `Planner` turns a `PlanRequest` (15-min prices, local tz,
  optional comfort windows) into a `Plan` of per-slot **offsets** (°C relative
  to the zone's own scheduled target) plus `peak_windows`. `targets.compute_target`
  turns an offset into a setpoint and holds the safety bounds (`min_temp`
  floor, max pre-heat above schedule, thermostat step rounding that never
  crosses the scheduled value; offset 0 = untouched).
- `PeakSetbackPlanner` works in blocks of `recovery_interval` (15, 30 or
  60 min, default 30) aligned to **local midnight**: peaks, recovery steps
  and pre-heat all change on block boundaries, so setpoint changes are never
  closer together (heat-pump compressor protection). Selection is per local
  calendar day; a day whose peak isn't `min_price_difference` above the day
  average gets no setback; a new day's window can't start inside the
  previous day's recovery.
- **Stability:** `Plan.days` (per-day `DayDecision`: peaks, pre-heats,
  `complete`) must be passed back as `PlanRequest.previous`; the controller
  persists it across restarts and drops it when planner options change. A
  decision is frozen once one of its windows has started, or once its day
  has begun if it was made from the complete day. Partial-data decisions
  keep being re-made, so short-horizon sensors still find the real peak.
  Past days are pruned once their recovery no longer reaches today.
  `complete` only reflects prices, so the controller must pass comfort
  windows covering at least every whole day in the price horizon.
- Decided windows and recovery continue where prices are missing (steps with
  `price=None`); in other gaps the controller uses the plain schedule.
- Property tests use seeded `random` (no Hypothesis dependency).
- `controller/zone.py` (pure): `ZoneController.evaluate(view, step, now,
  enabled)` returns a `ZoneDecision`; the runtime writes and then calls
  `record_write(value, now, previous)`. Rules: baseline = the thermostat's
  own setpoint while we aren't modifying it; a change while our
  setback/pre-heat is applied is a manual override (zone pauses, the user's
  value becomes the baseline when the plan returns to normal). A write (also
  a failed/timed-out one: devices often apply it anyway) stays pending while
  the device still shows the previous value (late echoes; expires after 1 h
  once the plan no longer wants it). Our value rounded onto a coarser 0.5/1 °C
  grid, or clamped to the device range, is the device's version of our write
  (its step is learned, only if it reports none); anything else is someone
  else's. Back from inactive showing our pending write's old value keeps
  tracking (never adopted). A confirmed write counts for the rate limit from
  when it was sent. A setback must
  never become the baseline. One write per `min_change_interval` minus a
  2 min jitter tolerance (28 min by default), except when disabled; a
  failed write is retried after 5 min; recovery never lowers a setpoint; restores ramp up by `ramp_step`; hands off unless
  `hvac_mode == heat` (not `auto`: device schedules), no away preset, window
  closed. The property test runs late/rounding devices and asserts the
  baseline never drifts.
- `runtime.py` (HA glue): re-plans every 15 min and on state changes of the
  price sensor, window sensors and relevant thermostat attributes; always
  calls the planner with `previous`, also without prices, so decided windows
  continue through a price outage (e.g. after a restart). If the comfort
  schedule can't be read, the last good one is used, or nothing is re-planned.
  Repair issue `prices_unavailable` after 15 min without usable prices.
  Service calls have a timeout; each zone is isolated and retried after 5 min
  on failure. Restore to baselines only when the entry is disabled or removed
  (`async_remove_entry` also deletes the store); a reload continues from the
  store. Inactive zones are restored only if heating with an open window
  (writing in a preset may cancel it). `async_stop` takes the cycle lock, so
  a running cycle's writes are saved before a reload/removal reads them. State lives in `Store` (`thermoshift.<entry_id>`): enabled,
  planner_key, days, zone memories.
- `settings.py` parses entry data + options (options win); `comfort.py`
  turns a `schedule.get_schedule` response into comfort windows for whole
  local days.
- `config_flow.py` (HA glue) + `flow_helpers.py` (pure): setup = price
  sensor (detected with the HA time zone for naive times; preview; manual
  mapping when the sensor has list attributes but isn't recognised) ->
  optional inputs -> zones (after each, a menu: finish or add another; never
  make closing the dialog the way out, that discards the setup). Setup refuses non-°C instances (all settings are
  °C). Hard zone errors: duplicate, used by another entry, missing entity.
  Heuristic warnings (offline, off, no single target, target outside
  5-30 °C or max above 40 °C, i.e. maybe a heat-pump curve/flow control)
  need an explicit "add anyway" (`zone_confirm`); editing a zone without
  changing its thermostat skips them. The options flow (menu: planner,
  inputs, price, add/edit/remove zones) stores the full config in
  `entry.options` (a cleared optional input is stored as `None`, so
  `entry.data` can't bring it back); saving reloads. Zones removed from the
  config are restored from their stored memory (`removed` in the Store),
  retried every 5 min while offline/off or failing, dropped once restored,
  no longer ours, controlled by another entry, or after 24 h. Select option values must be
  translation-key safe (`[a-z0-9_-]`; hassfest checks).
- Entities (HA glue in `switch.py`, `sensor.py`, `binary_sensor.py`; values
  from the pure `views.py`), one service device per entry: `enabled` and
  `observe_only` switches,
  `strategy` enum sensor (attribute `plan`: merged steps for 24 h, not
  recorded), `peak_active` binary sensor (reusable in other automations),
  per zone an `offset` sensor (status/desired/baseline attributes) and an
  `override` binary sensor. Unique ids `<entry_id>_<key>` /
  `<entry_id>_<climate entity>_<key>`; setup removes entities of zones no
  longer configured. Entities refresh on the runtime's dispatcher signal.
  Zone names come from the thermostat's state, else the entity/device
  registry (loaded before integrations at startup), else its object id.
  The runtime keeps planning while disabled (peak entities stay useful);
  `enabled` only gates what zones do.
- Observe-only (persisted, default off): zones are evaluated as disabled (so
  our own setbacks are restored and nothing else is written) and
  `ZoneController.preview`, which changes no memory, supplies the entity
  values. Disabled wins over observing. Setup can finish observing
  (`entry.data[start_observe_only]`, only the default until the Store has the
  switch state), so nothing is ever written first.
- Activity (`activity.py`, pure): `ActivityLog` of `Adjustment`s (real writes,
  recorded after a successful write; in observe mode a record per change of
  the plan's step, `observed=True`; resends of a pending write aren't
  recorded) plus per-day counts and plan peak minutes per local day (an
  interval counts if the plan was in a peak at its start; gaps over 20 min,
  e.g. restarts, aren't counted; split at local midnight). Kept 35 days; the
  entries (detail) are capped at 1000 but the counts aren't. In the Store (`activity`, tolerant loading); each adjustment also
  fires `thermoshift_adjustment` (`logbook.py` describes it). The activity
  sensor carries today's entries and a 30-day summary (unrecorded attributes);
  the dashboard card reads that.
- Services (`services.py`, registered by the first loaded entry, removed
  with the last): `replan`,
  `pause_zone` (climate entities + duration: back to the zone's own setpoint,
  `ZoneStatus.PAUSED`, persisted as `paused_until`, max 30 days),
  `resume_zone` (setbacks then wait for the rate limit). Errors:
  `ServiceValidationError` `not_a_zone` / `zone_not_loaded`.
- Diagnostics: `diagnostics.py` (glue) + `diagnostics_data.py` (pure). Files
  get posted in public issues, so copy by allow-list only: the price sensor
  can be any sensor, so only its shape, times and price values go in (other
  values as their type);
  thermostat attributes are listed explicitly; no entry title or names.
- `README.md` is the user documentation: update it with every behaviour,
  option, entity or action change, and don't describe unbuilt features.
- CI runs the tests and hassfest/HACS validation on every branch push;
  HA-harness tests only run there.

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

- `.github/workflows/test.yaml` — pytest on push/PR (Python 3.13: older Pythons get an HA older than the hacs.json minimum).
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

### v0.2.0

- **Activity record:** every setpoint change Thermoshift makes (or, in
  observe-only mode, would make) is recorded with its zone, status, previous
  and new value, and shown in the Home Assistant logbook.
- New `Activity` sensor: today's adjustments and a 30-day summary (changes and
  peak hours per day), kept across restarts.

### v0.1.0

- Peak setback: lowers each zone's setpoint during the day's most expensive
  hours of a dynamic electricity tariff, then raises it step by step. Optional
  pre-heat and comfort schedule.
- Works with your own `climate` entities and any price sensor that lists
  upcoming prices in euro.
- Setup and options in the UI; manual changes, open windows and away presets
  are respected.
- Switches (enabled, observe only), strategy and peak entities, per-zone offset
  and override entities, actions to replan, pause and resume, and a redacted
  diagnostics download.
- **Observe-only mode** shows what Thermoshift would do without setting any
  thermostat.
- Early development: little real-home use so far, savings are not measured, and
  it should not run next to another price optimiser.

### v0.0.1

- Project scaffold: integration skeleton, placeholder config flow, brand
  icon, CI (pytest, hassfest, HACS).
