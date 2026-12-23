"""Heat-only Ecobee zone. No HVAC, fan, fuel, presence or vacation commands."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from math import isfinite

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_point_in_time, async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CLIMATE_ENTITY,
    CONF_WORKDAY_SENSOR,
    DOMAIN,
    ELECTRIC_DEFAULTS,
    ELECTRIC_HEAT,
)
from .dispatch import EquipmentCalls
from .electric_plan import compatible, electric_schedule, valid_target, valid_targets
from .feedback import MAX_AGE, ThermostatFeedback
from .fuel import registry_key
from .storage import ControlStore

_LOGGER = logging.getLogger(__name__)
_REVIEW = "Schedule paused. Check the Ecobee target and any holds before re-enabling."
_NATIVE = ("home", "sleep")
_MISSING = ("unknown", "unavailable")


def _number(value):
    return type(value) is int or type(value) is float and isfinite(value)


def _matches(expected, actual):
    # Ecobee reports targets in tenths after converting its internal units.
    return _number(expected) and _number(actual) and abs(expected - actual) < 0.25


def _native(state):
    preset = state.attributes.get("preset_mode")
    return preset in _NATIVE and preset == str(state.attributes.get("climate_mode", "")).lower()


class ElectricHeatCoordinator(DataUpdateCoordinator):
    """An opt-in ULO schedule with device-scoped, read-back verified holds."""

    _aux_entity = None

    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, name=f"{DOMAIN}:{entry.title}",
                         update_interval=timedelta(minutes=3))
        self.entry = entry
        self.climate = entry.data[CONF_CLIMATE_ENTITY]
        self.workday = entry.options.get(CONF_WORKDAY_SENSOR, entry.data[CONF_WORKDAY_SENSOR])
        self.thermostat_key = registry_key(hass, self.climate)
        self._store = ControlStore(hass, f"{DOMAIN}.{entry.entry_id}.electric")
        self._state = {
            "device": self.thermostat_key, "enabled": False, "targets": dict(ELECTRIC_DEFAULTS),
            "owned": None, "pending": None, "review": False,
        }
        self._lock = asyncio.Lock()
        self._cancel = self._unsubscribe = None
        self._last_hold = None
        self.closed = False
        self._stopping = 0
        self.feedback = ThermostatFeedback(self)
        self.dispatch = EquipmentCalls(self)

    def opt(self, key, default=None):
        # The feedback reader is shared. This zone has no secondary thermostat.
        return self.climate if key == CONF_CLIMATE_ENTITY else default

    @property
    def enabled(self):
        return self._state["enabled"]

    @property
    def targets(self):
        return self._state["targets"]

    def structural_changed(self):
        return True  # options only contain zone name and Workday selector

    async def async_restore_runtime(self):
        saved = await self._store.async_load()
        if saved is None:
            return
        if (not isinstance(saved, dict) or saved.keys() != self._state.keys()
                or saved.get("device") != self.thermostat_key
                or type(saved.get("enabled")) is not bool
                or type(saved.get("review")) is not bool
                or (saved["review"] and (saved["enabled"] or saved["owned"] is not None))
                or not valid_targets(saved.get("targets"))
                or (saved["owned"] is not None and not valid_target(saved["owned"]))):
            raise ConfigEntryError("Check the electric zone settings and thermostat identity")
        self._state = saved
        if saved["pending"] is not None:
            # A crash can occur between committing intent and sending a command.
            # A matching target on a later boot is not proof of ownership.
            await self._review()

    async def _save(self, **updates):
        record = {**self._state, **updates}
        if record != self._state:
            await self._store.async_save(record)
            self._state = record

    async def _review(self):
        await self._save(enabled=False, owned=None, pending=None, review=True)

    async def async_setup_listeners(self):
        self._unsubscribe = async_track_state_change_event(
            self.hass, [self.climate, self.workday], self._observed,
        )

    @callback
    def _observed(self, _event):
        if not self.closed:
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _boundary(self, _when):
        self._cancel = None
        if not self.closed:
            self.hass.async_create_task(self.async_refresh())

    async def async_unload(self, *, save=True):
        self.closed = True
        self.dispatch.close()
        if self._unsubscribe:
            self._unsubscribe()
        if self._cancel:
            self._cancel()
        await self.feedback.async_close()
        async with self._lock:
            pass  # finish any in-flight journal commit before entry reload

    def _schedule(self):
        calendar = self.hass.states.get(self.workday)
        registered = er.async_get(self.hass).async_get(self.workday)
        day = (calendar.state if calendar and not calendar.attributes.get("restored")
               and registered and registered.platform == "workday" and not registered.disabled_by else None)
        return electric_schedule(dt_util.now(), day, self.targets)

    def _problem(self, state):
        registered = er.async_get(self.hass).async_get(self.climate)
        if (not registered or registered.disabled_by or registered.platform != "ecobee"
                or registry_key(self.hass, self.climate) != self.thermostat_key):
            return "thermostat_changed"
        if not state or state.state in _MISSING or state.attributes.get("restored"):
            return "thermostat_unavailable"
        if not timedelta(0) <= dt_util.utcnow() - state.last_reported < MAX_AGE:
            return "stale"
        if not compatible(state, self.targets, system_unit=self.hass.config.units.temperature_unit):
            return "unsupported"
        if state.state != "heat":
            return "thermostat_off"
        if state.attributes.get("preset_mode") == "vacation":
            return "vacation"
        if not all(_number(state.attributes.get(k)) for k in ("current_temperature", "temperature")):
            return "invalid_reading"
        return None

    async def async_set_enabled(self, enabled):
        # Closing the gate also supersedes a request waiting on its journal.
        if not enabled:
            self._stopping += 1
        try:
            async with self._lock:
                if self.closed:
                    raise ServiceValidationError("This zone is unloading")
                if enabled and not self.enabled:
                    problem = self._problem(self.feedback.cloud())
                    if problem in ("thermostat_unavailable", "stale", "invalid_reading"):
                        self.feedback.request_refresh()
                    if problem or self.dispatch.busy or self._state["pending"]:
                        raise ServiceValidationError("Wait for fresh Ecobee feedback in Heat mode")
                    await self._save(enabled=True, review=False)
                    self._last_hold = None
                elif not enabled:
                    await self._save(enabled=False)
        finally:
            if not enabled:
                self._stopping -= 1
        await self.async_refresh()

    async def async_set_target(self, key, value):
        async with self._lock:
            if self.closed or self._state["pending"] or self.dispatch.busy:
                raise ServiceValidationError("Wait for Ecobee confirmation")
            proposed = {**self.targets, key: value}
            if not valid_targets(proposed):
                raise ServiceValidationError("Use 7–28 °C in half degrees, with peak ≤ daytime ≤ overnight")
            if not compatible(self.feedback.cloud(), proposed, system_unit=self.hass.config.units.temperature_unit):
                raise ServiceValidationError("Check the Ecobee temperature range and step")
            await self._save(targets=proposed)
        await self.async_refresh()

    def _owns(self, state):
        return (state.attributes.get("preset_mode") == "temp"
                and _matches(self._state["owned"], state.attributes.get("temperature")))

    async def _reconcile(self, state, problem):
        """Confirm from a new report. A service response alone cannot confirm a hold."""
        pending = self._state["pending"]
        if pending:
            sent = dt_util.parse_datetime(pending["sent"])
            if dt_util.utcnow() - sent >= MAX_AGE:
                await self._review()
            elif not problem and state.last_reported >= sent:
                target = pending["target"]
                if target is None and _native(state):
                    await self._save(owned=None, pending=None)
                elif (target is not None and state.attributes.get("preset_mode") == "temp"
                      and _matches(target, state.attributes.get("temperature"))):
                    await self._save(owned=target, pending=None)
                    self._last_hold = (target, sent)
                elif (state.attributes.get("preset_mode") != pending["preset"]
                      or not _matches(pending["before"], state.attributes.get("temperature"))):
                    await self._review()
            elif problem in ("thermostat_off", "vacation", "thermostat_changed"):
                await self._review()
        if (not self._state["pending"] and self._state["owned"] is not None
                and (problem in ("thermostat_off", "vacation", "thermostat_changed")
                     or (not problem and not self._owns(state)))):
            await self._save(owned=None)

    async def _send(self, state, target):
        """Set only the target in Heat, or release only our confirmed temperature hold."""
        if self.closed or self.dispatch.busy or self._stopping:
            return
        release = target is None
        pending = {
            "target": target, "sent": dt_util.utcnow().isoformat(),
            "before": state.attributes["temperature"], "preset": state.attributes["preset_mode"],
        }
        await self._save(pending=pending)
        if (self.closed or self._stopping or self._problem(state)
                or self.feedback.cloud() is not state or self.dispatch.busy
                or (release and (self.enabled or not self._owns(state)))
                or (not release and (not self.enabled or self._schedule()["target"] != target))):
            await self._save(pending=None)
            return
        try:
            if release:
                await self.dispatch.async_call(
                    "ecobee", "resume_program", {"entity_id": self.climate, "resume_all": False},
                    blocking=True,
                )
            else:
                await self.dispatch.async_call(
                    "climate", "set_temperature", {"entity_id": self.climate, "temperature": target},
                    blocking=True,
                )
        except Exception as err:
            _LOGGER.warning("Electric heat request unconfirmed (%s)", type(err).__name__)
            await self._review()
        self.feedback.request_refresh()

    async def _evaluate(self):
        state = self.feedback.cloud()
        problem = self._problem(state)
        await self._reconcile(state, problem)
        if problem in ("stale", "thermostat_unavailable", "invalid_reading"):
            if self.enabled or self._state["owned"] is not None or self._state["pending"]:
                self.feedback.request_refresh()
        if (problem or self._state["pending"] or self._state["review"]
                or self.closed or self.feedback.cloud() is not state):
            return
        if not self.enabled:
            if self._owns(state):
                await self._send(state, None)
        elif _native(state) or self._owns(state):
            target = self._schedule()["target"]
            if target is not None and not _matches(target, state.attributes["temperature"]):
                # A rapid return to the native program can be a manual cancel
                # or conflicting control. Do not fight it with repeated holds.
                if (self._last_hold and self._last_hold[0] == target
                        and dt_util.utcnow() - self._last_hold[1] < MAX_AGE):
                    await self._review()
                else:
                    await self._send(state, target)
        if self._state["pending"]:
            current = self.feedback.cloud()
            await self._reconcile(current, self._problem(current))

    def _status(self, state, problem, schedule):
        if self._state["review"]:
            return "check_thermostat"
        if problem:
            return problem
        if pending := self._state["pending"]:
            return "releasing" if pending["target"] is None else "waiting"
        if not self.enabled:
            return "monitoring"
        if not (_native(state) or self._owns(state)):
            return "manual_hold"
        if schedule["target"] is None:
            return "workday_unknown"
        return "scheduled"

    async def _async_update_data(self):
        async with self._lock:
            if self.closed:
                return self.data or {}
            try:
                await self._evaluate()
            except (OSError, HomeAssistantError) as err:
                # Never send a command based on an uncommitted state.
                _LOGGER.error("Electric heat storage error: %s", err)
                raise
            state = self.feedback.cloud()
            problem = self._problem(state)
            schedule = self._schedule()
            status = self._status(state, problem, schedule)
            actual = state.attributes if problem in (None, "thermostat_off", "vacation") else {}
            pending = self._state["pending"]
            due = [dt_util.parse_datetime(schedule["next_rate_change"]["at"])]
            if actual:
                due.append(state.last_reported + MAX_AGE)
            if pending:
                due.append(dt_util.parse_datetime(pending["sent"]) + MAX_AGE)
            if self._cancel:
                self._cancel()
            if not self.closed:
                self._cancel = async_track_point_in_time(self.hass, self._boundary, min(due))
            return {
                **schedule, "mode": status, "reason": status,
                "running_source": actual.get("hvac_action"),
                "electric": {
                    "zone_type": ELECTRIC_HEAT, "enabled": self.enabled,
                    "active_key": schedule["active_key"], "targets": self.targets,
                    "target_step": actual.get("target_temp_step"),
                    "max_target": min(28, actual.get("max_temp", 28)),
                    "planned_target": schedule["target"],
                    "thermostat_target": actual.get("temperature"),
                    "room_temperature": actual.get("current_temperature"),
                    "hvac_action": actual.get("hvac_action"),
                    "hvac_mode": state.state if actual else None,
                    "reported_at": state.last_reported.isoformat() if state else None,
                    "hold_owned": self._state["owned"] is not None,
                    "command_pending": bool(pending),
                    "command_error": _REVIEW if self._state["review"] else None,
                },
            }
