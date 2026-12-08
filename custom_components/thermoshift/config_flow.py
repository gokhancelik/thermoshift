"""Config and options flows for Thermoshift.

Setup: price sensor (auto-detected with a preview; manual mapping when the
format isn't recognised) -> optional inputs (weather, comfort schedule, power
and backup-heater sensors) -> one or more zones.

Options: planner settings, inputs, price sensor, add / edit / remove zones.
The options flow stores the full configuration in ``entry.options`` (which
wins over ``entry.data``, see ``settings.parse_entry``); saving reloads the
entry, which continues from its stored state.

Validation and data shaping live in the pure ``flow_helpers`` module.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import tzinfo
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .const import CONF_HEAT_SOURCE, CONF_START_OBSERVE_ONLY, DEFAULT_HEAT_SOURCE, DOMAIN, NAME
from .flow_helpers import (
    DEFAULT_MAX_PREHEAT_DELTA,
    DEFAULT_MIN_TEMP,
    can_map,
    guess_mapping,
    UNIT_AUTO,
    UNIT_OPTIONS,
    detect_price_sensor,
    list_attributes,
    manual_adapter,
    planner_defaults,
    price_preview,
    validate_planner,
    zone_error,
    zone_from_input,
    zone_label,
    zone_warning,
)
from .price_source import RawState
from .price_source import Detection
from .settings import (
    CONF_BACKUP_HEATER_ENTITY,
    CONF_CLIMATE_ENTITY,
    CONF_EMITTER_TYPE,
    CONF_EXCLUDED,
    CONF_MAX_PREHEAT_DELTA,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
    CONF_PRICE_ADAPTER,
    CONF_PRICE_ENTITY,
    CONF_RECOVERY_INTERVAL,
    CONF_SCHEDULE_ENTITY,
    CONF_WEATHER_ENTITY,
    CONF_WINDOW_ENTITY,
    CONF_ZONES,
    EMITTER_RADIATORS,
    EMITTER_UNDERFLOOR,
)

INPUT_KEYS = (CONF_WEATHER_ENTITY, CONF_SCHEDULE_ENTITY, CONF_POWER_ENTITY, CONF_BACKUP_HEATER_ENTITY)


def _entity(domain: str | list[str], **kwargs: Any) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain, **kwargs))


def _number(minimum: float, maximum: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum, max=maximum, step=step, unit_of_measurement=unit,
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _select(options: list[str], translation_key: str | None = None) -> selector.SelectSelector:
    config = selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.DROPDOWN)
    if translation_key:
        config["translation_key"] = translation_key
    return selector.SelectSelector(config)


PRICE_SCHEMA = vol.Schema({vol.Required(CONF_PRICE_ENTITY): _entity("sensor")})

INPUTS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_WEATHER_ENTITY): _entity("weather"),
        vol.Optional(CONF_SCHEDULE_ENTITY): _entity("schedule"),
        vol.Optional(CONF_POWER_ENTITY): _entity("sensor", device_class=["power", "energy"]),
        vol.Optional(CONF_BACKUP_HEATER_ENTITY): _entity(["binary_sensor", "switch", "sensor", "input_boolean"]),
    }
)

PLANNER_SCHEMA = vol.Schema(
    {
        vol.Required("setback_delta"): _number(0.5, 4.0, 0.5, "°C"),
        vol.Required("peak_hours_per_day"): _number(1, 6, 0.25, "h"),
        vol.Required("contiguous"): selector.BooleanSelector(),
        vol.Required("only_during_comfort"): selector.BooleanSelector(),
        vol.Required("min_price_difference"): _number(0, 0.5, 0.01, "EUR/kWh"),
        vol.Required(CONF_RECOVERY_INTERVAL): _select(["15", "30", "60"], "recovery_interval"),
        vol.Required("recovery_step"): _number(0.25, 2.0, 0.25, "°C"),
        vol.Required("preheat_before_peak"): selector.BooleanSelector(),
        vol.Required("preheat_delta"): _number(0, 2.0, 0.5, "°C"),
        vol.Required("preheat_minutes"): _number(0, 180, 15, "min"),
    }
)


def _zone_schema(*, optional_climate: bool = False) -> vol.Schema:
    climate = vol.Optional(CONF_CLIMATE_ENTITY) if optional_climate else vol.Required(CONF_CLIMATE_ENTITY)
    fields: dict[Any, Any] = {
        climate: _entity("climate"),
        vol.Required(CONF_EMITTER_TYPE, default=EMITTER_RADIATORS): _select(
            [EMITTER_RADIATORS, EMITTER_UNDERFLOOR], "emitter_type"
        ),
        vol.Required(CONF_MIN_TEMP, default=DEFAULT_MIN_TEMP): _number(5, 25, 0.5, "°C"),
        vol.Required(CONF_MAX_PREHEAT_DELTA, default=DEFAULT_MAX_PREHEAT_DELTA): _number(0, 3, 0.5, "°C"),
        vol.Optional(CONF_WINDOW_ENTITY): _entity("binary_sensor"),
        vol.Required(CONF_EXCLUDED, default=False): selector.BooleanSelector(),
    }
    return vol.Schema(fields)


def _used_elsewhere(hass: HomeAssistant, entry_id: str | None) -> list[str]:
    """Climate entities controlled by other Thermoshift entries."""
    used: list[str] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == entry_id:
            continue
        for zone in {**entry.data, **entry.options}.get(CONF_ZONES, []):
            used.append(zone[CONF_CLIMATE_ENTITY])
    return used


def _apply_inputs(config: dict[str, Any], user_input: dict[str, Any]) -> None:
    for key in INPUT_KEYS:
        # A cleared field is stored as None: options win over entry.data, so
        # dropping the key would bring back the value chosen during setup.
        config[key] = user_input.get(key) or None


class _Steps:
    """Steps shared by the config and options flows."""

    hass: HomeAssistant
    _config: dict[str, Any]
    _price_entity: str | None = None
    _detection: Detection | None = None

    @property
    def _tz(self) -> tzinfo:
        return dt_util.get_default_time_zone()

    async def _async_price_done(self) -> ConfigFlowResult:
        raise NotImplementedError

    async def _async_handle_price(self, user_input: dict[str, Any] | None, step_id: str) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._price_entity = user_input[CONF_PRICE_ENTITY]
            state = self.hass.states.get(self._price_entity)
            detection, error = detect_price_sensor(state, dt_util.utcnow(), self._tz)
            if detection is not None:
                self._detection = detection
                return await self.async_step_price_confirm()
            if state is not None and can_map(error, state.attributes):
                return await self.async_step_price_manual()
            errors["base"] = error or "invalid_price_data"
        suggested = {CONF_PRICE_ENTITY: self._price_entity or self._config.get(CONF_PRICE_ENTITY)}
        return self.async_show_form(  # type: ignore[attr-defined, no-any-return]
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(PRICE_SCHEMA, suggested),  # type: ignore[attr-defined]
            errors=errors,
        )

    async def async_step_price_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Map a price list that auto-detection doesn't understand."""
        assert self._price_entity is not None
        state = self.hass.states.get(self._price_entity)
        attributes = list_attributes(state.attributes) if state is not None else []
        if not attributes:
            return self.async_abort(reason="price_sensor_changed")  # type: ignore[attr-defined, no-any-return]
        errors: dict[str, str] = {}
        if user_input is not None:
            adapter = replace(manual_adapter(user_input), naive_tz=self._tz)
            detection, error = detect_price_sensor(state, dt_util.utcnow(), self._tz, adapter)
            if detection is not None:
                self._detection = detection
                return await self.async_step_price_confirm()
            errors["base"] = error or "invalid_price_data"
        schema = vol.Schema(
            {
                vol.Required("attribute"): _select(attributes),
                vol.Required("start_key"): selector.TextSelector(),
                vol.Optional("end_key"): selector.TextSelector(),
                vol.Required("price_key"): selector.TextSelector(),
                vol.Required("unit", default=UNIT_AUTO): _select([UNIT_AUTO, *UNIT_OPTIONS], "unit"),
            }
        )
        return self.async_show_form(  # type: ignore[attr-defined, no-any-return]
            step_id="price_manual",
            data_schema=self.add_suggested_values_to_schema(  # type: ignore[attr-defined]
                schema, user_input or guess_mapping(state.attributes)
            ),
            errors=errors,
            description_placeholders={"entity_id": self._price_entity},
        )

    async def async_step_price_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._detection is not None and self._price_entity is not None
        if user_input is not None:
            self._config[CONF_PRICE_ENTITY] = self._price_entity
            self._config[CONF_PRICE_ADAPTER] = self._detection.config
            return await self._async_price_done()
        return self.async_show_form(  # type: ignore[attr-defined, no-any-return]
            step_id="price_confirm",
            description_placeholders={
                "entity_id": self._price_entity,
                **price_preview(self._detection, dt_util.utcnow(), self._tz),
            },
        )

    def _zone_form(
        self, step_id: str, user_input: dict[str, Any] | None, errors: dict[str, str], *,
        suggested: dict[str, Any] | None = None, optional_climate: bool = False,
    ) -> ConfigFlowResult:
        schema = _zone_schema(optional_climate=optional_climate)
        values = user_input if user_input is not None else (suggested or {})
        return self.async_show_form(  # type: ignore[attr-defined, no-any-return]
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, values),  # type: ignore[attr-defined]
            errors=errors,
        )

    _pending_zone: dict[str, Any] | None = None
    _pending_warning: str | None = None
    _zone_origin: str = "zone"

    def _validate_zone(
        self, user_input: dict[str, Any], others: list[dict[str, Any]], entry_id: str | None,
        *, unchanged: bool = False,
    ) -> tuple[dict[str, Any], dict[str, str], str | None]:
        """Shape a zone; return it with hard errors and a soft warning.

        ``unchanged``: editing a zone without changing its thermostat, so its
        current state (offline, off) doesn't matter.
        """
        zone = zone_from_input(user_input)
        entity_id = zone[CONF_CLIMATE_ENTITY]
        state = self.hass.states.get(entity_id)
        if unchanged:
            state = RawState(entity_id, "heat", {"temperature": 20})  # skip state checks
        error = zone_error(zone, state, others, _used_elsewhere(self.hass, entry_id))
        if error or state is None:
            return zone, {"base": error or "entity_not_found"}, None
        return zone, {}, zone_warning(state)

    async def _async_accept_zone(self, zone: dict[str, Any]) -> ConfigFlowResult:
        raise NotImplementedError

    async def _async_zone_checked(
        self, zone: dict[str, Any], warning: str | None, origin: str
    ) -> ConfigFlowResult:
        if warning is None:
            return await self._async_accept_zone(zone)
        self._pending_zone, self._pending_warning = zone, warning
        self._zone_origin = origin
        return self.async_show_form(  # type: ignore[attr-defined, no-any-return]
            step_id="zone_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): selector.BooleanSelector()}),
            errors={"base": warning},
            description_placeholders={"entity_id": zone[CONF_CLIMATE_ENTITY]},
        )

    async def async_step_zone_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The thermostat looked odd: add it anyway, or go back and pick another."""
        zone = self._pending_zone
        assert zone is not None
        if user_input is not None and user_input.get("confirm"):
            self._pending_zone = None
            return await self._async_accept_zone(zone)
        origin = self._zone_origin
        return self._zone_form(
            origin, None, {},
            suggested=zone,
            optional_climate=origin == "zone" and bool(getattr(self, "_zones", [])),
        )


class ThermoshiftConfigFlow(_Steps, ConfigFlow, domain=DOMAIN):
    """Set up Thermoshift."""

    VERSION = 1

    def __init__(self) -> None:
        self._config: dict[str, Any] = {CONF_HEAT_SOURCE: DEFAULT_HEAT_SOURCE}
        self._zones: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ThermoshiftOptionsFlow:
        return ThermoshiftOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS:
            # Setback, floor and step settings are all in °C.
            return self.async_abort(reason="celsius_only")
        return await self._async_handle_price(user_input, "user")

    async def _async_price_done(self) -> ConfigFlowResult:
        return await self.async_step_inputs()

    async def async_step_inputs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            for key in INPUT_KEYS:
                if user_input.get(key):
                    self._config[key] = user_input[key]
            return await self.async_step_zone()
        return self.async_show_form(step_id="inputs", data_schema=INPUTS_SCHEMA)

    async def async_step_zone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add a zone; once one exists, leaving the thermostat empty goes back."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_CLIMATE_ENTITY) and self._zones:
                return await self.async_step_zone_menu()
            zone, errors, warning = self._validate_zone(user_input, self._zones, None)
            if not errors:
                return await self._async_zone_checked(zone, warning, "zone")
        return self._zone_form("zone", user_input, errors, optional_climate=bool(self._zones))

    async def _async_accept_zone(self, zone: dict[str, Any]) -> ConfigFlowResult:
        self._zones.append(zone)
        return await self.async_step_zone_menu()

    async def async_step_zone_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """After each zone: add another or finish.

        A menu, not a checkbox on the zone form: backing out of an unwanted
        zone form by closing the dialog would discard the whole setup.
        """
        names = []
        for zone in self._zones:
            state = self.hass.states.get(zone[CONF_CLIMATE_ENTITY])
            name = state.attributes.get("friendly_name") if state else None
            names.append(f"- {name or zone[CONF_CLIMATE_ENTITY]}")
        return self.async_show_menu(
            step_id="zone_menu",
            menu_options=["finish", "finish_observe", "zone"],
            description_placeholders={"zones": "\n".join(names)},
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self._create()

    async def async_step_finish_observe(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Finish without ever touching a thermostat (e.g. another optimiser runs)."""
        return self._create(observe_only=True)

    def _create(self, *, observe_only: bool = False) -> ConfigFlowResult:
        data = {**self._config, CONF_ZONES: self._zones}
        if observe_only:
            data[CONF_START_OBSERVE_ONLY] = True
        return self.async_create_entry(title=NAME, data=data)


