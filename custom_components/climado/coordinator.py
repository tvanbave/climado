"""Climado engine: presence -> mode -> setpoint resolution -> ecobee command.

A single ``DataUpdateCoordinator`` evaluates the priority ladder on a 15-minute
fallback tick, at exact time boundaries, and on relevant state changes, then
writes the resolved seasonal setpoint to the underlying climate entity.

Scalar settings (setpoints, timeouts, rate knobs, night window) are "tunables":
they are exposed as number/time entities (entity_category=config) which own the
live value and write it into ``self.tunables``; the config entry options provide
the initial seed / fallback. Structural settings (the climate + sensors) stay in
the config entry and are edited via the options flow.

Priority ladder (FR3):
    vacation > manual-away > pre_arrival > away (daytime, or overnight if the
    house was empty at the night boundary) > night (hand off to the ecobee's
    native Sleep comfort / bedroom closed loop) > rate-engine overlay (home)
    > mode default
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, time, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .advisory import heat_advisory
from .alerts import HeatingAlerts
from .auto_fuel import AutoFuel
from .comfort import ComfortHistory
from .const import (
    CONF_ALERTS_ENABLED,
    CONF_AUTO_WINDOWS,
    CONF_AUX_HEAT_SWITCH,
    CONF_AWAY_DELAY,
    CONF_AWAY_TEMP,
    CONF_BEDROOM_TEMP_SENSOR,
    CONF_CLIMATE_ENTITY,
    CONF_COMFORT_HOME,
    CONF_ELECTRICITY_PLAN,
    CONF_HEAT_AWAY,
    CONF_HEAT_COST,
    CONF_HEAT_HOME,
    CONF_HEAT_PREARRIVAL,
    CONF_HEAT_SLEEP,
    CONF_HEAT_SLEEP_ENABLED,
    CONF_HEAT_VACATION,
    CONF_HEATING_ENABLED,
    CONF_LOCAL_FEEDBACK_ENTITY,
    CONF_MAIN_TEMP_SENSOR,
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
    CONF_RATE_PLAN,
    CONF_VACATION_TEMP,
    CONF_WINDOW_CLOSE_DELAY,
    CONF_WINDOW_CONTACTS,
    CONF_WINDOW_OPEN_DELAY,
    CONF_WORKDAY_SENSOR,
    DEFAULT_AWAY_DELAY,
    DEFAULT_AWAY_TEMP,
    DEFAULT_COMFORT_HOME,
    DEFAULT_HEAT_AWAY,
    DEFAULT_HEAT_HOME,
    DEFAULT_HEAT_PREARRIVAL,
    DEFAULT_HEAT_SLEEP,
    DEFAULT_HEAT_VACATION,
    DEFAULT_NIGHT_END,
    DEFAULT_NIGHT_START,
    DEFAULT_ONPEAK_COAST,
    DEFAULT_PREARRIVAL_LEAD,
    DEFAULT_PREARRIVAL_ONLY_IF_ABOVE,
    DEFAULT_PREARRIVAL_TARGET,
    DEFAULT_PRECOOL_DEPTH,
    DEFAULT_PRECOOL_LEAD,
    DEFAULT_VACATION_TEMP,
    DEFAULT_WINDOW_CLOSE_DELAY,
    DEFAULT_WINDOW_OPEN_DELAY,
    DOMAIN,
    MODE_AUTO,
    MODE_AWAY,
    MODE_DISABLED,
    MODE_HOME,
    MODE_MANUAL_HOLD,
    MODE_PREARRIVAL,
    MODE_SLEEP,
    MODE_THERMOSTAT_PRESET,
    MODE_VACATION,
    STRUCTURAL_KEYS,
)
from .dispatch import EquipmentCalls
from .feedback import ThermostatFeedback
from .fuel import (
    aux_selection,
    find_aux_entity,
    registry_key,
    running_source,
    selected_source,
    valid_aux_entity,
)
from .rate import (
    default_tou_plan,
    default_ulo_plan,
    electricity_price,
    plan_from_schedule,
    plan_to_dict,
    rate_offset,
)
from .schedule import next_wall
from .schedule import window_start as night_window_start
from .system import OFF_TIME, SystemControl
from .temperature import INDOOR_MAX_AGE, celsius_supported, temperature_reading
from .window_contacts import WindowContacts
from .windows import WindowsPause

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(minutes=15)
_UNAVAILABLE = ("unknown", "unavailable", "", None)
# Allow time for a cloud report after a comfort write. A confirmed command
# immediately arms external-change detection.
_MANUAL_GRACE = timedelta(minutes=5)
_RETRY_DELAY = timedelta(minutes=1)
_TRIP_RESULT_TTL = timedelta(hours=1)
_TRIP_EXTENSION = timedelta(minutes=30)
_TRIP_LIMIT = timedelta(hours=6)


def _parse_time(value) -> time:
    if isinstance(value, time):
        return value
    parts = [int(p) for p in str(value).split(":")]
    while len(parts) < 3:
        parts.append(0)
    return time(parts[0], parts[1], parts[2])


class ClimadoCoordinator(DataUpdateCoordinator):
    """Evaluates climate state for one zone."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, name=f"{DOMAIN}:{entry.title}", update_interval=SCAN_INTERVAL
        )
        self.entry = entry
        self.closed = False
        self.enabled: bool = True
        self.vacation: bool = False
        self.manual_mode: str = MODE_AUTO
        self.manual_mode_until: datetime | None = None
        # Tunables owned by the number/time entities; seeded from options.
        self.tunables: dict[str, object] = {}
        self._prearrival_started_at: datetime | None = None
        self._prearrival_until: datetime | None = None
        self._prearrival_target: float | None = None
        self._prearrival_result: tuple[str, datetime] | None = None
        self._absence_since: datetime | None = None
        self._occupied: bool | None = None
        self._night_window_start: datetime | None = None
        self._night_away_allowed: bool = False
        self._released: bool = True  # True once we've handed control back after a disable
        # Manual-hold respect: what we last commanded vs. what the thermostat
        # reports; a mismatch (outside the grace window) means a hand adjustment.
        self._last_commanded: tuple | None = None
        self._commanded_at: datetime | None = None
        self._pending_command: tuple | None = None
        self._retry_at: datetime | None = None
        self._release_retry_at: datetime | None = None
        self._command_error: str | None = None
        self._manual_hold: tuple | None = None
        self._manual_hold_until: datetime | None = None
        self._unsub: list = []
        self._boundary_unsub = None
        self._structural = {k: self.opt(k) for k in STRUCTURAL_KEYS if k != CONF_HEATING_ENABLED}
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.runtime")
        self._saved_runtime: dict | None = None
        self._evaluation_lock = asyncio.Lock()
        self._hvac_context: tuple | None = None
        self._aux_entity = self.opt(CONF_AUX_HEAT_SWITCH)
        self._fuel_discovery_error = None
        self.windows = WindowsPause(self, self.opt(CONF_CLIMATE_ENTITY), entry.entry_id, self._aux_entity)
        self.thermostat_key = registry_key(hass, self.windows.climate_entity)
        self.window_contacts = WindowContacts()
        self._auto_windows_state = {"enabled": False, "status": "disabled"}
        self.feedback = ThermostatFeedback(self)
        self.comfort = ComfortHistory(self)
        self.dispatch = EquipmentCalls(self)
        self.system = SystemControl(self)
        self.auto_fuel = AutoFuel(self)
        self.alerts = HeatingAlerts(self)
        self._last_fuel_observation = None

    def structural_changed(self) -> bool:
        """True if a structural (entity) option changed since last check."""
        current = {k: self.opt(k) for k in STRUCTURAL_KEYS if k != CONF_HEATING_ENABLED}
        if current != self._structural:
            self._structural = current
            return True
        return False

    # ---- config access ----
    @property
    def options(self) -> dict:
        return {**self.entry.data, **self.entry.options}

    def opt(self, key, default=None):
        value = self.options.get(key, default)
        return default if value is None else value

    def _cost_options(self) -> dict:
        value = self.opt(CONF_HEAT_COST, {})
        return value if isinstance(value, dict) else {}

    def tune(self, key, default=None):
        """Live tunable value (entity-owned), falling back to options/default."""
        if key in self.tunables and self.tunables[key] is not None:
            return self.tunables[key]
        return self.opt(key, default)

    def set_tunable(self, key, value) -> None:
        self.tunables[key] = value

    def _uses_sleep_schedule(self) -> bool:
        now = dt_util.now()
        return self.manual_mode == MODE_SLEEP or (
            self.manual_mode == MODE_AUTO and night_window_start(
                now,
                _parse_time(self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START)),
                _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END)),
            ) is not None
        )

    async def async_set_heating_tunable(self, key, value) -> None:
        """Apply an explicit Sleep edit without retaining an older manual hold."""
        async with self._evaluation_lock:
            self.set_tunable(key, value)
            if (key in (CONF_HEAT_SLEEP, CONF_HEAT_SLEEP_ENABLED)
                    and self._hvac_mode() == "heat" and self._uses_sleep_schedule()
                    and (key == CONF_HEAT_SLEEP_ENABLED or self.tune(CONF_HEAT_SLEEP_ENABLED, False))):
                self.clear_manual_hold()
        await self.async_request_refresh()

    def set_manual_mode(self, mode: str) -> None:
        """Set a mode override; comfort overrides expire at their next boundary."""
        self.manual_mode = mode
        self.manual_mode_until = self._manual_mode_expiry(mode)

    def restore_manual_mode(
        self, mode: str, expires_at: datetime | None
    ) -> None:
        """Restore a mode and its persisted expiry after a restart."""
        if mode not in (MODE_HOME, MODE_SLEEP):
            self.manual_mode = mode
            self.manual_mode_until = None
            return
        if expires_at is not None:
            expires_at = dt_util.as_utc(expires_at)
            if expires_at <= dt_util.utcnow():
                self.manual_mode = MODE_AUTO
                self.manual_mode_until = None
                return
            self.manual_mode = mode
            self.manual_mode_until = expires_at
            return
        # Upgrade path for states saved before timed overrides existed. If its
        # boundary already passed in the current day/night phase, do not revive
        # the formerly persistent override for another full cycle.
        now = dt_util.now()
        night_start = _parse_time(
            self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START)
        )
        night_end = _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END))
        is_night = night_window_start(now, night_start, night_end) is not None
        if (mode == MODE_HOME and is_night) or (
            mode == MODE_SLEEP and not is_night
        ):
            self.manual_mode = MODE_AUTO
            self.manual_mode_until = None
            return
        self.set_manual_mode(mode)

    def _manual_mode_expiry(self, mode: str) -> datetime | None:
        if mode == MODE_HOME:
            boundary = _parse_time(
                self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START)
            )
        elif mode == MODE_SLEEP:
            boundary = _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END))
        else:
            return None
        return next_wall(dt_util.now(), boundary)

    # ---- lifecycle ----
    def _runtime_context(self) -> dict:
        return {
            key: self.opt(key)
            for key in (CONF_CLIMATE_ENTITY, CONF_PRESENCE_ENTITIES, CONF_OCCUPANCY_ENTITIES)
        }

    async def async_restore_runtime(self) -> None:
        """Restore departure timing and this night's latch before evaluating."""
        if not self._aux_entity:
            try:
                self._aux_entity = find_aux_entity(self.hass, self.opt(CONF_CLIMATE_ENTITY))
            except ValueError as err:
                self._fuel_discovery_error = str(err)
        if self._aux_entity and not valid_aux_entity(self.hass, self.windows.climate_entity, self._aux_entity):
            self._fuel_discovery_error = "Auxiliary heat switch is not linked to this Ecobee"
        self.windows.aux_entity = self._aux_entity
        await self.windows.async_load()
        await self.system.async_load()
        await self.auto_fuel.load()
        await self.comfort.load()
        saved = await self._store.async_load()
        if not saved or saved.get("context") != self._runtime_context():
            return
        self._occupied = saved.get("occupied")
        for key in ("absence_since", "night_window_start"):
            raw = saved.get(key)
            value = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            setattr(self, f"_{key}", dt_util.as_utc(value) if value else None)
        self._night_away_allowed = saved.get("night_away_allowed", False)
        self._saved_runtime = saved

    def _runtime_data(self) -> dict:
        return {
            "context": self._runtime_context(),
            "occupied": self._occupied,
            "absence_since": self._absence_since.isoformat() if self._absence_since else None,
            "night_window_start": self._night_window_start.isoformat() if self._night_window_start else None,
            "night_away_allowed": self._night_away_allowed,
        }

    def _save_runtime(self) -> None:
        data = self._runtime_data()
        if data != self._saved_runtime:
            self._saved_runtime = data
            self._store.async_delay_save(self._runtime_data, 1)

    async def async_setup_listeners(self) -> None:
        contacts = self.opt(CONF_WINDOW_CONTACTS, [])
        if contacts:
            self._unsub.append(async_track_state_change_event(
                self.hass, contacts, self._handle_window_event
            ))
        watch = list(self.opt(CONF_PRESENCE_ENTITIES, [])) + list(
            self.opt(CONF_OCCUPANCY_ENTITIES, [])
        )
        for key in (CONF_WORKDAY_SENSOR, CONF_CLIMATE_ENTITY, CONF_LOCAL_FEEDBACK_ENTITY, CONF_OUTDOOR_TEMP_SENSOR):
            if entity_id := self.opt(key):
                watch.append(entity_id)
        if self._aux_entity:
            watch.append(self._aux_entity)
        if gas_sensor := self._cost_options().get("gas_usage_sensor"):
            watch.append(gas_sensor)
        watch = list(dict.fromkeys(watch))
        if watch:
            self._unsub.append(
                async_track_state_change_event(
                    self.hass, watch, self._handle_sensor_event
                )
            )
        rooms = list(dict.fromkeys(
            entity_id for key in (CONF_MAIN_TEMP_SENSOR, CONF_BEDROOM_TEMP_SENSOR)
            if (entity_id := self.opt(key))
        ))
        if rooms:
            # Identical reports renew freshness without a state_changed event.
            for track in (async_track_state_change_event, async_track_state_report_event):
                self._unsub.append(track(self.hass, rooms, self._handle_room_report))

    @callback
    def _handle_window_event(self, event: Event) -> None:
        state = event.data.get("new_state")
        self.window_contacts.observe(
            event.data["entity_id"], state.state if state else None
        )
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _handle_room_report(self, event: Event) -> None:
        self.alerts.observe_room(event.data["entity_id"], event.data.get("new_state"))
        self.hass.async_create_task(self.async_request_refresh())

    async def async_unload(self, *, save=True) -> None:
        if self.closed:
            return
        self.closed = True
        self.dispatch.close()
        await self.async_shutdown()
        await self.feedback.async_close()
        self._cancel_boundary_refresh()
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        if not save:
            return
        async with self._evaluation_lock:
            for write in (lambda: self._store.async_save(self._runtime_data()),
                          self.system.async_save, self.comfort.save):
                try:
                    await write()
                except Exception:
                    # The last verified command record remains authoritative.
                    # Don't leave HA with unloaded platforms and a loaded entry.
                    _LOGGER.exception("Climado could not save final state during unload")

    @callback
    def _handle_sensor_event(self, event: Event) -> None:
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        self.system.observe_event(event.data["entity_id"], new, old)
        self.alerts.observe_equipment(event.data["entity_id"], old, new)
        if old is not None and new is not None and old.state == new.state:
            if event.data.get("entity_id") == self.opt(CONF_OUTDOOR_TEMP_SENSOR):
                relevant = ("unit_of_measurement",)
            elif event.data.get("entity_id") in (self.opt(CONF_CLIMATE_ENTITY), self.opt(CONF_LOCAL_FEEDBACK_ENTITY)):
                relevant = (
                    "temperature", "preset_mode", "hvac_action", "current_temperature",
                    "active_sensors", "aux_heat", "equipment_running", "temperature_unit",
                    "min_temp", "max_temp", "target_temp_step", "hvac_modes",
                )
            else:
                return
            if all(old.attributes.get(k) == new.attributes.get(k) for k in relevant):
                return
        # Capture departure at the event, before the coordinator's debounce.
        self._update_presence()
        self._save_runtime()
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _handle_boundary(self, _now: datetime) -> None:
        """Refresh when a time-dependent control boundary is reached."""
        self._boundary_unsub = None
        self.hass.async_create_task(self.async_refresh())

    def _cancel_boundary_refresh(self) -> None:
        if self._boundary_unsub is not None:
            self._boundary_unsub()
            self._boundary_unsub = None

    def _schedule_boundary_refresh(
        self,
        now: datetime,
        night_start: time,
        night_end: time,
        plan,
        is_workday: bool,
    ) -> None:
        """Schedule the next rate, pre-cool, night, or profile boundary."""

        if self.closed:
            return
        utc_now = dt_util.as_utc(now)
        candidates = [next_wall(now, edge) for edge in (night_start, night_end, time.min)]
        for key in (CONF_MAIN_TEMP_SENSOR, CONF_BEDROOM_TEMP_SENSOR):
            entity_id = self.opt(key)
            if temperature_reading(self.hass, entity_id, now=now)["status"] == "ready":
                expiry = self.hass.states.get(entity_id).last_reported + INDOOR_MAX_AGE
                candidates.append(expiry)
        if self.opt(CONF_LOCAL_FEEDBACK_ENTITY):
            candidates.append(utc_now + timedelta(minutes=1))
        if self.opt(CONF_ALERTS_ENABLED, True) and (self.windows.busy or self._hvac_mode() == "heat" or self.system.error):
            candidates.append(utc_now + timedelta(minutes=1))
        if self.system.rest_required:
            candidates.append(utc_now + timedelta(seconds=5 if self.auto_fuel.phase else 60))
            if self.system.idle_since:
                candidates.append(self.system.idle_since + OFF_TIME)
        if self.system.pending:
            candidates.extend([utc_now + timedelta(seconds=5), self.system.pending["until"]])
        if self.auto_fuel.enabled:
            candidates.append(utc_now + timedelta(seconds=5 if self.auto_fuel.phase else 30))
        cost_options = self._cost_options()
        if cost_options.get("enabled"):
            # State reports can renew freshness without a state_changed event.
            candidates.append(utc_now + timedelta(minutes=1))
            outdoor = self.hass.states.get(self.opt(CONF_OUTDOOR_TEMP_SENSOR, ""))
            try:
                max_age = float(cost_options.get("outdoor_max_age_minutes", 30))
            except (ValueError, TypeError, OverflowError):
                max_age = 0
            if outdoor is not None and 1 <= max_age <= 120:
                expiry = outdoor.last_reported + timedelta(minutes=max_age)
                if expiry > utc_now:
                    candidates.append(expiry)
        deadlines = [self._prearrival_until, self._manual_hold_until, self._retry_at, self._release_retry_at, self.windows.retry_at, self.window_contacts.deadline]
        if self._prearrival_result:
            deadlines.append(self._prearrival_result[1] + _TRIP_RESULT_TTL)
        if self._absence_since is not None:
            deadlines.append(self._absence_since + timedelta(minutes=int(self.tune(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY))))
        for deadline in deadlines:
            if deadline is not None and deadline > utc_now:
                candidates.append(deadline)
        if self.manual_mode_until is not None:
            candidates.append(self.manual_mode_until)
        for rate_start, tier in plan.transitions(now, is_workday).items():
            candidates.append(rate_start)
            lead = tier.precool_lead
            if lead:
                candidates.append(rate_start - timedelta(minutes=lead))

        self._cancel_boundary_refresh()
        after = max(utc_now, dt_util.utcnow())
        boundary = min((t for t in candidates if t > after), default=after + timedelta(seconds=1))
        self._boundary_unsub = async_track_point_in_time(self.hass, self._handle_boundary, boundary)

    async def async_heading_home(self) -> bool:
        """Return from an away hold and begin explicit pre-arrival comfort."""
        async with self._evaluation_lock:
            mode = (self.data or {}).get("mode")
            if (self.closed or mode not in (MODE_AWAY, MODE_VACATION)
                    or self.manual_mode not in (MODE_AUTO, MODE_AWAY, MODE_VACATION)
                    or int(self.tune(CONF_PREARRIVAL_LEAD, DEFAULT_PREARRIVAL_LEAD)) <= 0
                    or self.system.pending or self.auto_fuel.phase or self._prearrival_active()):
                return False
            if not self.start_prearrival(force=True):
                return False
            self.vacation = False
            self.set_manual_mode(MODE_AUTO)
            self.clear_manual_hold()
        await self.async_request_refresh()
        return True

    def start_prearrival(self, lead_minutes=None, target=None, only_if_above=None, force=False, only_if_below=None) -> bool:
        self._sync_hvac_context()
        if self.windows.busy or not self.enabled or self._control_blocked():
            return False
        heating = self._hvac_mode() == "heat"
        if (heating and only_if_above is not None) or (not heating and only_if_below is not None):
            raise ValueError("Pre-arrival threshold does not match the thermostat mode")
        lead = int(lead_minutes if lead_minutes is not None else self.tune(CONF_PREARRIVAL_LEAD, DEFAULT_PREARRIVAL_LEAD))
        default_target = self.tune(CONF_HEAT_PREARRIVAL, DEFAULT_HEAT_PREARRIVAL) if heating else self.tune(CONF_PREARRIVAL_TARGET, DEFAULT_PREARRIVAL_TARGET)
        tgt = float(target if target is not None else default_target)
        if not math.isfinite(tgt) or not 0 <= lead <= 720:
            raise ValueError("Pre-arrival needs a finite target and duration from 0 to 720 minutes")
        threshold = only_if_above if only_if_above is not None else self.tune(CONF_PREARRIVAL_ONLY_IF_ABOVE, DEFAULT_PREARRIVAL_ONLY_IF_ABOVE)
        if heating:
            threshold = only_if_below if only_if_below is not None else tgt
        # `force` = explicit user intent (the physical button): never skip on the
        # only-if-above guard. The guard is for conditional/service callers.
        if not force and threshold is not None:
            current = temperature_reading(self.hass, self.opt(CONF_MAIN_TEMP_SENSOR))["value"]
            if not math.isfinite(float(threshold)):
                raise ValueError("Pre-arrival threshold must be finite")
            if current is None or not math.isfinite(current) or (current >= float(threshold) if heating else current <= float(threshold)):
                return False
        self._prearrival_started_at = dt_util.utcnow()
        self._prearrival_until = self._prearrival_started_at + timedelta(minutes=lead)
        self._prearrival_target = tgt
        self._prearrival_result = None
        return True

    def check_prearrival(self, expected_until: str) -> None:
        """Reject a stale card or duplicate tap under the evaluation lock."""
        if (self.closed or not self._prearrival_active() or self._prearrival_started_at is None
                or self._prearrival_until.isoformat() != expected_until):
            raise ServiceValidationError("Heading Home has changed or ended. Check the current trip.")

    async def async_extend_prearrival(self, expected_until: str) -> None:
        """Extend the observed trip without resetting its target, start or any holds."""
        async with self._evaluation_lock:
            self.check_prearrival(expected_until)
            if (not self.enabled or self.vacation or self.manual_mode != MODE_AUTO
                    or (self.data or {}).get("mode") != MODE_PREARRIVAL
                    or self.windows.busy or self.auto_fuel.phase or self.system.error or self._control_blocked()
                    or self._is_occupied() is not False or self._hvac_context != self._fuel_context()):
                raise ServiceValidationError("Heading Home cannot be extended in the current state")
            deadline = self._prearrival_until + _TRIP_EXTENSION
            if deadline > self._prearrival_started_at + _TRIP_LIMIT:
                raise ServiceValidationError("Heading Home can only be extended up to six hours")
            self._prearrival_until = deadline
        await self.async_request_refresh()

    def clear_prearrival(self, reason: str = "interrupted") -> None:
        if self._prearrival_until:
            now = dt_util.utcnow()
            self._prearrival_result = (
                ("expired", self._prearrival_until) if now >= self._prearrival_until else (reason, now)
            )
        self._prearrival_started_at = None
        self._prearrival_until = None
        self._prearrival_target = None

    def _prearrival_active(self) -> bool:
        return self._prearrival_until is not None and dt_util.utcnow() < self._prearrival_until

    def _prearrival_details(self) -> dict:
        """Ephemeral trip data. Never restore a running timer across a restart."""
        started, until = self._prearrival_started_at, self._prearrival_until
        result = None
        if self._prearrival_result:
            reason, at = self._prearrival_result
            if dt_util.utcnow() < at + _TRIP_RESULT_TTL:
                result = {"reason": reason, "at": at.isoformat()}
            else:
                self._prearrival_result = None
        return {
            "prearrival_active": self._prearrival_active(),
            "prearrival_started_at": started.isoformat() if started else None,
            "prearrival_until": until.isoformat() if until else None,
            "prearrival_target": self._prearrival_target,
            "prearrival_result": result,
        }

    # ---- helpers ----
    def _has_presence_sources(self):
        return bool(self.opt(CONF_PRESENCE_ENTITIES) or self.opt(CONF_OCCUPANCY_ENTITIES))

    def _is_occupied(self) -> bool | None:
        if not self._has_presence_sources():
            return None
        unknown = False
        for ent in self.opt(CONF_PRESENCE_ENTITIES, []):
            state = self.hass.states.get(ent)
            if state and state.state == "home":
                return True
            unknown |= state is None or state.state in _UNAVAILABLE
        for ent in self.opt(CONF_OCCUPANCY_ENTITIES, []):
            state = self.hass.states.get(ent)
            if state and state.state == "on":
                return True
            unknown |= state is None or state.state in _UNAVAILABLE
        return None if unknown else False

    def _update_presence(self) -> bool:
        occupied = self._is_occupied()
        if not self._has_presence_sources():
            self._absence_since = self._occupied = None
            self._night_away_allowed = False
        if occupied is not None:
            if occupied:
                self._absence_since = None
                self._night_away_allowed = False
            elif self._occupied is not False or self._absence_since is None:
                self._absence_since = dt_util.utcnow()
            self._occupied = occupied
        # Do not infer a departure from entities still loading at startup.
        return self._occupied is not False

    def _is_workday(self) -> bool:
        ent = self.opt(CONF_WORKDAY_SENSOR)
        if ent:
            state = self.hass.states.get(ent)
            if state is not None and state.state not in _UNAVAILABLE:
                return state.state == "on"
        return dt_util.now().weekday() < 5

    def _away_elapsed(self) -> bool:
        delay = int(self.tune(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY))
        return self._absence_since is not None and (dt_util.utcnow() - self._absence_since) >= timedelta(minutes=delay)

    # ---- manual-hold respect ----
    def clear_manual_hold(self) -> None:
        """Drop any respected manual hold (explicit user action or expiry).

        Also re-baselines command tracking: the thermostat still carries the
        user's hold at this point, so without a reset the very next evaluation
        would see actual != last-commanded and instantly re-latch the hold
        (Resume would never resume; expiry would re-arm forever). With the
        baseline cleared, detection stays disarmed until the engine's next
        write re-establishes it.
        """
        self._manual_hold = None
        self._manual_hold_until = None
        self._last_commanded = None
        self._pending_command = None
        self._retry_at = None
        self._command_error = None
        self.comfort.reset_attempts()

    def _thermostat_actual(self) -> tuple | None:
        """The thermostat's current commanded state as ("preset", p) / ("temp", t)."""
        state = self.hass.states.get(self.opt(CONF_CLIMATE_ENTITY))
        if state is None or state.state in _UNAVAILABLE:
            return None
        preset = state.attributes.get("preset_mode")
        if preset and preset not in ("temp", "none"):
            return ("preset", preset)
        temp = self._reported_target()
        return ("temp", temp) if temp is not None else None

    def _matches_command(self, actual: tuple | None) -> bool:
        return self._commands_match(self._last_commanded, actual)

    @staticmethod
    def _commands_match(cmd: tuple | None, actual: tuple | None) -> bool:
        if cmd is None or actual is None:
            return False
        if cmd[0] != actual[0]:
            return False
        if cmd[0] == "preset":
            return cmd[1] == actual[1]
        return abs(float(cmd[1]) - float(actual[1])) < 0.3

    def _next_boundary(self, now: datetime, night_start: time, night_end: time) -> datetime:
        """Next night-window edge after ``now`` (the 'next transition' a hold lasts to)."""
        return min(next_wall(now, t) for t in (night_start, night_end))

    def _climate_attr(self, key):
        state = self.hass.states.get(self.opt(CONF_CLIMATE_ENTITY))
        return state.attributes.get(key) if state and state.state not in _UNAVAILABLE else None

    def _hvac_mode(self):
        state = self.hass.states.get(self.opt(CONF_CLIMATE_ENTITY))
        return state.state if state else "unavailable"

    def native_vacation(self) -> bool:
        """Ecobee deletes a running vacation when asked for another preset."""
        return self._climate_attr("preset_mode") == "vacation"

    def thermostat_matches(self):
        entity = self.opt(CONF_CLIMATE_ENTITY)
        return entity == self.windows.climate_entity and registry_key(self.hass, entity) == self.thermostat_key

    def equipment_key(self):
        return [self.thermostat_key, registry_key(self.hass, self._aux_entity)]

    def celsius_supported(self):
        return celsius_supported(self.hass, self.windows.climate_entity)

    def _control_blocked(self):
        if not self.thermostat_matches():
            return "thermostat_changed"
        if self.native_vacation():
            return "native_vacation"
        if self.dispatch.busy or self.dispatch.stopping:
            return "equipment_call_pending"
        if self.feedback.mode_disagrees():
            return "feedback_mode_mismatch"
        mode = self._hvac_mode()
        if mode not in ("heat", "cool"):
            return "thermostat_off" if mode == "off" else "unsupported_hvac_mode"
        if mode == "heat" and not self.opt(CONF_HEATING_ENABLED, False):
            return "heating_not_enabled"
        if not self.celsius_supported():
            return "unsupported_temperature_unit"
        if self.system.unconfirmed or self.system.pending:
            return "system_mode_unconfirmed"
        return None

    def _sync_hvac_context(self):
        context = self._fuel_context()
        previous = self._hvac_context
        if context[0] in _UNAVAILABLE:
            return
        if previous and context[0] == previous[0] == "heat" and context[1] is None:
            # Keep the last known source and any external hold across outages.
            return
        mode_changed = previous and context[0] != previous[0]
        fuel_changed = (previous and context[0] == previous[0] == "heat"
                        and previous[1] is not None and context[1] != previous[1])
        if mode_changed or fuel_changed:
            self.clear_prearrival()
            self.clear_manual_hold()
            self._release_retry_at = None
            self._commanded_at = None
            if not self.windows.busy:
                self.comfort.forget_owner()
        self._hvac_context = context

    def _aux_selection(self):
        if not self.thermostat_matches():
            return None
        if self._aux_entity and not valid_aux_entity(self.hass, self.windows.climate_entity, self._aux_entity):
            return None
        return aux_selection(self.hass, self.opt(CONF_CLIMATE_ENTITY), self._aux_entity)

    def _fuel_context(self):
        return (self._hvac_mode(), self._aux_selection())

    def _next_transition(self, now, night_start, night_end, is_night, plan, is_workday):
        """Soonest upcoming mode/rate change, as {at (UTC iso), label} for the card."""

        events: list[tuple[datetime, str]] = []
        if is_night:
            events.append((next_wall(now, night_end), "Day"))
        else:
            if night_start != night_end:
                events.append((next_wall(now, night_start), "Sleep"))
            for st, tier in plan.transitions(now, is_workday).items():
                events.append((st, tier.name))
                lead = tier.precool_lead
                if lead:
                    events.append((st - timedelta(minutes=lead), "Pre-cool"))
        events = [(w, l) for w, l in events if w > dt_util.as_utc(now)]
        if not events:
            return None
        when, label = min(events, key=lambda e: e[0])
        return {"at": dt_util.as_utc(when).isoformat(), "label": label}

    def _record_command(self, command: tuple, wrote: bool) -> None:
        if wrote:
            self._pending_command = command
            self._retry_at = self._commanded_at + _MANUAL_GRACE
            # Only branches that outrank a manual hold can write while one is
            # active (away/vacation/pre-arrival/forced). Once the engine has
            # overwritten the thermostat, the hand adjustment is moot — drop it
            # so control resumes normally afterwards. (Inline, NOT via
            # clear_manual_hold(): that would null the baseline we just set.)
            self._manual_hold = None
            self._manual_hold_until = None
        else:
            self._last_commanded = command
            self._pending_command = None
            self._retry_at = None
        self._command_error = None

    def _confirm_pending(self) -> None:
        pending = self._pending_command
        observed = self.feedback.cloud()
        if (not pending or not observed or not self._commanded_at
                or observed.last_reported < self._commanded_at
                or observed.last_reported > dt_util.utcnow()):
            return
        actual = self._thermostat_actual()
        if self._commands_match(pending, actual):
            # A value first seen hours later can be a new user or schedule
            # hold. Show the match, but never acquire permission to release it.
            if self.comfort.dispatched and dt_util.utcnow() - self._commanded_at <= _MANUAL_GRACE:
                self.comfort.confirm(pending)
            else:
                self.comfort.forget_owner()
                self.comfort.reset_attempts()
            self._record_command(pending, wrote=False)
        elif (actual and self.comfort.before and not self._commands_match(self.comfort.before, actual)
              and observed.last_reported > self._commanded_at):
            # Another adjustment while a write was pending supersedes it.
            self._pending_command = self._retry_at = None
            self._last_commanded, self._commanded_at = self.comfort.before, None
            self._command_error = None
            self.comfort.reset_attempts()
            self.comfort.forget_owner()

    async def _send_command(self, command: tuple, *, protect_cycle=False) -> bool:
        """Wait for the service, then require a matching reported state."""
        if self._control_blocked():
            return False
        context = self._fuel_context()
        if command == self._pending_command and self._retry_at and dt_util.utcnow() < self._retry_at:
            return False
        service = "set_temperature" if command[0] == "temp" else "set_preset_mode"
        key = "temperature" if command[0] == "temp" else "preset_mode"
        actual = self._thermostat_actual()
        if not self.comfort.begin(command):
            return False
        self._retry_at = dt_util.utcnow() + _MANUAL_GRACE
        try:
            await self.comfort.save()
            if (not self.enabled or self._control_blocked() or self.windows.busy
                    or context != self._fuel_context() or self._thermostat_actual() != actual
                    or command[0] == "temp" and self._bounded_target(command[1]) != command[1]
                    or command != self._pending_command
                    or protect_cycle and self.auto_fuel.running_cycle()):
                self._pending_command = self._retry_at = None
                self.comfort.reset_attempts()
                return False
            self._commanded_at = dt_util.utcnow()
            self.comfort.dispatched = True
            await self.dispatch.async_call(
                "climate", service,
                {"entity_id": self.opt(CONF_CLIMATE_ENTITY), key: command[1]},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001
            if context != self._fuel_context():
                self._sync_hvac_context()
                return False
            self._command_error = str(err) or type(err).__name__
            self._retry_at = dt_util.utcnow() + _RETRY_DELAY
            self.feedback.request_refresh()
            _LOGGER.error("Climado command %s failed: %s", command, err)
            return False
        if context != self._fuel_context():
            self._sync_hvac_context()
            return False
        self._record_command(command, wrote=True)
        self.feedback.request_refresh()
        self._confirm_pending()
        return self._pending_command is None

    def _plan(self):
        coast = float(self.tune(CONF_ONPEAK_COAST, DEFAULT_ONPEAK_COAST))
        lead = int(self.tune(CONF_PRECOOL_LEAD, DEFAULT_PRECOOL_LEAD))
        depth = float(self.tune(CONF_PRECOOL_DEPTH, DEFAULT_PRECOOL_DEPTH))
        if self._hvac_mode() != "cool":
            # No electricity-driven heating target offsets.
            coast, lead, depth = 0.0, 0, 0.0
        if self.opt(CONF_ELECTRICITY_PLAN, "ULO") == "TOU":
            return default_tou_plan(dt_util.now(), coast, lead, depth)
        custom = self.opt(CONF_RATE_PLAN)
        if isinstance(custom, dict) and custom.get("weekday") and custom.get("weekend"):
            try:
                return plan_from_schedule(
                    custom["weekday"], custom["weekend"], coast, lead, depth
                )
            except (ValueError, TypeError, KeyError):
                _LOGGER.warning("Climado: invalid stored rate plan; using ULO default")
        return default_ulo_plan(coast, lead, depth)

    # ---- core evaluation ----
    async def _evaluate_auto_windows(self):
        enabled = self.opt(CONF_AUTO_WINDOWS, False)
        contacts = self.opt(CONF_WINDOW_CONTACTS, [])
        was_active = self.windows.active
        if not enabled or not contacts:
            self.window_contacts = WindowContacts()
            self._auto_windows_state = {
                "enabled": enabled,
                "status": "disabled" if not enabled else "not_configured",
            }
            if self.windows.automatic or (self.windows.require_closed and not self.windows.active):
                # Removing monitoring must not unexpectedly restart equipment.
                await self.windows.async_set_owners(manual=True, automatic=False)
        else:
            active, state = self.window_contacts.evaluate(
                self.hass, contacts, self.windows.automatic or bool(
                    self.windows.require_closed and self.windows.restore
                    and self.windows.restore.get("phase") in ("paused", "pausing")
                ),
                self.tune(CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY),
                self.tune(CONF_WINDOW_CLOSE_DELAY, DEFAULT_WINDOW_CLOSE_DELAY),
            )
            self._auto_windows_state = {
                **state, "enabled": True,
                "open_names": [
                    self.hass.states.get(entity_id).name for entity_id in state["open_entities"]
                ],
            }
            await self.windows.async_set_owners(automatic=active)
        if self.windows.active and not was_active:
            self.clear_prearrival()
            self.clear_manual_hold()

    def _publish_observation(self):
        """Report an acknowledgement or refusal without evaluating comfort."""
        if self.closed:
            return
        now = dt_util.now()
        plan = self._plan()
        tier = plan.tier_at(now, self._is_workday())
        data = dict(self.data or self._state("inactive", "observing", None, tier, self._occupied, False))
        data.update(system_control=self.system.snapshot(), auto_fuel=self.auto_fuel.snapshot(),
                    fuel_control="ulo" if self.auto_fuel.enabled else "manual",
                    hvac_mode=self._hvac_mode(), hvac_action=self._climate_attr("hvac_action"),
                    thermostat_feedback=self.feedback.snapshot(),
                    selected_source=selected_source(self._hvac_mode(), self._aux_selection()),
                    running_source=running_source(self._climate_attr("equipment_running"), self._climate_attr("hvac_action")))
        data["heating_alerts"] = self.alerts.update(data)
        self.async_set_updated_data(data)
        self._schedule_boundary_refresh(
            now, _parse_time(self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START)),
            _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END)), plan, self._is_workday(),
        )

    async def async_set_system_mode(self, mode, source=None, context=None):
        stop = mode == "off" and source is None
        if stop:
            self.dispatch.request_stop()
        try:
            async with self._evaluation_lock:
                try:
                    abandon = self.windows.can_abandon and stop
                    await self.system.async_set(mode, source, context, force=abandon)
                    if abandon:
                        await self.windows.async_abandon()
                except Exception:
                    self._publish_observation()
                    raise
        finally:
            if stop:
                self.dispatch.finish_stop()
        await self.async_refresh()

    async def async_set_fuel_automation(self, enabled):
        # An in-progress evaluation can be saving an automatic stop or start.
        # Make a queued cancellation visible before waiting for that lock.
        if not enabled:
            self.auto_fuel.disable_requests += 1
        try:
            async with self._evaluation_lock:
                try:
                    await self.auto_fuel.set_enabled(enabled)
                except Exception:
                    self._publish_observation()
                    raise
        finally:
            if not enabled:
                self.auto_fuel.disable_requests -= 1
        await self.async_refresh()

    async def async_recover_fuel_automation(self):
        async with self._evaluation_lock:
            try:
                await self.auto_fuel.recover()
            finally:
                self._publish_observation()

    async def async_set_electricity_plan(self, plan):

        if plan not in ("ULO", "TOU"):
            raise ServiceValidationError("Choose ULO or TOU")
        async with self._evaluation_lock:
            if self.auto_fuel.phase:
                raise ServiceValidationError("Wait for the heating-source change to finish")
            if plan == "TOU" and self.auto_fuel.enabled:
                await self.auto_fuel.set_enabled(False)
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_ELECTRICITY_PLAN: plan}
            )
        await self.async_request_refresh()

    async def async_set_windows_open(self, active):
        stop = active and not self.windows.manual
        if stop:
            self.dispatch.request_stop()
        try:
            async with self._evaluation_lock:
                if self.windows.manual == active:
                    return
                await self.windows.async_set_active(active)
                self.clear_prearrival()
                self.clear_manual_hold()
        finally:
            if stop:
                self.dispatch.finish_stop()
        await self.async_refresh()

    async def _async_update_data(self) -> dict:
        # Boundary and entity refreshes may overlap while a service is running.
        async with self._evaluation_lock:
            if self.closed:
                return self.data or {}
            try:
                data = await self._evaluate()
                now = dt_util.now()
                plan = self._plan()
                workday = self._is_workday()
                tier = plan.tier_at(now, workday)
                scheme = self.opt(CONF_ELECTRICITY_PLAN, "ULO")
                data.update(electricity_plan=scheme,
                            electricity_price=electricity_price(scheme, tier.tier_id, now),
                            next_rate_change=plan.next_change(
                                now, workday, tou=scheme == "TOU", workday_sensor=bool(self.opt(CONF_WORKDAY_SENSOR))
                            ),
                            tier=tier.name, tier_id=tier.tier_id, rate_plan=plan_to_dict(plan))
                data["heat_advisory"] = heat_advisory(
                    self.hass, self.opt(CONF_HEAT_COST, {}), self.opt(CONF_OUTDOOR_TEMP_SENSOR), tier.tier_id, now,
                )
                if scheme == "TOU":
                    data["heat_advisory"] = {
                        "status": "unavailable", "reason": "rate_plan_mismatch",
                        "preferred_source": None, "automatic_switching": False,
                        "tier_id": tier.tier_id,
                    }
                advisory = data["heat_advisory"]
                advisory.update(observation_only=True, selected_source=data.get("selected_source"))
                observation = (advisory["status"], advisory.get("preferred_source"), advisory["reason"], data.get("selected_source"))
                if advisory["status"] != "disabled" and observation != self._last_fuel_observation:
                    _LOGGER.info("Climado fuel observation (no switching): status=%s preferred=%s reason=%s selected=%s", *observation)
                self._last_fuel_observation = observation
                data["heating_alerts"] = self.alerts.update(data)
                await self.system.async_save()
                await self.comfort.save()
                return data
            finally:
                self._save_runtime()
                self._schedule_boundary_refresh(
                    dt_util.now(),
                    _parse_time(self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START)),
                    _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END)),
                    self._plan(), self._is_workday(),
                )

    async def _evaluate(self) -> dict:
        self.system.confirm()
        self.system.observe_rest()
        await self._evaluate_auto_windows()
        await self.system.async_reconcile_stop()
        # Fuel and comfort must see the same hold at a schedule boundary. In
        # particular, Ecobee's early Home preset stops blocking fuel at 07:00.
        if self._manual_hold_until and dt_util.utcnow() >= self._manual_hold_until:
            # Do not erase an in-flight comfort command when retiring the baseline.
            self._manual_hold = None
            self._manual_hold_until = None
            self._last_commanded = None
        if self._hvac_context == self._fuel_context():
            self._confirm_pending()
        fuel_transition = await self.auto_fuel.step(
            self._plan().tier_at(dt_util.now(), self._is_workday()).tier_id
        )
        released_before_pause = self._released
        self._sync_hvac_context()
        control_context = self._fuel_context()
        now = dt_util.now()
        occupied = self._update_presence()

        night_start = _parse_time(self.tune(CONF_NIGHT_START, DEFAULT_NIGHT_START))
        night_end = _parse_time(self.tune(CONF_NIGHT_END, DEFAULT_NIGHT_END))
        is_night = night_window_start(now, night_start, night_end) is not None
        is_workday = self._is_workday()
        plan = self._plan()
        if (
            self.manual_mode_until is not None
            and dt_util.utcnow() >= self.manual_mode_until
        ):
            self.manual_mode = MODE_AUTO
            self.manual_mode_until = None

        # Night away-latch (Nest/ecobee style): only allow Away overnight if the
        # house was already empty/away at the moment night began. Once anyone is
        # present during the night, latch it off for the rest of the night.
        window_start = night_window_start(now, night_start, night_end)
        if window_start != self._night_window_start:
            self._night_window_start = window_start
            delay = timedelta(minutes=int(self.tune(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY)))
            self._night_away_allowed = bool(
                is_night and not occupied and self._absence_since
                and self._absence_since + delay <= window_start
            )
        if is_night and occupied:
            self._night_away_allowed = False

        if self._prearrival_until and (not self._prearrival_active() or occupied):
            self.clear_prearrival("arrived" if self._is_occupied() is True else "interrupted")

        if self.native_vacation():
            # This is a thermostat event, independent of our Vacation switch.
            # A night boundary, restart or disable must never end the event.
            self.clear_prearrival()
            self.clear_manual_hold()
            self.comfort.forget_owner()
            return self._state(
                MODE_THERMOSTAT_PRESET, "native_vacation", self._reported_target(),
                plan.tier_at(now, is_workday), occupied, is_night,
            )

        if self.windows.busy:
            restore = self.windows.restore
            released = restore.get("released", True) if restore else released_before_pause
            if await self.windows.async_step(released):
                self.clear_prearrival()
                self.clear_manual_hold()
                return self._state("windows_open", "windows_open" if self.windows.active else "windows_restoring", None, plan.tier_at(now, is_workday), occupied, is_night, rate_plan=plan_to_dict(plan))
            self._sync_hvac_context()
            control_context = self._fuel_context()
            plan = self._plan()

        if fuel_transition:
            return self._state("inactive", "fuel_transition", None, plan.tier_at(now, is_workday), occupied, is_night, rate_plan=plan_to_dict(plan))

        if self.system.pending:
            return self._state("inactive", "system_mode_pending", None, plan.tier_at(now, is_workday), occupied, is_night, rate_plan=plan_to_dict(plan))

        if self.system.unconfirmed:
            return self._state("inactive", "system_mode_unconfirmed", None, plan.tier_at(now, is_workday), occupied, is_night)

        if not self.enabled:
            # Hand the thermostat cleanly back to its native schedule (once per
            # disable): otherwise our last hold persists ("until you change it")
            # and silently blocks the ecobee's own comfort schedule.
            await self._release_if_owned()
            return self._state(MODE_DISABLED, "disabled", None, None, occupied, is_night)
        if blocked := self._control_blocked():
            self.clear_prearrival()
            if blocked == "heating_not_enabled":
                await self._release_if_owned()
            return self._state("inactive", blocked, None, plan.tier_at(now, is_workday), occupied, is_night, rate_plan=plan_to_dict(plan))
        self._release_retry_at = None

        comfort_home = float(self.tune(CONF_COMFORT_HOME, DEFAULT_COMFORT_HOME))
        away_temp = float(self.tune(CONF_AWAY_TEMP, DEFAULT_AWAY_TEMP))
        vacation_temp = float(self.tune(CONF_VACATION_TEMP, DEFAULT_VACATION_TEMP))
        if self._hvac_mode() == "heat":
            comfort_home = float(self.tune(CONF_HEAT_HOME, DEFAULT_HEAT_HOME))
            away_temp = float(self.tune(CONF_HEAT_AWAY, DEFAULT_HEAT_AWAY))
            vacation_temp = float(self.tune(CONF_HEAT_VACATION, DEFAULT_HEAT_VACATION))
        forced = self.manual_mode if self.manual_mode in (
            MODE_HOME, MODE_AWAY, MODE_SLEEP, MODE_VACATION
        ) else None

        # External thermostat changes (auto mode only) are honored until the
        # next night-window transition. Ecobee exposes scheduled presets and
        # user-selected presets identically; do not claim they are manual.
        # Temperature holds retain manual-hold semantics, like
        # ecobee's "hold until next transition". Explicit select choices,
        # Resume, vacation/away/pre-arrival all supersede it.
        actual = self._thermostat_actual()
        if forced is None and not self.vacation:
            # Once confirmation arrives, a later adjustment is external even
            # when the thermostat reported it within our polling grace period.
            grace_over = self._pending_command is None and self._last_commanded is not None
            if (
                self._manual_hold_until is None
                and grace_over
                and actual is not None
                and not self._matches_command(actual)
            ):
                self.comfort.forget_owner()
                self._manual_hold = actual
                self._manual_hold_until = self._next_boundary(now, night_start, night_end)
                _LOGGER.info(
                    "Climado: external thermostat change detected (%s); respecting until %s",
                    actual,
                    self._manual_hold_until,
                )
            elif self._manual_hold_until is not None and actual is not None:
                self._manual_hold = actual  # Thermostat changed again during the hold.

        tier = plan.tier_at(now, is_workday)

        if self.vacation or forced == MODE_VACATION:
            mode, action, reason = MODE_VACATION, ("temp", vacation_temp), "vacation"
        elif forced == MODE_AWAY:
            mode, action, reason = MODE_AWAY, ("temp", away_temp), "manual_away"
        elif self._prearrival_active():
            mode, action = MODE_PREARRIVAL, ("temp", float(self._prearrival_target))
            reason = "pre_arrival_heat" if self._hvac_mode() == "heat" else "pre_arrival"
        elif (
            forced is None
            and not occupied
            and self._away_elapsed()
            and (not is_night or self._night_away_allowed)
        ):
            mode, action, reason = MODE_AWAY, ("temp", away_temp), "away"
        elif forced is None and self._manual_hold_until is not None:
            # Respect native presets as well as temperature holds, without
            # fighting a thermostat schedule that ends Sleep before ours.
            preset = self._manual_hold and self._manual_hold[0] == "preset"
            mode = MODE_THERMOSTAT_PRESET if preset else MODE_MANUAL_HOLD
            action, reason = ("none", None), mode
        elif forced == MODE_SLEEP or (is_night and forced != MODE_HOME):
            # Hand control to the ecobee's native Sleep comfort (Bedroom sensor):
            # a true closed loop on the bedroom that reaches target and cycles off,
            # which outperforms a computed main-floor hold for a hot 2nd-floor room.
            # Also honors a manual "sleep" override at any time of day.
            mode, action = MODE_SLEEP, ("preset", "sleep")
            reason = "manual_sleep" if forced == MODE_SLEEP else "night/ecobee-sleep"
            if self._hvac_mode() == "heat" and self.tune(CONF_HEAT_SLEEP_ENABLED, False):
                action = ("temp", float(self.tune(CONF_HEAT_SLEEP, DEFAULT_HEAT_SLEEP)))
                reason = "sleep/climado-target"
        else:
            offset, rtier = rate_offset(plan, now, is_workday)
            mode, action, reason = MODE_HOME, ("temp", comfort_home + offset), f"home/{rtier}"

        desired = None
        if action[0] == "preset":
            applied = await self._apply_preset(action[1])
            target = applied
        elif action[0] == "none":
            # Report the observed target, but do not issue another command.
            target = self._manual_hold[1] if self._manual_hold and self._manual_hold[0] == "temp" else None
            if mode == MODE_THERMOSTAT_PRESET:
                target = self._reported_target()
            applied = None
        else:
            target = action[1]
            reported = self._reported_target()
            retry_due = (self._pending_command and self._retry_at and dt_util.utcnow() >= self._retry_at
                         and not self.auto_fuel.missing_report and self.auto_fuel._idle())
            if (mode == MODE_HOME and forced is None and self.auto_fuel.defer_home_raise
                    and (reported is None or target > reported) and not retry_due):
                # Do not start or prolong a compressor cycle with a scheduled
                # increase. Leave the current thermostat target in force.
                reason, target, applied = "home/waiting-for-gas", reported, None
            else:
                desired = target
                target = self._bounded_target(desired)
                protect_cycle = (
                    mode == MODE_HOME and forced is None and self.auto_fuel.enabled
                    and self._hvac_mode() == "heat" and self._aux_selection() is not True
                    and tier.tier_id != "ultra_low" and (reported is None or desired > reported)
                )
                applied = await self._apply(target, protect_cycle=protect_cycle)
                if protect_cycle and applied is None and not self._pending_command and self.auto_fuel.running_cycle():
                    reason, target, desired = "home/waiting-for-gas", self._reported_target(), None
        if control_context != self._fuel_context():
            # A service awaited above may finish after the user changes modes.
            # Never publish its old target as the new season's resolved target.
            self._sync_hvac_context()
            return self._state("inactive", "thermostat_mode_changed", None, tier, occupied, is_night, rate_plan=plan_to_dict(self._plan()))
        state = self._state(
            mode, reason, target, tier, occupied, is_night, applied, plan_to_dict(plan)
        )
        state["desired_target"] = desired
        state["target_limited"] = desired is not None and target is not None and target != desired
        if mode == MODE_PREARRIVAL and self._prearrival_until and self._absence_since and (
            forced is None and self._is_occupied() is False
        ):
            # Predict Away only if the same absence would satisfy both the
            # away delay and the overnight latch at expiry. The actual
            # evaluation still uses live conditions and thermostat limits.
            end = self._prearrival_until.astimezone(now.tzinfo)
            window = night_window_start(end, night_start, night_end)
            away_at = self._absence_since + timedelta(minutes=int(self.tune(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY)))
            if (away_at <= (window or self._prearrival_until)
                    and (window is None or window != self._night_window_start or self._night_away_allowed)):
                state["prearrival_away_target"] = self._bounded_target(away_temp, preview=True)
        state["is_workday"] = is_workday
        state["rate_profile"] = "weekday" if is_workday else "weekend"
        state["hvac_action"] = self._climate_attr("hvac_action")
        state["thermostat_target"] = self._reported_target()
        state["control_temperature"] = self._climate_attr("current_temperature")
        climate = self.hass.states.get(self.opt(CONF_CLIMATE_ENTITY))
        state["thermostat_updated_at"] = climate.last_reported.isoformat() if climate else None
        # Which sensor the thermostat is regulating right now (bedroom during the
        # ecobee Sleep handoff, else the main-floor thermostat sensor).
        state["regulating"] = "bedroom" if mode == MODE_SLEEP or (
            mode == MODE_THERMOSTAT_PRESET and self._manual_hold == ("preset", "sleep")
        ) else "main"
        if reason == "sleep/climado-target":
            # A temperature hold does not establish which Ecobee sensors participate.
            state["regulating"] = "thermostat"
        state["next_transition"] = self._next_transition(
            now, night_start, night_end, is_night, plan, is_workday
        )
        return state

    def _reported_target(self):
        try:
            target = float(self._climate_attr("temperature"))
        except (TypeError, ValueError):
            return None
        return target if math.isfinite(target) else None

    def _bounded_target(self, target, *, preview=False):
        attrs = self.feedback.cloud().attributes
        try:
            limits = (attrs.get("min_temp"), attrs.get("max_temp"), attrs.get("target_temp_step"))
            if any(value is None or isinstance(value, bool) for value in limits):
                raise ValueError
            dmin, dmax, step = map(float, limits)
            value = float(target)
            if not all(math.isfinite(v) for v in (value, dmin, dmax, step)) or step <= 0 or dmin > dmax:
                raise ValueError
            value = min(dmax, max(dmin, value))
            return min(dmax, max(dmin, round(value / step) * step))
        except (TypeError, ValueError, OverflowError):
            # Preserve any earlier in-flight request and its attempt budget.
            if not preview:
                self._command_error = "Invalid thermostat target or limits"
            return None

    async def _apply(self, value, *, protect_cycle=False):
        if value is None or self._control_blocked():
            return None
        command = ("temp", value)
        if self._commands_match(command, self._thermostat_actual()) and self._pending_command is None:
            self._record_command(command, wrote=False)
            return self._reported_target()
        return self._reported_target() if await self._send_command(command, protect_cycle=protect_cycle) else None

    async def _release_if_owned(self):
        if self._pending_command:
            self._command_error = "A previous hold is unconfirmed. Check the thermostat before resuming its schedule."
            self.feedback.request_refresh()
        elif not self._released and (self._release_retry_at is None or dt_util.utcnow() >= self._release_retry_at):
            self._released = await self.comfort.release()

    async def _apply_preset(self, preset):
        """Hand control to an ecobee comfort setting (Sleep -> Bedroom sensor).

        The ecobee then runs its own closed loop on that comfort's assigned
        sensor and cycles off when satisfied. Idempotent: skips if already active.
        """
        ent = self.opt(CONF_CLIMATE_ENTITY)
        state = self.hass.states.get(ent)
        if state is None:
            _LOGGER.warning("Climado: climate entity %s not found", ent)
            return None
        if self._control_blocked():
            return None
        command = ("preset", preset)
        if state.attributes.get("preset_mode") == preset and self._pending_command is None:
            self._record_command(("preset", preset), wrote=False)
            return self._reported_target()  # already active; avoid churn
        return self._reported_target() if await self._send_command(command) else None

    def _state(self, mode, reason, target, tier, occupied, is_night, applied=None, rate_plan=None) -> dict:
        rooms = {
            "main": temperature_reading(self.hass, self.opt(CONF_MAIN_TEMP_SENSOR)),
            "bedroom": temperature_reading(self.hass, self.opt(CONF_BEDROOM_TEMP_SENSOR)),
        }
        return {
            "system_control": self.system.snapshot(),
            "thermostat_feedback": self.feedback.snapshot(),
            "thermostat_updated_at": self.feedback.cloud().last_reported.isoformat() if self.feedback.cloud() else None,
            "hvac_mode": self._hvac_mode(),
            "heating_enabled": self.opt(CONF_HEATING_ENABLED, False),
            "fuel_control": "ulo" if self.auto_fuel.enabled else "manual",
            "auto_fuel": self.auto_fuel.snapshot(),
            "aux_heat": self._aux_selection(),
            "aux_heat_entity": self._aux_entity,
            "fuel_discovery_error": self._fuel_discovery_error,
            "selected_source": selected_source(self._hvac_mode(), self._aux_selection()),
            "running_source": running_source(self._climate_attr("equipment_running"), self._climate_attr("hvac_action")),
            "equipment_running": self._climate_attr("equipment_running"),
            "hvac_action": self._climate_attr("hvac_action"),
            "thermostat_target": self._reported_target(),
            "control_temperature": self._climate_attr("current_temperature"),
            "main_temp": rooms["main"]["value"],
            "bedroom_temp": rooms["bedroom"]["value"],
            "room_readings": rooms,
            "is_workday": self._is_workday(),
            "rate_profile": "weekday" if self._is_workday() else "weekend",
            "mode": mode,
            "windows_open": self.windows.active,
            "windows_manual": self.windows.manual,
            "windows_automatic": self.windows.automatic,
            "auto_windows": self._auto_windows_state,
            "windows_restoring": not self.windows.active and self.windows.restore is not None,
            "windows_restoration": self.windows.restoration,
            "windows_error": self.windows.error,
            "windows_pending": self.windows.retry_at is not None,
            "reason": reason,
            "target": target,
            "applied": applied,
            "command_pending": self._pending_command is not None,
            "command_pending_since": self.comfort.first.isoformat() if self.comfort.first else None,
            "command_attempts": self.comfort.attempts,
            "hold_owned": self.comfort.owned is not None,
            "release_pending": self.comfort.releasing or self._release_retry_at is not None,
            "command_error": self._command_error,
            "tier": tier.name if tier is not None else None,
            "tier_id": tier.tier_id if tier is not None else None,
            "rate_plan": rate_plan,
            "occupied": occupied,
            "presence_configured": self._has_presence_sources(),
            "is_night": is_night,
            "night_away_allowed": self._night_away_allowed,
            "vacation": self.vacation,
            "enabled": self.enabled,
            "manual_mode": self.manual_mode,
            "manual_mode_until": self.manual_mode_until.isoformat()
            if self.manual_mode_until
            else None,
            **self._prearrival_details(),
            "manual_hold_active": self._manual_hold_until is not None,
            "manual_hold_until": self._manual_hold_until.isoformat()
            if self._manual_hold_until
            else None,
            "manual_hold_value": list(self._manual_hold) if self._manual_hold else None,
        }
