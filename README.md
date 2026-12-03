# Thermoshift

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

A Home Assistant custom integration that shifts heating to the cheapest hours
of a dynamic electricity tariff without losing comfort. It runs locally, needs
no subscription or cloud account, and works with any `climate` entity and any
price sensor that exposes future prices.

> **Status: in development.** Nothing is functional yet; this is the project
> scaffold. The first usable mode will be *Peak setback*: lower the setpoint
> during the most expensive hours of the day and restore it gradually
> afterwards.

## Scope

The first releases target a **full-electric heat pump** only. Hybrid heat
pumps and gas boilers are planned for later.

Prices must be in euro (`EUR/kWh`, `EUR/MWh` or `ct/kWh`) and the sensor must
expose a list of upcoming prices, not only the current one.

## Installation (HACS)

1. HACS → Integrations → ⋮ → Custom repositories → add this repository as
   an *Integration*.
2. Install **Thermoshift** and restart Home Assistant.
3. Settings → Devices & services → Add integration → *Thermoshift*.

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
