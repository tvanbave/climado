"""The Climado integration."""
from __future__ import annotations

import asyncio
import logging
import os

import voluptuous as vol
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import (
    ATTR_FORCE,
    ATTR_LEAD_MINUTES,
    ATTR_ONLY_IF_ABOVE,
    ATTR_ONLY_IF_BELOW,
    ATTR_PLAN,
    ATTR_TARGET,
    CONF_CLIMATE_ENTITY,
    CONF_ELECTRICITY_PLAN,
    CONF_RATE_PLAN,
    CONF_ZONE_TYPE,
    DOMAIN,
    ELECTRIC_HEAT,
    ELECTRIC_PLATFORMS,
    PLATFORMS,
    SERVICE_CLEAR_PREARRIVAL,
    SERVICE_EXTEND_PREARRIVAL,
    SERVICE_RECOVER_FUEL_AUTOMATION,
    SERVICE_SET_FUEL_AUTOMATION,
    SERVICE_SET_RATE_PLAN,
    SERVICE_SET_SYSTEM_MODE,
    SERVICE_START_PREARRIVAL,
    VERSION,
)
from .coordinator import ClimadoCoordinator
from .electric import ElectricHeatCoordinator
from .rate import normalize_schedule, plan_to_dict

CARD_URL = "/climado_static/climado-card.js"

_LOGGER = logging.getLogger(__name__)

_START_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Optional(ATTR_LEAD_MINUTES): vol.All(vol.Coerce(int), vol.Range(min=0, max=720)),
        vol.Optional(ATTR_TARGET): vol.All(vol.Coerce(float), vol.Range(min=10, max=33.5)),
        vol.Optional(ATTR_ONLY_IF_ABOVE): vol.All(vol.Coerce(float), vol.Range(min=10, max=40)),
        vol.Optional(ATTR_ONLY_IF_BELOW): vol.All(vol.Coerce(float), vol.Range(min=10, max=28)),
        vol.Optional(ATTR_FORCE, default=False): vol.Boolean(),
    }
)

_SET_PLAN_SCHEMA = vol.Schema({
    vol.Optional("entry_id"): str, vol.Required(ATTR_PLAN): dict,
    vol.Optional("expected_plan"): dict,
})


