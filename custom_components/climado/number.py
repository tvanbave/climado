"""Config-category number entities for Climado tunables."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, ELECTRIC_DAY, ELECTRIC_OVERNIGHT, ELECTRIC_PEAK, NUMBER_TUNABLES
from .coordinator import ClimadoCoordinator
from .electric import ElectricHeatCoordinator
from .entity import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    if isinstance(coordinator, ElectricHeatCoordinator):
        async_add_entities(
            ElectricTarget(coordinator, entry, key, name) for key, name in (
                (ELECTRIC_OVERNIGHT, "Overnight heating"),
                (ELECTRIC_DAY, "Daytime heating"),
                (ELECTRIC_PEAK, "On-peak heating"),
            )
        )
        return
    async_add_entities(
        ClimadoNumber(coordinator, entry, *spec) for spec in NUMBER_TUNABLES
    )


class ElectricTarget(CoordinatorEntity, NumberEntity):
    """The electric zone persists all ordered targets in a single record."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = "°C"
    _attr_icon = "mdi:radiator"

    def __init__(self, coordinator, entry, key, name):
        super().__init__(coordinator)
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = device_info(entry)
        self._attr_extra_state_attributes = {"climado_key": key}

    @property
    def native_value(self):
        return self.coordinator.targets[self._key]

    @property
    def native_step(self):
        return (self.coordinator.data or {}).get("electric", {}).get("target_step") or 0.5

    @property
    def native_min_value(self):
        lower = {ELECTRIC_OVERNIGHT: ELECTRIC_DAY, ELECTRIC_DAY: ELECTRIC_PEAK}
        return self.coordinator.targets.get(lower.get(self._key), 7)

    @property
    def native_max_value(self):
        upper = {ELECTRIC_PEAK: ELECTRIC_DAY, ELECTRIC_DAY: ELECTRIC_OVERNIGHT}
        limit = (self.coordinator.data or {}).get("electric", {}).get("max_target", 28)
        return self.coordinator.targets.get(upper.get(self._key), limit)

    async def async_set_native_value(self, value):
        await self.coordinator.async_set_target(self._key, value)


class ClimadoNumber(CoordinatorEntity, RestoreNumber):
    """A tunable scalar; owns the live value, mirrors it into the coordinator."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator, entry, key, name, mn, mx, step, unit, icon, default
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._default = default
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_native_min_value = mn
        self._attr_native_max_value = mx
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_device_info = device_info(entry)
        self._attr_native_value = float(coordinator.opt(key, default))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = last.native_value
        self.coordinator.set_tunable(self._key, self._attr_native_value)

    @property
    def extra_state_attributes(self):
        return {"climado_key": self._key}

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
        await self.coordinator.async_set_heating_tunable(self._key, value)
