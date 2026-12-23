"""Config and options flow for Climado.

Every entity field uses a domain/device-class-filtered ``EntitySelector`` (the
Alarmo pattern): the user picks the thermostat, temperature sensors, presence
trackers and occupancy/motion sensors from live lists — no entity IDs are typed
or hardcoded.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .advisory import validate_cost_config
from .const import (
    CONF_ALERT_NOTIFICATIONS,
    CONF_ALERTS_ENABLED,
    CONF_AUTO_WINDOWS,
    CONF_AUX_HEAT_SWITCH,
    CONF_AWAY_DELAY,
    CONF_AWAY_TEMP,
    CONF_BEDROOM_TEMP_SENSOR,
    CONF_CLIMATE_ENTITY,
    CONF_COMFORT_HOME,
    CONF_HEAT_COST,
    CONF_HEATING_ENABLED,
    CONF_LOCAL_FEEDBACK_ENTITY,
    CONF_MAIN_TEMP_SENSOR,
    CONF_NAME,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_OCCUPANCY_ENTITIES,
    CONF_ONPEAK_COAST,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_PREARRIVAL_LEAD,
    CONF_PREARRIVAL_ONLY_IF_ABOVE,
    CONF_PREARRIVAL_TARGET,
    CONF_PRECOOL_DEPTH,
    CONF_PRECOOL_LEAD,
    CONF_PRESENCE_ENTITIES,
    CONF_VACATION_TEMP,
    CONF_WINDOW_CONTACTS,
    CONF_WORKDAY_SENSOR,
    CONF_ZONE_TYPE,
    DEFAULT_AWAY_DELAY,
    DEFAULT_AWAY_TEMP,
    DEFAULT_COMFORT_HOME,
    DEFAULT_NAME,
    DEFAULT_NIGHT_END,
    DEFAULT_NIGHT_START,
    DEFAULT_ONPEAK_COAST,
    DEFAULT_PREARRIVAL_LEAD,
    DEFAULT_PREARRIVAL_ONLY_IF_ABOVE,
    DEFAULT_PREARRIVAL_TARGET,
    DEFAULT_PRECOOL_DEPTH,
    DEFAULT_PRECOOL_LEAD,
    DEFAULT_VACATION_TEMP,
    DOMAIN,
    ELECTRIC_DEFAULTS,
    ELECTRIC_HEAT,
    STRUCTURAL_KEYS,
)
from .cost_config import cost_schema
from .electric_plan import compatible
from .fuel import valid_aux_entity
from .temperature import celsius_supported


def _entity(domain, multiple: bool = False, device_class: str | list[str] | None = None):
    kwargs: dict[str, Any] = {"domain": domain, "multiple": multiple}
    if device_class:
        kwargs["device_class"] = device_class
    return selector.EntitySelector(selector.EntitySelectorConfig(**kwargs))


def _num(minv, maxv, step, unit=None):
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minv,
            max=maxv,
            step=step,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _build_schema(current: dict) -> vol.Schema:
    def dft(key, fallback):
        value = current.get(key, fallback)
        return value if value is not None else vol.UNDEFINED

    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=dft(CONF_NAME, DEFAULT_NAME)): selector.TextSelector(),
            vol.Required(CONF_CLIMATE_ENTITY, default=dft(CONF_CLIMATE_ENTITY, None)): _entity("climate"),
            vol.Optional(CONF_LOCAL_FEEDBACK_ENTITY, default=dft(CONF_LOCAL_FEEDBACK_ENTITY, None)): _entity("climate"),
            vol.Required(CONF_MAIN_TEMP_SENSOR, default=dft(CONF_MAIN_TEMP_SENSOR, None)): _entity("sensor", device_class="temperature"),
            vol.Optional(CONF_BEDROOM_TEMP_SENSOR, default=dft(CONF_BEDROOM_TEMP_SENSOR, None)): _entity("sensor", device_class="temperature"),
            vol.Optional(CONF_PRESENCE_ENTITIES, default=current.get(CONF_PRESENCE_ENTITIES, [])): _entity(["device_tracker", "person"], multiple=True),
            vol.Optional(CONF_OCCUPANCY_ENTITIES, default=current.get(CONF_OCCUPANCY_ENTITIES, [])): _entity("binary_sensor", multiple=True),
            vol.Optional(CONF_WORKDAY_SENSOR, default=dft(CONF_WORKDAY_SENSOR, None)): _entity("binary_sensor"),
            vol.Optional(CONF_AUTO_WINDOWS, default=current.get(CONF_AUTO_WINDOWS, False)): selector.BooleanSelector(),
            vol.Optional(CONF_WINDOW_CONTACTS, default=current.get(CONF_WINDOW_CONTACTS, [])): _entity("binary_sensor", multiple=True, device_class=["door", "window", "opening"]),
            vol.Optional(CONF_HEATING_ENABLED, default=False): selector.BooleanSelector(),
            vol.Optional(CONF_ALERTS_ENABLED, default=True): selector.BooleanSelector(),
            vol.Optional(CONF_ALERT_NOTIFICATIONS, default=True): selector.BooleanSelector(),
            vol.Optional(CONF_AUX_HEAT_SWITCH): _entity("switch"),
            vol.Optional(CONF_OUTDOOR_TEMP_SENSOR): _entity("sensor", device_class="temperature"),
            vol.Optional(CONF_COMFORT_HOME, default=dft(CONF_COMFORT_HOME, DEFAULT_COMFORT_HOME)): _num(10, 33.5, 0.5, "°C"),
            vol.Optional(CONF_AWAY_TEMP, default=dft(CONF_AWAY_TEMP, DEFAULT_AWAY_TEMP)): _num(10, 33.5, 0.5, "°C"),
            vol.Optional(CONF_VACATION_TEMP, default=dft(CONF_VACATION_TEMP, DEFAULT_VACATION_TEMP)): _num(10, 33.5, 0.5, "°C"),
            vol.Optional(CONF_AWAY_DELAY, default=dft(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY)): _num(5, 240, 5, "min"),
            vol.Optional(CONF_NIGHT_START, default=dft(CONF_NIGHT_START, DEFAULT_NIGHT_START)): selector.TimeSelector(),
            vol.Optional(CONF_NIGHT_END, default=dft(CONF_NIGHT_END, DEFAULT_NIGHT_END)): selector.TimeSelector(),
            vol.Optional(CONF_ONPEAK_COAST, default=dft(CONF_ONPEAK_COAST, DEFAULT_ONPEAK_COAST)): _num(0, 6, 0.5, "°C"),
            vol.Optional(CONF_PRECOOL_LEAD, default=dft(CONF_PRECOOL_LEAD, DEFAULT_PRECOOL_LEAD)): _num(0, 240, 15, "min"),
            vol.Optional(CONF_PRECOOL_DEPTH, default=dft(CONF_PRECOOL_DEPTH, DEFAULT_PRECOOL_DEPTH)): _num(0, 6, 0.5, "°C"),
            vol.Optional(CONF_PREARRIVAL_LEAD, default=dft(CONF_PREARRIVAL_LEAD, DEFAULT_PREARRIVAL_LEAD)): _num(0, 360, 15, "min"),
            vol.Optional(CONF_PREARRIVAL_TARGET, default=dft(CONF_PREARRIVAL_TARGET, DEFAULT_PREARRIVAL_TARGET)): _num(10, 30, 0.5, "°C"),
            vol.Optional(CONF_PREARRIVAL_ONLY_IF_ABOVE, default=dft(CONF_PREARRIVAL_ONLY_IF_ABOVE, DEFAULT_PREARRIVAL_ONLY_IF_ABOVE)): _num(10, 40, 0.5, "°C"),
        }
    )


OPTIONAL_DEVICES = (
    CONF_LOCAL_FEEDBACK_ENTITY, CONF_BEDROOM_TEMP_SENSOR, CONF_WORKDAY_SENSOR,
    CONF_AUX_HEAT_SWITCH, CONF_OUTDOOR_TEMP_SENSOR,
)
OPTIONAL_GROUPS = (CONF_PRESENCE_ENTITIES, CONF_OCCUPANCY_ENTITIES, CONF_WINDOW_CONTACTS)


def _suggested(key, current):
    """Omission means clear. Defaults would reinsert a removed picker value."""
    suggestion = {"suggested_value": current[key]} if current.get(key) else {}
    return vol.Optional(key, default=[] if key in OPTIONAL_GROUPS else vol.UNDEFINED,
                        description=suggestion)


def _selection_errors(hass, data, *, fixed=None):
    climate = data.get(CONF_CLIMATE_ENTITY)
    if fixed and fixed != climate:
        return {CONF_CLIMATE_ENTITY: "thermostat_fixed"}
    if climate and data.get(CONF_LOCAL_FEEDBACK_ENTITY) == climate:
        return {CONF_LOCAL_FEEDBACK_ENTITY: "same_feedback_entity"}
    if hass and climate:
        if not celsius_supported(hass, climate):
            return {CONF_CLIMATE_ENTITY: "unsupported_unit"}
        aux = data.get(CONF_AUX_HEAT_SWITCH)
        if aux and not valid_aux_entity(hass, climate, aux):
            return {CONF_AUX_HEAT_SWITCH: "invalid_aux"}
    return {}


def _structural_schema(current: dict) -> vol.Schema:
    """Options-flow schema: only the structural entity pickers.

    Scalar tunables (setpoints, timeouts, rate knobs, night window) are edited as
    config-category number/time entities on the device, so they are intentionally
    omitted here to keep a single source of truth.
    """

    def dft(key, fallback):
        value = current.get(key, fallback)
        return value if value is not None else vol.UNDEFINED

    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=dft(CONF_NAME, DEFAULT_NAME)): selector.TextSelector(),
            vol.Required(CONF_CLIMATE_ENTITY, default=dft(CONF_CLIMATE_ENTITY, None)): _entity("climate"),
            _suggested(CONF_LOCAL_FEEDBACK_ENTITY, current): _entity("climate"),
            vol.Required(CONF_MAIN_TEMP_SENSOR, default=dft(CONF_MAIN_TEMP_SENSOR, None)): _entity("sensor", device_class="temperature"),
            _suggested(CONF_BEDROOM_TEMP_SENSOR, current): _entity("sensor", device_class="temperature"),
            _suggested(CONF_PRESENCE_ENTITIES, current): _entity(["device_tracker", "person"], multiple=True),
            _suggested(CONF_OCCUPANCY_ENTITIES, current): _entity("binary_sensor", multiple=True),
            _suggested(CONF_WORKDAY_SENSOR, current): _entity("binary_sensor"),
            vol.Optional(CONF_AUTO_WINDOWS, default=current.get(CONF_AUTO_WINDOWS, False)): selector.BooleanSelector(),
            _suggested(CONF_WINDOW_CONTACTS, current): _entity("binary_sensor", multiple=True, device_class=["door", "window", "opening"]),
            vol.Optional(CONF_HEATING_ENABLED, default=current.get(CONF_HEATING_ENABLED, False)): selector.BooleanSelector(),
            vol.Optional(CONF_ALERTS_ENABLED, default=current.get(CONF_ALERTS_ENABLED, True)): selector.BooleanSelector(),
            vol.Optional(CONF_ALERT_NOTIFICATIONS, default=current.get(CONF_ALERT_NOTIFICATIONS, True)): selector.BooleanSelector(),
            _suggested(CONF_AUX_HEAT_SWITCH, current): _entity("switch"),
            _suggested(CONF_OUTDOOR_TEMP_SENSOR, current): _entity("sensor", device_class="temperature"),
            vol.Optional("configure_heat_cost", default=False): selector.BooleanSelector(),
        }
    )


def _electric_schema(values, *, setup):
    fields = {
        vol.Required(CONF_NAME, default=values.get(CONF_NAME, "Garage")): selector.TextSelector(),
        vol.Required(
            CONF_WORKDAY_SENSOR, default=values.get(CONF_WORKDAY_SENSOR, vol.UNDEFINED)
        ): selector.EntitySelector(selector.EntitySelectorConfig(
            filter={"integration": "workday", "domain": "binary_sensor"},
        )),
    }
    if setup:
        fields[vol.Required(
            CONF_CLIMATE_ENTITY, default=values.get(CONF_CLIMATE_ENTITY, vol.UNDEFINED)
        )] = selector.EntitySelector(selector.EntitySelectorConfig(
            filter={"integration": "ecobee", "domain": "climate"},
        ))
    return vol.Schema(fields)


def _electric_errors(hass, values):
    errors = {}
    registry = er.async_get(hass)
    if not values[CONF_NAME].strip():
        errors[CONF_NAME] = "missing_name"
    workday = registry.async_get(values[CONF_WORKDAY_SENSOR])
    if (not workday or workday.domain != "binary_sensor"
            or workday.platform != "workday" or workday.disabled_by):
        errors[CONF_WORKDAY_SENSOR] = "invalid_workday"
    if entity_id := values.get(CONF_CLIMATE_ENTITY):
        device = registry.async_get(entity_id)
        if not celsius_supported(hass, entity_id):
            errors[CONF_CLIMATE_ENTITY] = "unsupported_unit"
        elif (not device or device.domain != "climate" or device.platform != "ecobee" or device.disabled_by
              or not compatible(hass.states.get(entity_id), ELECTRIC_DEFAULTS,
                                system_unit=hass.config.units.temperature_unit)):
            errors[CONF_CLIMATE_ENTITY] = "invalid_electric"
    return errors


class ClimadoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial setup flow."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None):
        return self.async_show_menu(step_id="user", menu_options=["comfort", "electric"])

    async def async_step_electric(self, user_input=None):
        errors = {}
        if user_input is not None:
            errors = _electric_errors(self.hass, user_input)
            if not errors:
                return await self._create_zone({**user_input, CONF_ZONE_TYPE: ELECTRIC_HEAT})
        return self.async_show_form(
            step_id="electric", data_schema=_electric_schema(user_input or {}, setup=True),
            errors=errors,
        )

    async def async_step_comfort(self, user_input=None):
        if user_input is not None:
            if errors := _selection_errors(self.hass, user_input):
                return self.async_show_form(step_id="comfort", data_schema=_build_schema(user_input), errors=errors)
            return await self._create_zone(user_input)
        return self.async_show_form(step_id="comfort", data_schema=_build_schema({}))

    async def _create_zone(self, values):
        entity = values[CONF_CLIMATE_ENTITY]
        await self.async_set_unique_id(entity)
        self._abort_if_unique_id_configured()
        registered = er.async_get(self.hass).async_get(entity)
        for other in self._async_current_entries():
            effective = {**other.data, **other.options}
            if (effective.get(CONF_CLIMATE_ENTITY) == entity or
                    registered and other.data.get("thermostat_registry_id") == registered.id):
                return self.async_abort(reason="already_configured")
        if registered:
            values = {**values, "thermostat_registry_id": registered.id}
        return self.async_create_entry(title=values.get(CONF_NAME, DEFAULT_NAME), data=values)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ClimadoOptionsFlow(config_entry)


class ClimadoOptionsFlow(config_entries.OptionsFlow):
    """Edit every parameter from the UI (no YAML)."""

    def __init__(self, config_entry) -> None:
        self._entry = config_entry
        self._pending_options = None

    def _updated_options(self):
        # Read the latest non-form settings on the last step. Other dashboards
        # may have saved a different tariff or schedule while this dialog was open.
        kept = {k: v for k, v in self._entry.options.items()
                if k not in STRUCTURAL_KEYS or k == CONF_HEAT_COST}
        return {**kept, **(self._pending_options or {})}

    async def async_step_init(self, user_input: dict | None = None):
        if getattr(self._entry, "data", {}).get(CONF_ZONE_TYPE) == ELECTRIC_HEAT:
            return await self.async_step_electric(user_input)
        if user_input is not None:
            current = {**getattr(self._entry, "data", {}), **self._entry.options}
            fixed = current.get(CONF_CLIMATE_ENTITY)
            if errors := _selection_errors(getattr(self, "hass", None), user_input, fixed=fixed):
                values = {**user_input, CONF_CLIMATE_ENTITY: fixed or user_input.get(CONF_CLIMATE_ENTITY)}
                return self.async_show_form(step_id="init", data_schema=_structural_schema(values), errors=errors)
            user_input = dict(user_input)
            for key in OPTIONAL_DEVICES:
                user_input.setdefault(key, None)
            for key in OPTIONAL_GROUPS:
                user_input.setdefault(key, [])
            user_input.setdefault(CONF_AUTO_WINDOWS, False)
            configure_cost = user_input.pop("configure_heat_cost", False)
            self._pending_options = user_input
            if configure_cost:
                return await self.async_step_heat_cost()
            return self.async_create_entry(title="", data=self._updated_options())
        current = {**self._entry.data, **self._entry.options}
        return self.async_show_form(step_id="init", data_schema=_structural_schema(current))

    async def async_step_electric(self, user_input=None):
        current = {**self._entry.data, **self._entry.options}
        errors = {}
        if user_input is not None:
            errors = _electric_errors(self.hass, user_input)
            if not errors:
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="electric", data_schema=_electric_schema(user_input or current, setup=False),
            errors=errors,
        )

    async def async_step_heat_cost(self, user_input=None):
        current = self._updated_options().get(CONF_HEAT_COST, {})
        errors = {}
        detail = ""
        if user_input is not None:
            try:
                user_input = cost_schema({})(user_input)
                validate_cost_config(user_input)
            except (ValueError, TypeError, KeyError, IndexError, vol.Invalid) as err:
                errors["base"] = "invalid_heat_cost"
                detail = str(err)
                current = user_input
            else:
                return self.async_create_entry(title="", data={**self._updated_options(), CONF_HEAT_COST: user_input})
        return self.async_show_form(step_id="heat_cost", data_schema=cost_schema(current), errors=errors,
                                    description_placeholders={"detail": detail})
