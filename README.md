# Thermoshift

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

A Home Assistant custom integration that moves heating away from the most
expensive hours of a dynamic electricity tariff. It lowers room setpoints
during the daily price peak and restores them gradually afterwards. It runs
locally, needs no subscription or cloud account of its own, and works with
your own `climate` entities and price sensor.

> **Status: early development.** Peak setback works and is covered by
> automated tests, but it has had little use in real homes. Watch your
> thermostats and heat pump for the first days. Savings are not measured or
> reported yet.

> **Run only one price optimiser.** If something else already lowers your
> setpoints by electricity price (a feature of your thermostat or heat pump
> app, or your own automation), the two add up and rooms get much colder than
> either intends. Turn the other one off, or finish setup in
> [observe-only mode](#observe-only-mode).

## Requirements

- Home Assistant 2025.11 or newer, with °C as the unit system.
- A **full-electric heat pump**. Hybrid heat pumps and gas boilers are
  planned for later.
- A price sensor in euro (`EUR/kWh`, `EUR/MWh` or `ct/kWh`) that lists
  **upcoming** prices in an attribute. A sensor with only the current price is
  not enough.
- One or more room thermostats or radiator valves with a single target
  temperature, used in `heat` mode.

## Installation (HACS)

1. HACS → Integrations → ⋮ → Custom repositories → add this repository as
   an *Integration*.
2. Install **Thermoshift** and restart Home Assistant.
3. Settings → Devices & services → Add integration → *Thermoshift*.

## Setup

1. **Price sensor.** Thermoshift detects the format and shows a preview (time
   range, lowest and highest price). Check it before you continue. If the
   sensor isn't recognised but has a list attribute, you can tell it which
   keys hold the start time and the price.
2. **Optional inputs.** A *comfort schedule* (a `schedule` helper) limits
   setbacks to the hours it is on. It doesn't set temperatures. Without one,
   any hour may be set back. Weather, power sensor and backup heater can be
   selected but are **not used yet**.
3. **Zones.** Add each thermostat Thermoshift may set back. After each one,
   add another zone or finish: either start controlling, or finish in
   [observe-only mode](#observe-only-mode). Pick room thermostats only,
   never a control for your heat pump's heating curve or flow temperature.

Unless you finish in observe-only mode, Thermoshift controls the zones as soon
as setup finishes. Everything can be changed later under *Configure*.

## Observe-only mode

Finish setup in observe-only mode, or turn on
`switch.thermoshift_observe_only` later, to see what Thermoshift would do
without letting it set any thermostat. Use it to try the settings first, or to
compare its plan with another optimiser.

- The plan, strategy and peak entities work as usual. The strategy sensor says
  `setback` during a peak although nothing is set; automations can check its
  `observe_only` attribute.
- Each zone's offset sensor shows what the plan **asks for**, not what was set,
  with the attribute `observe_only: true`. These values are in the sensor's
  history too. In control mode the actual setpoint can differ, for example
  because changes are spaced out and recovery is gradual.
- Turning it on during a setback of Thermoshift's own puts those zones back on
  their own setpoint at once, as disabling does. A zone that is off, away or
  has its window open is restored when it is active again.
- The offset starts from what the thermostat shows now. If another optimiser
  has already lowered it, Thermoshift's offset comes on top.

## How it works

Each day, Thermoshift picks the most expensive hours (2 hours in one window by
default). A day whose peak is barely above its average price gets no setback.
During the peak it lowers each zone's own setpoint, then raises it again step
by step, so the heat pump doesn't boost to catch up.

With the defaults, a zone at 21 °C and a peak from 17:00 to 19:00:

| Time | Setpoint |
|---|---|
| 17:00 | 19.0 °C |
| 19:00 | 19.5 °C |
| 19:30 | 20.0 °C |
| 20:00 | 20.5 °C |
| 20:30 | 21.0 °C |

*Your* setpoint stays in charge: change it (by hand or with your own
automation) while no setback is running, and later setbacks start from the new
value.

### Settings

| Setting | Default | Meaning |
|---|---|---|
| Setback | 2.0 °C | How far the setpoint drops (0.5–4). With underfloor heating, try 1 °C. |
| Peak hours per day | 2 | 1–6 hours. |
| One continuous peak window | on | Off: the most expensive blocks anywhere in the day. |
| Only during comfort hours | on | Needs a comfort schedule. |
| Minimum price difference | 0.02 EUR/kWh | No setback if the peak is less than this above the day average. |
| Time between setpoint changes | 30 min | 15, 30 or 60 minutes: the blocks in which peaks and recovery steps are planned. Writes to a thermostat are at least about 30 minutes apart (60 with the 60-minute setting), so 15 doesn't make recovery faster. |
| Recovery step | 0.5 °C | Rise per interval after the peak. |
| Pre-heat before the peak | off | Slightly warmer in cheaper time just before the peak. A pre-heat smaller than the thermostat's step has no effect. |
| Lowest setpoint (per zone) | 17 °C | A setback never goes below this, or below your setpoint if that is lower. |

### When Thermoshift leaves a zone alone

- The thermostat is off, unavailable, or in any mode other than `heat`. This
  includes `auto`, where the device follows its own schedule.
- It is in an away, holiday or frost-protection preset.
- Its window sensor (optional) is open.
- The zone is marked *never set back*.
- **Manual override:** the setpoint changes during a setback, recovery or
  pre-heat.
  Your value is kept until the event, including recovery, is over, and then
  becomes the new normal. A thermostat's own schedule switching at that time
  looks the same as a manual change.

If prices go missing, setbacks that were already decided still finish, no new
ones are planned, and Home Assistant shows a repair issue after a while.

Disabling or deleting the integration puts zones back on their own setpoint.
A thermostat that is off, away or unreachable at that moment isn't restored, so
check it by hand.

## Entities

| Entity | Description |
|---|---|
| `switch.thermoshift_enabled` | Off: every zone goes back to its own setpoint. |
| `switch.thermoshift_observe_only` | On: show what it would do without setting thermostats. |
| `sensor.thermoshift_strategy` | `normal`, `setback`, `recovery`, `preheat`, `fallback` (no prices) or `disabled`. Attributes: next peak, `observe_only` and the `plan` for 24 hours. |
| `sensor.thermoshift_activity` | Number of adjustments today (real, and in observe-only mode also what the plan asked for). Attributes: `today` (every adjustment) and `days` (the last 30 days). See [Activity](#activity). |
| `binary_sensor.thermoshift_peak_active` | On during a peak window, also while Thermoshift is switched off. |
| `sensor.thermoshift_<zone>_offset` | Offset from the zone's own setpoint, with status and target as attributes. |
| `binary_sensor.thermoshift_<zone>_manual_override` | On while a manual change is being respected. |

`<zone>` comes from the thermostat's name.

*Peak active* is useful in your own automations:

```yaml
automation:
  - alias: Pause the dishwasher during the price peak
    triggers:
      - trigger: state
        entity_id: binary_sensor.thermoshift_peak_active
        to: "on"
    actions:
      - action: switch.turn_off
        target:
          entity_id: switch.dishwasher
```

## Activity

Thermoshift keeps a record of what it did, for about five weeks, and it
survives restarts. In observe-only mode the record holds what it **would** have
set.

- **Logbook:** every setpoint change appears on the thermostat's logbook page
  and in the Home Assistant logbook, for example *Thermoshift set 19.0 °C
  (setback, was 21.0 °C)*. It is also an event, `thermoshift_adjustment`, that
  automations can use.
- **`sensor.thermoshift_activity`:** `today` lists each adjustment (time,
  thermostat, `setback`, `recovery`, `preheat`, `normal` (back to the schedule),
  `fallback`, `excluded` or `restore`, old and new setpoint, and `observed`); `days` has, for each of the last 30 days, the
  number of adjustments and the minutes the plan was in a peak (counted per
  cycle, so approximate). These attributes are not stored in the recorder's
  history.
- In observe-only mode an entry is added when what the plan asks for changes,
  not when someone else moves a setpoint. Taking back an earlier setback is a
  real change and is recorded as such. Only changes seen while Thermoshift runs
  are recorded.
- A write that failed is not recorded (its successful retry is, unless Home
  Assistant restarted in between), and neither is a repeat of a write that the
  device hasn't confirmed yet.

## Actions

| Action | Description |
|---|---|
| `thermoshift.replan` | Read prices again and update everything now. |
| `thermoshift.pause_zone` | Put zones back on their own setpoint for a duration (1 minute to 30 days). |
| `thermoshift.resume_zone` | End a pause early. A running setback may wait until the next allowed write (about 30 minutes, or 60 with the 60-minute setting). |

```yaml
action: thermoshift.pause_zone
data:
  entity_id: climate.living_room
  duration:
    hours: 3
```

## Price sensor formats

Detected automatically:

- an `hourly_prices` attribute with `start_iso`, `end_iso` and `price`;
- any attribute holding a list with a start time (`start`, `startsAt`,
  `from`, `time`, …) and a price (`price`, `total`, `value`, …). The end time
  is optional. Slots of 15 or 60 minutes both work.

If your source looks different, a template sensor can convert it. Replace the
source entity, attribute and key names with yours; `start` must be a date and
time, preferably with a UTC offset.

```yaml
template:
  - sensor:
      - name: Electricity prices for Thermoshift
        unit_of_measurement: EUR/kWh
        state: "{{ states('sensor.my_current_price') }}"
        attributes:
          prices: >
            {% set out = namespace(rows=[]) %}
            {% for row in state_attr('sensor.my_price_source', 'forecast') or [] %}
              {% set out.rows = out.rows + [{'start': row.datetime | string, 'price': row.price}] %}
            {% endfor %}
            {{ out.rows }}
```

## Good to know

- A setback saves money only if the energy is made up at cheaper times and the
  heat pump doesn't switch on its resistive backup heater while recovering.
  Thermoshift doesn't monitor the backup heater yet, so check it yourself.
- Thermoshift only changes room setpoints. It never touches the heating curve,
  flow temperature, quiet mode or hot water.

## Troubleshooting

Settings → Devices & services → Thermoshift → ⋮ → **Download diagnostics**,
and attach the file to an
[issue](https://github.com/gokhancelik/thermoshift/issues).

**Read the file before you post it.** It contains your configuration, entity
ids (which often include room or person names), thermostat setpoints, room
temperatures, modes and presets, window states, schedule times, your time zone,
the prices and the plan, plus the system information Home Assistant adds to
every diagnostics file (such as installed custom integrations). Of the price
sensor, attribute and key names, prices and times are copied; other values
show just their type.

## Removal

Settings → Devices & services → Thermoshift → ⋮ → Delete, then
remove it in HACS.

## Development

```bash
pip install -r requirements_test.txt
pytest -v
```

## License

MIT