class ThermoshiftOptionsFlow(_Steps, OptionsFlow):
    """Change Thermoshift's settings after setup."""

    def __init__(self) -> None:
        self._editing: int | None = None

    @property
    def _cfg(self) -> dict[str, Any]:
        if not hasattr(self, "_config"):
            entry = self.config_entry
            self._config = {**entry.data, **entry.options}
            self._config[CONF_ZONES] = [dict(z) for z in self._config.get(CONF_ZONES, [])]
        return self._config

    def _save(self) -> ConfigFlowResult:
        return self.async_create_entry(data=self._cfg)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = ["planner", "inputs", "price", "add_zone"]
        if self._cfg[CONF_ZONES]:
            menu += ["edit_zone", "remove_zones"]
        return self.async_show_menu(step_id="init", menu_options=menu)

    # --- planner / inputs / price ---------------------------------------------------------

    async def async_step_planner(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            values, error = validate_planner(user_input)
            if error is None:
                self._cfg.update(values)
                return self._save()
            errors["base"], message = "invalid_planner_options", error
        current = user_input or {**planner_defaults(self._cfg)}
        current[CONF_RECOVERY_INTERVAL] = str(current[CONF_RECOVERY_INTERVAL])
        return self.async_show_form(
            step_id="planner",
            data_schema=self.add_suggested_values_to_schema(PLANNER_SCHEMA, current),
            errors=errors,
            description_placeholders={"error": message},
        )

    async def async_step_inputs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            _apply_inputs(self._cfg, user_input)
            return self._save()
        suggested = {key: self._cfg.get(key) for key in INPUT_KEYS}
        return self.async_show_form(
            step_id="inputs", data_schema=self.add_suggested_values_to_schema(INPUTS_SCHEMA, suggested)
        )

    async def async_step_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._cfg  # noqa: B018 - load the current config first
        return await self._async_handle_price(user_input, "price")

    async def _async_price_done(self) -> ConfigFlowResult:
        return self._save()

    # --- zones -------------------------------------------------------------------------

    def _zone_names(self) -> dict[str, str]:
        names = {}
        for index, zone in enumerate(self._cfg[CONF_ZONES]):
            state = self.hass.states.get(zone[CONF_CLIMATE_ENTITY])
            name = state.attributes.get("friendly_name") if state is not None else None
            names[str(index)] = zone_label(zone, name)
        return names

    async def async_step_add_zone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            zone, errors, warning = self._validate_zone(
                user_input, self._cfg[CONF_ZONES], self.config_entry.entry_id
            )
            if not errors:
                self._editing = None
                return await self._async_zone_checked(zone, warning, "add_zone")
        return self._zone_form("add_zone", user_input, errors)

    async def _async_accept_zone(self, zone: dict[str, Any]) -> ConfigFlowResult:
        if self._editing is not None:
            self._cfg[CONF_ZONES][self._editing] = zone
        else:
            self._cfg[CONF_ZONES].append(zone)
        return self._save()

    async def async_step_edit_zone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._editing = int(user_input["zone"])
            return await self.async_step_zone_settings()
        options = [selector.SelectOptionDict(value=k, label=v) for k, v in self._zone_names().items()]
        return self.async_show_form(
            step_id="edit_zone",
            data_schema=vol.Schema({vol.Required("zone"): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST)
            )}),
        )

    async def async_step_zone_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._editing is not None
        zones = self._cfg[CONF_ZONES]
        errors: dict[str, str] = {}
        if user_input is not None:
            others = [z for i, z in enumerate(zones) if i != self._editing]
            unchanged = user_input.get(CONF_CLIMATE_ENTITY) == zones[self._editing][CONF_CLIMATE_ENTITY]
            zone, errors, warning = self._validate_zone(
                user_input, others, self.config_entry.entry_id, unchanged=unchanged
            )
            if not errors:
                return await self._async_zone_checked(zone, warning, "zone_settings")
        return self._zone_form(
            "zone_settings", user_input, errors, suggested=zones[self._editing]
        )

    async def async_step_remove_zones(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        names = self._zone_names()
        if user_input is not None:
            remove = {int(i) for i in user_input.get("zones", [])}
            keep = [z for i, z in enumerate(self._cfg[CONF_ZONES]) if i not in remove]
            if not remove:
                errors["base"] = "nothing_selected"
            elif not keep:
                errors["base"] = "no_zones_left"
            else:
                self._cfg[CONF_ZONES] = keep
                return self._save()
        options = [selector.SelectOptionDict(value=k, label=v) for k, v in names.items()]
        return self.async_show_form(
            step_id="remove_zones",
            data_schema=vol.Schema({vol.Required("zones"): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True, mode=selector.SelectSelectorMode.LIST)
            )}),
            errors=errors,
        )

