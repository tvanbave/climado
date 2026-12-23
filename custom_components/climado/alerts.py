"""Advisory heating checks. Never change HVAC, fan or window-pause state."""

from datetime import timedelta
from math import isfinite

from homeassistant.components import persistent_notification
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALERT_DELAY,
    CONF_ALERT_HEAT_MINUTES,
    CONF_ALERT_LOW_TEMP,
    CONF_ALERT_MIN_RISE,
    CONF_ALERT_NOTIFICATIONS,
    CONF_ALERTS_ENABLED,
    CONF_BEDROOM_TEMP_SENSOR,
    CONF_MAIN_TEMP_SENSOR,
)
from .fuel import running_source
from .temperature import INDOOR_MAX_AGE, temperature_reading

ISSUES = ("windows_cold", "command_failed", "heat_not_improving")


class HeatingAlerts:
    def __init__(self, coordinator):
        self.c = coordinator
        self._cold_since = None
        self._heat_sample = None
        self._notified = set()
        self._initialized = False

    def _setting(self, key, default, minimum, maximum):
        try:
            value = float(self.c.tune(key, default))
            return value if isfinite(value) and minimum <= value <= maximum else default
        except (TypeError, ValueError):
            return default

    def _temperature(self, entity_id, attribute=None):
        return temperature_reading(self.c.hass, entity_id, attribute=attribute)["value"]

    def observe_room(self, entity, state):
        """A brief warm or invalid sample must break continuous cold time."""
        if not self._cold_since:
            return
        try:
            value = (
                float(state.state)
                if state and state.attributes.get("unit_of_measurement") == "°C"
                else None
            )
        except (ValueError, TypeError, OverflowError):
            value = None
        for key in tuple(self._cold_since):
            if key[0] == entity and (
                value is None
                or not isfinite(value)
                or value >= key[1]
                or not timedelta(0) <= state.last_reported - self._cold_since[key][1] <= INDOOR_MAX_AGE
            ):
                self._cold_since.pop(key)

    def observe_equipment(self, entity, old, new):
        """Capture intervening cycle, source or sensor changes before debounce."""
        if not self._heat_sample:
            return
        if entity == self.c._aux_entity:
            if not old or not new or old.state != new.state:
                self._heat_sample = None
            return
        if entity != self.c.windows.climate_entity:
            return

        def cycle(state):
            if not state:
                return None
            attrs = state.attributes
            return (
                state.state,
                attrs.get("hvac_action"),
                attrs.get("aux_heat"),
                running_source(attrs.get("equipment_running"), attrs.get("hvac_action")),
                attrs.get("temperature"),
                attrs.get("preset_mode"),
                attrs.get("active_sensors"),
                attrs.get("temperature_unit"),
            )

        try:
            temp = float(new.attributes.get("current_temperature")) if new else None
        except (TypeError, ValueError, OverflowError):
            temp = None
        if (
            cycle(old) != cycle(new)
            or temp is None
            or not isfinite(temp)
            or temp >= self._heat_sample["context"][2] - 0.5
        ):
            self._heat_sample = None

    def _notify(self, issues):
        active = (
            {item["code"] for item in issues} if self.c.opt(CONF_ALERT_NOTIFICATIONS, True) else set()
        )
        for code in ISSUES:
            notification_id = f"climado_{self.c.entry.entry_id}_{code}"
            if code in active and code not in self._notified:
                message = next(item["message"] for item in issues if item["code"] == code)
                persistent_notification.async_create(
                    self.c.hass, message, f"Climado: {self.c.entry.title}", notification_id
                )
            elif code not in active and (code in self._notified or not self._initialized):
                persistent_notification.async_dismiss(self.c.hass, notification_id)
        self._notified = active
        self._initialized = True

    def update(self, data):
        enabled = self.c.opt(CONF_ALERTS_ENABLED, True)
        if not enabled:
            self._cold_since = self._heat_sample = None
            self._notify([])
            return {"status": "disabled", "issues": []}
        now = dt_util.utcnow()
        issues = []
        threshold = self._setting(CONF_ALERT_LOW_TEMP, 16, 5, 22)
        delay = timedelta(minutes=self._setting(CONF_ALERT_DELAY, 10, 1, 120))
        rooms = {
            entity: self._temperature(entity)
            for key in (CONF_MAIN_TEMP_SENSOR, CONF_BEDROOM_TEMP_SENSOR)
            if (entity := self.c.opt(key))
        }
        readings = [value for value in rooms.values() if value is not None]
        cold = {}
        if data.get("windows_open"):
            for entity, value in rooms.items():
                if value is None or value >= threshold:
                    continue
                previous = (self._cold_since or {}).get((entity, threshold))
                since = now
                reported = self.c.hass.states.get(entity).last_reported
                if previous and timedelta(0) <= reported - previous[1] <= INDOOR_MAX_AGE:
                    since = previous[0]
                cold[(entity, threshold)] = (since, reported)
        self._cold_since = cold or None
        for (entity, _), (since, _) in cold.items():
            if now - since >= delay:
                issues.append(
                    {
                        "code": "windows_cold",
                        "message": f"Windows open is still active and {entity} has stayed below {threshold:g} C for at least {delay.total_seconds() / 60:g} minutes. Heating remains paused.",
                    }
                )
                break

        system = data.get("system_control", {})
        error = (
            system.get("error")
            or data.get("windows_error")
            or data.get("command_error")
            or data.get("auto_fuel", {}).get("error")
        )
        if error:
            issues.append(
                {"code": "command_failed", "message": f"Thermostat command needs attention: {error}"}
            )

        temp = self._temperature(self.c.windows.climate_entity, "current_temperature")
        target = data.get("target")
        if target is None:
            target = data.get("thermostat_target")
        try:
            target = float(target)
            target = target if isfinite(target) else None
        except (TypeError, ValueError):
            target = None
        heating = (
            data.get("hvac_mode") == "heat"
            and data.get("hvac_action") == "heating"
            and data.get("running_source") in ("heat_pump", "gas", "mixed")
            and not self.c.windows.busy
            and not system.get("pending")
        )
        if heating and temp is not None and target is not None and temp < target - 0.5:
            climate = self.c.hass.states.get(self.c.windows.climate_entity)
            context = (
                data.get("selected_source"),
                data.get("running_source"),
                target,
                climate.attributes.get("preset_mode"),
                str(climate.attributes.get("active_sensors")),
            )
            sample = self._heat_sample
            # Do not bridge a restart, sensor gap, source change or sensor handoff.
            if (
                not sample
                or sample["context"] != context
                or not timedelta(0) <= climate.last_reported - sample["seen"] <= INDOOR_MAX_AGE
            ):
                sample = self._heat_sample = {
                    "context": context,
                    "start": now,
                    "temp": temp,
                    "seen": now,
                }
            sample["seen"] = climate.last_reported
            minutes = self._setting(CONF_ALERT_HEAT_MINUTES, 60, 15, 180)
            if now - sample["start"] >= timedelta(minutes=minutes):
                rise = temp - sample["temp"]
                if rise < self._setting(CONF_ALERT_MIN_RISE, 0.3, 0.1, 3):
                    issues.append(
                        {
                            "code": "heat_not_improving",
                            "message": f"Heating has been reported continuously for at least {minutes:g} minutes, but temperature rose only {rise:.1f} C and remains below target. Check equipment and airflow; Climado has not changed fuel.",
                        }
                    )
                else:
                    self._heat_sample = {
                        "context": context,
                        "start": now,
                        "temp": temp,
                        "seen": climate.last_reported,
                    }
        else:
            self._heat_sample = None
        self._notify(issues)
        monitoring = (
            "unavailable"
            if (data.get("windows_open") and not readings) or (heating and temp is None)
            else "ready"
        )
        return {
            "status": issues[0]["code"] if issues else "clear",
            "monitoring": monitoring,
            "issues": issues,
        }
