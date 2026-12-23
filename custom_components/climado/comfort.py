"""Thermostat-scoped evidence for comfort holds, retry limits and release."""

import math
from datetime import timedelta

from homeassistant.util import dt as dt_util

from .const import CONF_HEATING_ENABLED
from .feedback import MAX_AGE
from .storage import ControlStore

MAX_ATTEMPTS = 3


def _date(raw):
    try:
        value = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return value if value and value.tzinfo else None


def _command(raw):
    if isinstance(raw, list) and len(raw) == 2:
        kind, value = raw
        if kind == "preset" and isinstance(value, str) and value:
            return kind, value
        if kind == "temp" and type(value) in (int, float) and math.isfinite(value):
            return kind, value
    return None


class ComfortHistory:
    """A matching setpoint alone does not establish who issued a hold."""

    def __init__(self, coordinator):
        self.c = coordinator
        self._store = ControlStore(
            coordinator.hass, f"climado.{coordinator.entry.entry_id}.comfort"
        )
        self._saved = None
        self.owned = None
        self.owned_mode = None
        self.releasing = False
        self.attempts = 0
        self.first = None
        self.before = None
        self.dispatched = False

    async def load(self):
        data = await self._store.async_load()
        if not isinstance(data, dict) or data.get("device") != self.c.thermostat_key:
            return
        c = self.c
        self._saved = data
        self.owned = _command(data.get("owned"))
        self.owned_mode = data.get("owned_mode")
        self.releasing = data.get("releasing") is True
        c._released = self.owned is None
        c._last_commanded = _command(data.get("baseline"))
        c._commanded_at = _date(data.get("commanded_at"))
        c._release_retry_at = _date(data.get("release_retry"))
        c._command_error = data.get("error")
        context = data.get("context")
        if isinstance(context, list) and len(context) == 2:
            c._hvac_context = tuple(context)
        until = _date(data.get("hold_until"))
        if until and until > dt_util.utcnow():
            c._manual_hold = _command(data.get("hold"))
            if c._manual_hold:
                c._manual_hold_until = until
        elif until:
            c._last_commanded = None
        if pending := _command(data.get("pending")):
            c._pending_command = pending
            c._retry_at = _date(data.get("retry"))
            self.first = _date(data.get("first"))
            self.before = _command(data.get("before"))
            self.dispatched = data.get("dispatched") is True
            count = data.get("attempts")
            self.attempts = (
                count if type(count) is int and 0 < count <= MAX_ATTEMPTS else MAX_ATTEMPTS
            )
            if self.first is None or c._commanded_at is None:
                self.attempts = MAX_ATTEMPTS
                c._command_error = "Uncertain thermostat command after restart. Check thermostat."
        if self.releasing:
            c._command_error = "Previous hold release is unconfirmed. Check the Ecobee schedule."

    async def save(self):
        c = self.c

        def pair(value):
            return list(value) if value else None

        def date(value):
            return value.isoformat() if value else None

        data = {
            "device": c.thermostat_key,
            "context": pair(c._hvac_context),
            "owned": pair(self.owned),
            "owned_mode": self.owned_mode,
            "releasing": self.releasing,
            "release_retry": date(c._release_retry_at),
            "hold": pair(c._manual_hold),
            "hold_until": date(c._manual_hold_until),
            "baseline": pair(c._last_commanded),
            "commanded_at": date(c._commanded_at),
            "pending": pair(c._pending_command),
            "retry": date(c._retry_at),
            "dispatched": self.dispatched,
            "first": date(self.first),
            "before": pair(self.before),
            "attempts": self.attempts,
            "error": c._command_error,
        }
        if data != self._saved:
            await self._store.async_save(data)
            self._saved = data

    def reset_attempts(self):
        self.before = self.first = None
        self.attempts = 0
        self.dispatched = False

    def forget_owner(self):
        self.owned = self.owned_mode = None
        self.releasing = False
        self.c._released = True
        self.c._release_retry_at = None

    def confirm(self, command):
        self.owned = command
        self.owned_mode = self.c._hvac_mode()
        self.c._released = self.releasing = False
        self.reset_attempts()

    def begin(self, command):
        c = self.c
        now = dt_util.utcnow()
        if c._pending_command != command:
            self.before = c._thermostat_actual()
            self.first = now
            self.attempts = 0
        if self.attempts >= MAX_ATTEMPTS:
            c._command_error = (
                "Thermostat did not confirm after three attempts. Check the hold and press Resume."
            )
            c._retry_at = None
            return False
        self.attempts += 1
        self.dispatched = False
        c._commanded_at = now
        c._pending_command = command
        return True

    async def release(self):
        """Release only the current matching owned event, never underlying events."""
        c = self.c
        if not self.owned or c.native_vacation() or not c.thermostat_matches():
            self.forget_owner()
            return True
        state = c.feedback.cloud()
        if not c.celsius_supported():
            c._command_error = "Check temperature units before releasing the Ecobee hold."
            c._release_retry_at = dt_util.utcnow() + timedelta(minutes=1)
            return False
        if (
            not state
            or state.state in ("unknown", "unavailable")
            or not timedelta(0) <= dt_util.utcnow() - state.last_reported < MAX_AGE
            or c.feedback.mode_disagrees()
            or c.dispatch.busy
            or c._thermostat_actual() is None
        ):
            c._command_error = (
                "Waiting for a fresh thermostat report to verify the hold before release."
            )
            c._release_retry_at = dt_util.utcnow() + timedelta(minutes=1)
            c.feedback.request_refresh()
            return False
        if state.state != self.owned_mode or not c._commands_match(
            self.owned, c._thermostat_actual()
        ):
            self.forget_owner()
            c._command_error = None
            return True
        if self.releasing:
            # A timeout or restart at the release boundary cannot prove delivery.
            c._command_error = "Hold release is unconfirmed. Check the Ecobee schedule."
            c._release_retry_at = None
            return False
        if not c.hass.services.has_service("ecobee", "resume_program"):
            c._command_error = "Ecobee resume service unavailable. Verify the thermostat schedule."
            c._release_retry_at = dt_util.utcnow() + timedelta(minutes=1)
            return False
        self.releasing = True
        try:
            await self.save()
        except Exception:
            self.releasing = False
            raise
        if (
            not c.thermostat_matches()
            or c.feedback.cloud() is not state
            or not timedelta(0) <= dt_util.utcnow() - state.last_reported < MAX_AGE
            or not c.celsius_supported()
            or (c.enabled and (state.state != "heat" or c.opt(CONF_HEATING_ENABLED, False)))
            or c.native_vacation()
            or c.feedback.mode_disagrees()
            or not c._commands_match(self.owned, c._thermostat_actual())
            or c.dispatch.stopping
        ):
            self.releasing = False
            c._release_retry_at = dt_util.utcnow() + timedelta(minutes=1)
            return False
        try:
            await c.dispatch.async_call(
                "ecobee",
                "resume_program",
                {"entity_id": state.entity_id, "resume_all": False},
                blocking=True,
            )
        except TimeoutError:
            c._command_error = "Hold release is unconfirmed. Check the Ecobee schedule."
            c.feedback.request_refresh()
            return False
        except Exception as err:  # noqa: BLE001 - surface adapter errors and keep hold evidence
            self.releasing = False
            c._command_error = str(err) or type(err).__name__
            c._release_retry_at = dt_util.utcnow() + timedelta(minutes=1)
            return False
        self.forget_owner()
        c._command_error = None
        c._last_commanded = None
        return True
