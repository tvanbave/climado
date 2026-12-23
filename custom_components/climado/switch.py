"""Switches for Climado: master enable and vacation hold."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_HEAT_SLEEP_ENABLED, DOMAIN
from .coordinator import ClimadoCoordinator
from .electric import ElectricHeatCoordinator
from .entity import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    if isinstance(coordinator, ElectricHeatCoordinator):
        async_add_entities([ElectricScheduleSwitch(coordinator, entry)])
        return
    async_add_entities(
        [
            ClimadoEnableSwitch(coordinator, entry),
            ClimadoVacationSwitch(coordinator, entry),
            ClimadoWindowsSwitch(coordinator, entry),
            ClimadoSleepHeatingSwitch(coordinator, entry),
        ]
    )


class ElectricScheduleSwitch(CoordinatorEntity, SwitchEntity):
    """Starts disabled. This switch never turns the heater itself on or off."""

    _attr_has_entity_name = True
    _attr_name = "Electric schedule"
    _attr_icon = "mdi:calendar-clock"
    _attr_extra_state_attributes = {"climado_key": "enabled"}

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_enabled"
        self._attr_device_info = device_info(entry)

    @property
    def is_on(self):
        return self.coordinator.enabled

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set_enabled(True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set_enabled(False)


class _BaseSwitch(CoordinatorEntity, SwitchEntity, RestoreEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: ClimadoCoordinator, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_extra_state_attributes = {"climado_key": key}
        self._attr_device_info = device_info(entry)


class ClimadoSleepHeatingSwitch(_BaseSwitch):
    """Opt in to a Climado temperature hold instead of native Sleep comfort."""

    _attr_name = "Climado Sleep heating target"
    _attr_icon = "mdi:bed-thermometer"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, CONF_HEAT_SLEEP_ENABLED)

    @property
    def is_on(self):
        return bool(self.coordinator.tune(CONF_HEAT_SLEEP_ENABLED, False))

    @property
    def extra_state_attributes(self):
        return {"climado_key": CONF_HEAT_SLEEP_ENABLED}

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set_heating_tunable(CONF_HEAT_SLEEP_ENABLED, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set_heating_tunable(CONF_HEAT_SLEEP_ENABLED, False)
        self.async_write_ha_state()

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self.coordinator.set_tunable(CONF_HEAT_SLEEP_ENABLED, last is not None and last.state == "on")


class ClimadoEnableSwitch(_BaseSwitch):
    """Master enable; off = Climado stops controlling the thermostat."""

    _attr_name = "Climado control"
    _attr_icon = "mdi:power"

    def __init__(self, coordinator: ClimadoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "enabled")

    @property
    def is_on(self) -> bool:
        return self.coordinator.enabled

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.enabled = True
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.enabled = False
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self.coordinator.enabled = last is None or last.state != "off"


class ClimadoVacationSwitch(_BaseSwitch):
    """Vacation hold (uses the vacation temperature)."""

    _attr_name = "Vacation"
    _attr_icon = "mdi:bag-suitcase"

    def __init__(self, coordinator: ClimadoCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "vacation")

    @property
    def is_on(self) -> bool:
        return self.coordinator.vacation

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.vacation = True
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.vacation = False
        await self.coordinator.async_request_refresh()
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self.coordinator.vacation = last is not None and last.state == "on"


class ClimadoWindowsSwitch(_BaseSwitch):
    """Pause HVAC without changing fan settings or the master enable switch."""

    _attr_name = "Windows open"
    _attr_icon = "mdi:window-open-variant"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "windows_open")

    @property
    def is_on(self):
        return self.coordinator.windows.manual

    @property
    def extra_state_attributes(self):
        return {
            "climado_key": self._key,
            "automatic_pause": self.coordinator.windows.automatic,
            "effective_pause": self.coordinator.windows.active,
        }

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_set_windows_open(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_set_windows_open(False)
        self.async_write_ha_state()