def _platforms(entry):
    return ELECTRIC_PLATFORMS if entry.data.get(CONF_ZONE_TYPE) == ELECTRIC_HEAT else PLATFORMS


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Climado from a config entry."""
    await _register_frontend(hass)
    controllers = hass.data.setdefault(DOMAIN, {})
    if entry.data.get(CONF_ZONE_TYPE) not in (None, ELECTRIC_HEAT):
        raise ConfigEntryError("Unknown Climado zone type")
    climate = {**entry.data, **entry.options}[CONF_CLIMATE_ENTITY]
    registered = er.async_get(hass).async_get(climate)
    original = entry.data.get("thermostat_registry_id")
    if original and (not registered or registered.id != original):
        raise ConfigEntryError("Configured thermostat no longer matches its registry entry")
    electric = entry.data.get(CONF_ZONE_TYPE) == ELECTRIC_HEAT
    if electric and (not registered or registered.domain != "climate"
                     or registered.platform != "ecobee" or registered.disabled_by
                     or climate != entry.data[CONF_CLIMATE_ENTITY]):
        raise ConfigEntryError("Electric heat requires the original Ecobee thermostat")
    if any(c.thermostat_key[0] == climate for c in controllers.values()):
        raise ConfigEntryError("Another Climado entry already controls this thermostat")
    if registered and not original:
        # Bind pre-upgrade entries to their existing thermostat as well.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "thermostat_registry_id": registered.id}
        )
    coordinator = (ElectricHeatCoordinator if electric else ClimadoCoordinator)(hass, entry)
    controllers[entry.entry_id] = coordinator
    loading = hass.data.setdefault("climado_loading", set())
    loading.add(entry.entry_id)
    try:
        # Electric entities read their shared, validated settings from the
        # coordinator. Comfort entities restore their own values first.
        if electric:
            await coordinator.async_restore_runtime()
        await hass.config_entries.async_forward_entry_setups(entry, _platforms(entry))
        if not electric:
            await coordinator.async_restore_runtime()
        await coordinator.async_setup_listeners()
        await coordinator.async_config_entry_first_refresh()
        entry.async_on_unload(entry.add_update_listener(_async_update_listener))
        _register_services(hass)
    except BaseException:
        # HA will retry a failed first refresh. Leave no old platform, timer,
        # service target or listener able to act during that retry.
        try:
            await coordinator.async_unload(save=False)
        finally:
            try:
                await hass.config_entries.async_unload_platforms(entry, _platforms(entry))
            finally:
                controllers.pop(entry.entry_id, None)
        raise
    finally:
        loading.discard(entry.entry_id)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only on structural (entity) changes; refresh for rate-plan saves."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None and not coordinator.structural_changed():
        await coordinator.async_request_refresh()
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, _platforms(entry))
    if unloaded:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_unload()
        if not hass.data[DOMAIN]:
            for service in (
                SERVICE_START_PREARRIVAL,
                SERVICE_EXTEND_PREARRIVAL,
                SERVICE_CLEAR_PREARRIVAL,
                SERVICE_SET_RATE_PLAN,
                SERVICE_SET_SYSTEM_MODE,
                SERVICE_SET_FUEL_AUTOMATION,
                SERVICE_RECOVER_FUEL_AUTOMATION,
            ):
                hass.services.async_remove(DOMAIN, service)
    return unloaded


def _register_services(hass: HomeAssistant) -> None:
    """Register integration-wide services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_START_PREARRIVAL):
        return

    def target(call):
        controllers = hass.data.get(DOMAIN, {})
        entry_id = call.data.get("entry_id")
        if entry_id is None:
            if len(controllers) != 1 or len(hass.config_entries.async_entries(DOMAIN)) > 1:
                raise ServiceValidationError("Specify entry_id to target one Climado zone")
            entry_id = next(iter(controllers))
        if entry_id not in controllers or entry_id in hass.data.get("climado_loading", ()):
            raise ServiceValidationError("Climado entry is not loaded")
        if isinstance(controllers[entry_id], ElectricHeatCoordinator):
            raise ServiceValidationError("This action is unavailable for an electric heat zone")
        return controllers[entry_id]

    async def _handle_start(call: ServiceCall) -> None:
        coordinator = target(call)
        async with coordinator._evaluation_lock:
            if coordinator.auto_fuel.phase or coordinator.system.pending:
                raise ServiceValidationError("Wait for the thermostat request to finish")
            try:
                coordinator.start_prearrival(
                    call.data.get(ATTR_LEAD_MINUTES),
                    call.data.get(ATTR_TARGET),
                    call.data.get(ATTR_ONLY_IF_ABOVE),
                    force=call.data.get(ATTR_FORCE, False),
                    only_if_below=call.data.get(ATTR_ONLY_IF_BELOW),
                )
            except (TypeError, ValueError) as err:
                raise ServiceValidationError(str(err)) from err
        await coordinator.async_request_refresh()

    async def _handle_extend(call: ServiceCall) -> None:
        await target(call).async_extend_prearrival(call.data["expected_until"])

    async def _handle_clear(call: ServiceCall) -> None:
        coordinator = target(call)
        async with coordinator._evaluation_lock:
            if "expected_until" in call.data:
                coordinator.check_prearrival(call.data["expected_until"])
            coordinator.clear_prearrival("cancelled")
        await coordinator.async_request_refresh()

    async def _handle_set_plan(call: ServiceCall) -> None:
        coordinator = target(call)
        raw = call.data[ATTR_PLAN]
        try:
            norm = {day: normalize_schedule(raw[day]) for day in ("weekday", "weekend")}
        except (KeyError, TypeError, ValueError) as err:
            raise ServiceValidationError(f"Invalid rate plan: {err}") from err
        async with coordinator._evaluation_lock:
            if coordinator.auto_fuel.phase or coordinator.system.pending:
                raise ServiceValidationError("Wait for the thermostat request to finish")
            if coordinator.opt(CONF_ELECTRICITY_PLAN, "ULO") != "ULO":
                raise ServiceValidationError("Custom schedules require the ULO plan")
            if ("expected_plan" in call.data and
                    call.data["expected_plan"] != plan_to_dict(coordinator._plan())):
                raise ServiceValidationError("Schedule changed. Reset the editor to load the new schedule.")
            entry = coordinator.entry
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_RATE_PLAN: norm}
            )

    async def _handle_system(call: ServiceCall) -> None:
        coordinator = target(call)
        await coordinator.async_set_system_mode(call.data["hvac_mode"], call.data.get("heat_source"), call.context)

    async def _handle_fuel(call: ServiceCall) -> None:
        coordinator = target(call)
        await coordinator.async_set_fuel_automation(call.data["enabled"])

    async def _handle_recover_fuel(call: ServiceCall) -> None:
        coordinator = target(call)
        await coordinator.async_recover_fuel_automation()

    hass.services.async_register(DOMAIN, SERVICE_RECOVER_FUEL_AUTOMATION, _handle_recover_fuel,
                                 schema=vol.Schema({vol.Required("entry_id"): str}))

    hass.services.async_register(DOMAIN, SERVICE_SET_FUEL_AUTOMATION, _handle_fuel, schema=vol.Schema({
        vol.Required("entry_id"): str,
        vol.Required("enabled"): vol.Boolean(),
    }))

    hass.services.async_register(DOMAIN, SERVICE_SET_SYSTEM_MODE, _handle_system, schema=vol.Schema({
        vol.Required("entry_id"): str,
        vol.Required("hvac_mode"): vol.In(("off", "cool", "heat")),
        vol.Optional("heat_source"): vol.In(("heat_pump", "gas")),
    }))

    hass.services.async_register(
        DOMAIN, SERVICE_START_PREARRIVAL, _handle_start, schema=_START_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_EXTEND_PREARRIVAL, _handle_extend,
        schema=vol.Schema({vol.Required("entry_id"): str, vol.Required("expected_until"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_PREARRIVAL, _handle_clear,
        schema=vol.Schema({vol.Optional("entry_id"): str, vol.Optional("expected_until"): str}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_RATE_PLAN, _handle_set_plan, schema=_SET_PLAN_SCHEMA
    )


async def _register_frontend(hass: HomeAssistant) -> None:
    """Serve and auto-load the climado-card Lovelace module (once)."""
    async with hass.data.setdefault(f"{DOMAIN}_frontend_lock", asyncio.Lock()):
        if hass.data.get(f"{DOMAIN}_frontend"):
            return
        if not hass.data.get(f"{DOMAIN}_frontend_route"):
            frontend_dir = os.path.join(os.path.dirname(__file__), "frontend")
            await hass.http.async_register_static_paths(
                [StaticPathConfig("/climado_static", frontend_dir, False)]
            )
            hass.data[f"{DOMAIN}_frontend_route"] = True
        add_extra_js_url(hass, f"{CARD_URL}?v={VERSION}")
        hass.data[f"{DOMAIN}_frontend"] = True
