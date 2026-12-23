"""Opt-in provisional ULO switching through confirmed, separate HVAC commands."""

from datetime import timedelta

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import CONF_ELECTRICITY_PLAN, CONF_HEATING_ENABLED, CONF_OUTDOOR_TEMP_SENSOR
from .feedback import MAX_AGE
from .fuel import active_stage, running_source, selected_source
from .storage import ControlStore
from .system import OFF_TIME
from .temperature import temperature_reading

MINIMUM_DWELL = timedelta(minutes=30)
REPORT_GRACE = timedelta(minutes=5)
TRANSITION_TIMEOUT = timedelta(minutes=20)


def ulo_source(current, tier, outdoor):
    """Retain the selected fuel in the open (2, 4] Celsius hysteresis band."""
    if tier != "ultra_low" or outdoor <= 2:
        return "gas"
    if outdoor > 4:
        return "heat_pump"
    return current


class AutoFuel:
    def __init__(self, coordinator):
        self.c = coordinator
        self.disable_requests = 0
        self.enabled = False
        self.error = None
        self.phase = None
        self.target = None
        self.expected = None
        self.changed = dt_util.utcnow()
        self.started = None
        self._decision_tier = self._clock_tier = None
        self.reason = "Automatic fuel selection is off"
        self.outdoor = None
        self.defer_home_raise = False
        self._unready_since = None
        self.missing_report = None
        self.comfort_fallback = False
        self._equipment = None
        self._store = ControlStore(
            coordinator.hass, f"climado.{coordinator.entry.entry_id}.auto_fuel"
        )
        self._revocation = ControlStore(coordinator.hass, f"{self._store.key}.revoked")

    @property
    def stopped(self):
        return self.c.system.idle_since

    def _context(self):
        return [
            self.c.windows.climate_entity,
            self.c._aux_entity,
            self.c.opt(CONF_OUTDOOR_TEMP_SENSOR),
        ]

    async def save(self):
        faults = self.c.hass.data.setdefault("climado_storage_faults", set())
        try:
            await self._store.async_save(
                {
                    "context": self._context(),
                    "enabled": self.enabled,
                    "equipment": self._equipment,
                    "phase": self.phase,
                    "expected": self.expected,
                    "error": self.error,
                }
            )
            if self._store.key in faults or await self._revocation.async_load() is not None:
                await self._revocation.async_remove()
                if await self._revocation.async_load() is not None:
                    raise OSError("Could not clear the saved fuel control fault")
        except Exception:
            # Never roll back a disable into an active grant. Even a disk full
            # error can leave an old opt-in on disk. Revoke that independently.
            faults.add(self._store.key)
            self.enabled = False
            self.phase = None
            self.error = (
                "Automatic disabled. Could not save fuel control. Check storage and the thermostat."
            )
            try:
                previous = await self._store.async_load()
                if isinstance(previous, dict) and previous.get("enabled"):
                    await self._store.async_remove()
                    if await self._store.async_load() is not None:
                        raise OSError("Saved Automatic permission was not removed")
            except Exception:  # noqa: BLE001 - any grant revocation failure needs a separate veto
                # An unreadable or undeletable grant must not become active on
                # a cold start. Persist a separate veto before returning failure.
                try:
                    await self._revocation.async_save({"disabled": True})
                except Exception as err:
                    self.error = "Automatic is off in memory only. Repair storage and disable it again before restart."
                    raise OSError(self.error) from err
            raise
        faults.discard(self._store.key)

    async def load(self):
        saved = await self._store.async_load()
        if isinstance(saved, dict) and saved.get("phase"):
            # b12 persisted the handoff but not the rest. Do not count downtime.
            self.c.system.rest_required = True
            self.c.system.idle_since = None
            await self.c.system.async_save()
        if (
            self._store.key in self.c.hass.data.get("climado_storage_faults", ())
            or await self._revocation.async_load() is not None
        ):
            self.error = (
                "Automatic is disabled after a storage failure. Check storage and the thermostat."
            )
            return
        if not isinstance(saved, dict):
            return
        self._equipment = self.c.equipment_key()
        if (
            saved.get("context") != self._context()
            or saved.get("enabled")
            and saved.get("equipment", self._equipment) != self._equipment
        ):
            if saved.get("enabled") or saved.get("phase"):
                self.error = "Automatic disabled after equipment or configuration changed. Verify the thermostat."
                await self.save()
            return
        self.enabled = saved.get("enabled") is True
        self.expected = saved.get("expected")
        self.error = saved.get("error")
        # Never replay an interrupted stop/start sequence after a restart.
        if saved.get("phase"):
            self.enabled = False
            self.error = (
                "Fuel change interrupted by restart; check thermostat and re-enable Automatic"
            )
            await self.save()
        elif self.enabled and "equipment" not in saved:
            await self.save()

    def snapshot(self):
        recovery_reason = (
            self.recovery_blocked_reason()
            if not self.enabled and (self.error or self.c.system.error)
            else None
        )
        return {
            "enabled": self.enabled,
            "phase": self.phase,
            "target": self.target,
            "reason": self.error or self.reason,
            "error": self.error,
            "missing_report": self.missing_report,
            "waiting_seconds": max(0, int((dt_util.utcnow() - self._unready_since).total_seconds()))
            if self.missing_report and self._unready_since
            else None,
            "comfort_fallback": self.comfort_fallback,
            "outdoor_c": self.outdoor,
            "gas_at_c": 2,
            "heat_pump_above_c": 4,
            "minimum_dwell_minutes": 30,
            "off_minutes": 5,
            "recovery_ready": not self.enabled
            and bool(self.error or self.c.system.error)
            and recovery_reason is None,
            "recovery_blocked_reason": recovery_reason,
        }

    def recovery_blocked_reason(self):
        if self.enabled or not (self.error or self.c.system.error):
            return "No automatic fuel failure needs acknowledgement"
        if self.phase or self.c.system.pending or self.c._pending_command or self.c.dispatch.busy:
            return "Wait for the current thermostat request to finish"
        if reason := self._ready():
            return reason
        if self.c._hvac_mode() != "heat":
            return "Confirm Heat mode and the current fuel before restoring Automatic"
        return None

    async def recover(self):
        """Acknowledge a retained failure using current observations, with no HVAC command."""
        if reason := self.recovery_blocked_reason():
            if reason == "Waiting for fresh Ecobee mode and fuel reports":
                self.c.feedback.request_refresh()
            raise ServiceValidationError(reason)
        system = self.c.system
        previous = system.error, system.last_request, system.unconfirmed
        previous_failure = self.error
        system.error, system.last_request, system.unconfirmed = None, None, False
        try:
            await system.async_save()
            await self.set_enabled(True)
        except Exception:
            system.error, system.last_request, system.unconfirmed = previous
            self.error = previous_failure or self.error
            await system.async_save()
            raise

    def _ready(self):
        c = self.c
        if not c.thermostat_matches():
            return "Thermostat registration changed. Verify equipment."
        if c.native_vacation():
            return "Ecobee vacation is active"
        if not c.celsius_supported():
            return "Automatic fuel selection requires Celsius"
        if c.opt(CONF_ELECTRICITY_PLAN, "ULO") != "ULO":
            return "Automatic fuel selection requires the ULO electricity plan"
        if not c.enabled or not c.opt(CONF_HEATING_ENABLED, False):
            return "Climado heating control is off"
        if c.windows.busy:
            return "Windows open pause or restoration is active"
        if c.feedback.mode_disagrees():
            return "Waiting for local and Ecobee modes to agree"
        if c.feedback.snapshot().get("configured_entity") and not c.feedback.local():
            return "Waiting for fresh local feedback"
        for entity in (c.windows.climate_entity, c._aux_entity):
            state = c.hass.states.get(entity) if entity else None
            if (
                not state
                or state.state in ("unknown", "unavailable")
                or (entity == c._aux_entity and state.state not in ("on", "off"))
                or not timedelta(0)
                <= dt_util.utcnow() - state.last_reported
                < timedelta(minutes=10)
            ):
                return "Waiting for fresh Ecobee mode and fuel reports"
        if not c.system.aux_ready():
            return "Auxiliary heat switch is not linked to this Ecobee"
        outdoor = temperature_reading(c.hass, c.opt(CONF_OUTDOOR_TEMP_SENSOR))
        self.outdoor = outdoor["value"]
        if outdoor["status"] != "ready" or not -60 <= self.outdoor <= 60:
            return "Waiting for a fresh outdoor temperature in Celsius"
        return None

    async def set_enabled(self, enabled):
        if enabled:
            reason = self._ready()
            if (
                reason
                or self.c.system.pending
                or self.c.system.error
                or self.c._hvac_mode() != "heat"
            ):
                if reason == "Waiting for fresh Ecobee mode and fuel reports":
                    self.c.feedback.request_refresh()
                raise ServiceValidationError(
                    reason or "Confirm Heat mode before enabling Automatic"
                )
            self._equipment = self.c.equipment_key()
        interrupted = not enabled and self.phase
        self.enabled, self.phase = enabled, None
        if interrupted:
            self.error = "Automatic was turned off during a fuel change. Heating may be off. Verify and restore Heat manually."
        elif enabled:
            self.error = None
        self.expected = (
            selected_source(self.c._hvac_mode(), self.c._aux_selection()) if enabled else None
        )
        await self.save()
        self.changed = dt_util.utcnow()
        self.target = None
        self._unready_since = None
        self.missing_report = None
        self.defer_home_raise = self.comfort_fallback = False
        self.reason = (
            "Waiting for minimum source time" if enabled else "Automatic fuel selection is off"
        )

    async def _fail(self, reason):
        self.error = reason
        self.enabled = False
        self.phase = None
        await self.save()

    def _idle(self):
        c = self.c
        cloud_idle = c._climate_attr("hvac_action") in ("idle", "off", "fan") and running_source(
            c._climate_attr("equipment_running"), c._climate_attr("hvac_action")
        ) in ("idle", "fan")
        local = c.feedback.local()
        return cloud_idle and (
            not local
            or (
                local.attributes.get("hvac_action") in ("idle", "off", "fan")
                and (
                    "equipment_running" not in local.attributes
                    or running_source(
                        local.attributes["equipment_running"], local.attributes.get("hvac_action")
                    )
                    in ("idle", "fan")
                )
            )
        )

    def running_cycle(self):
        """Fresh activity on either thermostat protects an ongoing cycle."""
        now = dt_util.utcnow()
        for state in (self.c.feedback.cloud(), self.c.feedback.local()):
            if not state or not timedelta(0) <= now - state.last_reported < MAX_AGE:
                continue
            action = state.attributes.get("hvac_action")
            if action in ("heating", "cooling") or active_stage(
                state.attributes.get("equipment_running")
            ):
                return True
        return False

    def _morning_gap(self, tier, reason):
        """One grace interval per deferred increase, even as missing inputs change."""
        c, now = self.c, dt_util.utcnow()
        if (
            self.phase
            or tier == "ultra_low"
            or self.expected not in ("heat_pump", None)
            or c._hvac_mode() != "heat"
            or c._aux_selection() is True
        ):
            self._unready_since = None
            return False
        action = c._climate_attr("hvac_action")
        source = running_source(c._climate_attr("equipment_running"), action)
        if not reason:
            if source == "unknown":
                reason = "Missing or unknown Ecobee equipment_running"
            elif action not in ("idle", "fan", "off", "heating", "cooling"):
                reason = "Missing or unknown Ecobee hvac_action"
            elif c._reported_target() is None:
                reason = "Missing Ecobee temperature target"
            elif local := c.feedback.local():
                action = local.attributes.get("hvac_action")
                if action not in ("idle", "off", "fan", "heating", "cooling"):
                    reason = "Missing or unknown local hvac_action"
                elif (
                    "equipment_running" in local.attributes
                    and running_source(local.attributes.get("equipment_running"), action)
                    == "unknown"
                ):
                    reason = "Missing or unknown local equipment_running"
        if not reason:
            return False
        self._unready_since = self._unready_since or now
        self.missing_report = self.reason = reason
        self.defer_home_raise = self.running_cycle() or now - self._unready_since < REPORT_GRACE
        self.comfort_fallback = not self.defer_home_raise
        return True

    async def step(self, tier):
        """Return true while owning an Off-to-Heat handoff, blocking comfort writes."""
        self.defer_home_raise = self.comfort_fallback = False
        self.missing_report = None
        if not self.enabled:
            if (
                (self.error or self.c.system.error)
                and self.recovery_blocked_reason()
                == "Waiting for fresh Ecobee mode and fuel reports"
            ):
                self.c.feedback.request_refresh()
            return False
        c, now = self.c, dt_util.utcnow()
        if self._equipment != c.equipment_key() or not c.thermostat_matches():
            await self._fail("Automatic disabled after equipment changed. Verify the thermostat.")
            return False
        if c.native_vacation():
            self.changed = now
            self.reason = "Ecobee vacation is active"
            if self.phase:
                await self._fail("Ecobee vacation interrupted fuel change. Check the thermostat.")
            return False
        if c.opt(CONF_ELECTRICITY_PLAN, "ULO") != "ULO":
            if self.phase:
                await self._fail("Electricity plan changed during handoff; check thermostat")
            else:
                await self.set_enabled(False)
            return False
        if not c.enabled or not c.opt(CONF_HEATING_ENABLED, False) or c.windows.busy:
            self.expected = None
            self.changed = now
            if self.phase:
                await self._fail(
                    "Fuel change interrupted; check thermostat before re-enabling Automatic"
                )
            else:
                self.reason = "Automatic fuel selection paused"
            return False
        if c.system.error:
            await self._fail(
                "Thermostat command failed; check thermostat before re-enabling Automatic"
            )
            return False
        if self.phase and now - self.started >= TRANSITION_TIMEOUT:
            await self._fail("Fuel change timed out; check thermostat before re-enabling Automatic")
            return False
        if c.system.pending:
            self.reason = "Waiting for thermostat confirmation"
            return bool(self.phase)
        reason = self._ready()
        gap = self._morning_gap(tier, reason)
        if reason or gap:
            if reason:
                self.reason = reason
            if reason == "Waiting for fresh Ecobee mode and fuel reports" or gap:
                c.feedback.request_refresh()
            c.system.idle_since = None
            return bool(self.phase)
        mode = c._hvac_mode()
        current = selected_source(mode, c._aux_selection())
        if self.phase == "starting":
            if mode == "heat" and current == self.target:
                self.phase = None
                self.expected = current
                self.changed = now
                await self.save()
            else:
                await self._fail("Fuel selection changed during handoff; Automatic disabled")
            return False
        if self.phase == "stopping":
            if mode != "off":
                await self._fail("Thermostat mode changed during handoff; Automatic disabled")
                return False
            c.system.observe_rest()
            if not self.stopped:
                self.reason = "Waiting for equipment to stop"
                return True
            if now - self.stopped < OFF_TIME:
                self.reason = "Waiting for five-minute equipment rest"
                return True
            # Re-evaluate the tier and weather after the wait, not just at entry.
            self.target = ulo_source(self.expected, tier, self.outdoor)
            self.phase = "starting"
            self._record_decision(tier)
            await self.save()
            await self._command("heat", self.target)
            return True
        if mode not in ("heat", "off", "cool") or current == "unknown":
            self.reason = "Waiting for a known heating source"
            return False
        if mode != "heat" or (self.expected and current != self.expected):
            await self._fail("Manual system or fuel change; Automatic disabled")
            return False
        self.expected = current
        self.target = ulo_source(current, tier, self.outdoor)
        self.reason = "Keeping current heating source"
        if self.target == current:
            return False
        # Preserve the old setpoint while waiting for dwell or cycle completion.
        self.defer_home_raise = (
            tier != "ultra_low" and current == "heat_pump" and self.target == "gas"
        )
        if now - self.changed < MINIMUM_DWELL:
            self.reason = "Waiting for minimum source time"
            return False
        actual = c._thermostat_actual()
        if (
            c._manual_hold is not None
            or c._pending_command
            or (
                c._last_commanded is not None
                and actual is not None
                and not c._matches_command(actual)
            )
        ):
            self.reason = "Waiting for comfort hold or target confirmation"
            return False
        if not self._idle():
            self.reason = "Waiting for the heating cycle to finish"
            return False
        try:
            c.system.command("heat", self.target)
        except ServiceValidationError as err:
            await self._fail(f"Cannot restart heating. Current mode unchanged. {err}")
            return True
        self.phase, self.started = "stopping", now
        self._record_decision(tier)
        await self.save()
        await self._command("off")
        return True

    def _current_tier(self):
        return self.c._plan().tier_at(dt_util.now(), self.c._is_workday()).tier_id

    def _record_decision(self, tier):
        self._decision_tier, self._clock_tier = tier, self._current_tier()

    def validate_dispatch(self, mode, source):
        """Recheck equipment, weather, destination and intent after every save."""
        c = self.c
        if self.disable_requests:
            raise ServiceValidationError("Automatic was turned off before dispatch")
        if reason := self._ready():
            raise ServiceValidationError(reason)
        if (
            not self.enabled
            or self._equipment != c.equipment_key()
            or self._clock_tier != self._current_tier()
            or self.target != ulo_source(self.expected, self._decision_tier, self.outdoor)
            or dt_util.utcnow() - self.started >= TRANSITION_TIMEOUT
        ):
            raise ServiceValidationError("Fuel change no longer applies")
        if mode == "off":
            if (
                self.phase != "stopping"
                or not self._idle()
                or selected_source(c._hvac_mode(), c._aux_selection()) != self.expected
                or c._pending_command
                or c._manual_hold is not None
                or c._last_commanded
                and not c._matches_command(c._thermostat_actual())
            ):
                raise ServiceValidationError("Thermostat or equipment changed before Off")
            c.system.command("heat", self.target)
        elif self.phase != "starting" or source != self.target:
            raise ServiceValidationError("Fuel request was superseded")

    async def _command(self, mode, source=None):
        try:
            await self.c.system.async_set(mode, source, owner="automatic")
        except Exception as err:  # noqa: BLE001 - fail closed on adapter errors
            await self._fail(f"Fuel command failed: {err}; no automatic retry")
