"""Persistent, explicit HVAC pause. Fan settings are never changed."""

from datetime import timedelta

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUTO_WINDOWS,
    CONF_WINDOW_CLOSE_DELAY,
    CONF_WINDOW_CONTACTS,
    CONF_WINDOW_OPEN_DELAY,
    DEFAULT_WINDOW_CLOSE_DELAY,
    DEFAULT_WINDOW_OPEN_DELAY,
)
from .storage import ControlStore
from .system import _timestamp


class WindowsPause:
    """Own only the HVAC-off request and its corresponding mode restoration."""

    def __init__(self, coordinator, climate_entity, entry_id, aux_entity=None):
        self.c = coordinator
        self.hass = coordinator.hass
        self.climate_entity = climate_entity
        self.aux_entity = aux_entity
        self.manual = False
        self.automatic = False
        self.require_closed = False
        self.restore = None
        self.error = None
        self.retry_at = None
        self._store = ControlStore(self.hass, f"climado.{entry_id}.windows")

    @property
    def active(self):
        return self.manual or self.automatic

    @property
    def busy(self):
        return self.active or self.restore is not None

    @property
    def restoration(self):
        """Expose saved intent, never an observation of running equipment."""
        if self.restore is None:
            return None
        mode = self.restore.get("mode")
        aux = self.restore.get("aux")
        source = (
            ("gas" if aux else "heat_pump")
            if mode == "heat" and self.restore.get("aux_entity") and isinstance(aux, bool)
            else None
        )
        return {"mode": mode, "heat_source": source, "phase": self.restore.get("phase")}

    async def async_load(self):
        saved = await self._store.async_load()
        if saved is None:
            return
        if not isinstance(saved, dict):
            self.restore = {"mode": None, "phase": "unknown"}
            return
        if saved.get("climate_entity") != self.climate_entity:
            return
        self.manual = saved.get("manual", saved.get("active")) is True
        self.automatic = saved.get("automatic") is True
        self.require_closed = self.automatic or saved.get("require_closed") is True
        restore = saved.get("restore")
        if restore is None:
            return
        if (
            not isinstance(restore, dict)
            or restore.get("mode") not in ("off", "heat", "cool", "heat_cool")
            or restore.get("phase") not in ("pausing", "paused", "starting")
            or "guard_until" in restore
            and not _timestamp(restore.get("guard_until"))
        ):
            self.restore = {"mode": None, "phase": "unknown"}
            return
        self.restore = restore
        if "equipment" not in restore and not self.active:
            # b12 never recorded whether it had already attempted the start.
            self.restore = {**restore, "phase": "unknown"}

    async def _save(self):
        await self._store.async_save(
            {
                "climate_entity": self.climate_entity,
                "active": self.active,
                "manual": self.manual,
                "automatic": self.automatic,
                "require_closed": self.require_closed,
                "restore": self.restore,
            }
        )

    async def async_set_active(self, active):
        await self.async_set_owners(manual=active)

    async def async_set_owners(self, *, manual=None, automatic=None):
        owners = (
            self.manual if manual is None else manual,
            self.automatic if automatic is None else automatic,
        )
        previous = (self.manual, self.automatic)
        if owners == previous:
            return
        was_active = self.active
        previously_required = self.require_closed
        self.manual, self.automatic = owners
        if self.automatic:
            self.require_closed = True
        elif not self.c.opt(CONF_AUTO_WINDOWS) or not self.c.opt(CONF_WINDOW_CONTACTS):
            self.require_closed = False
        try:
            await self._save()
        except Exception:
            self.manual, self.automatic = previous
            self.require_closed = previously_required
            raise
        if was_active != self.active and (not self.restore or self.restore.get("phase") != "pausing"):
            self.retry_at = None
        self.error = None

    async def _finish_restore(self):
        previous = self.restore
        previously_required, self.require_closed = self.require_closed, False
        self.restore = None
        try:
            await self._save()
        except Exception:
            self.restore = previous
            self.require_closed = previously_required
            raise

    @property
    def can_abandon(self):
        """Explicit Off can retire a failed restore without retrying a start."""
        return bool(
            self.restore and not self.active and (self.error or self.restore.get("phase") == "starting")
        )

    async def async_abandon(self):
        await self._finish_restore()
        self.retry_at = self.error = None

    def validate_dispatch(self, mode, source):
        saved = self.restore
        if self.c.native_vacation():
            raise ServiceValidationError("Ecobee vacation is active")
        if mode == "off":
            if not saved or not (self.active or saved["phase"] == "pausing"):
                raise ServiceValidationError("Pause is no longer active")
            return
        if (
            not saved
            or self.active
            or saved["mode"] != mode
            or self.restoration["heat_source"] != source
        ):
            raise ServiceValidationError("Window restoration changed")
        if saved.get("equipment") != self.c.equipment_key():
            raise ServiceValidationError(
                "Saved equipment could not be verified. Choose Off, then select the correct mode."
            )
        if self.require_closed:
            contacts = self.c.opt(CONF_WINDOW_CONTACTS)
            if not contacts or not self.c.opt(CONF_AUTO_WINDOWS):
                raise ServiceValidationError(
                    "Window monitoring changed. Check the contacts and confirm Off."
                )
            paused, _ = self.c.window_contacts.evaluate(
                self.hass,
                contacts,
                True,
                self.c.tune(CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY),
                self.c.tune(CONF_WINDOW_CLOSE_DELAY, DEFAULT_WINDOW_CLOSE_DELAY),
            )
            if paused:
                raise ServiceValidationError("Waiting for all windows to stay closed")
        if mode == "heat" and (
            not source
            or saved.get("aux_entity") != self.c._aux_entity
            or self.aux_entity != self.c._aux_entity
        ):
            raise ServiceValidationError(
                "Saved heating source is unknown or has changed. Choose Off, then select the correct fuel."
            )

    async def _record(self, value):
        if self.restore is None:
            value = {**value, "equipment": self.c.equipment_key()}
        previous, self.restore = self.restore, value
        try:
            await self._save()
        except Exception:
            self.restore = previous
            raise

    async def _pause(self, state):
        """Only protective Off is retryable. Never infer Off from a cached value."""
        system = self.c.system
        pending = system.pending
        if pending and pending["mode"] != "off":
            # A late start can still arrive after an initial Off report.
            await self._record(
                {**self.restore, "phase": "pausing", "guard_until": pending["until"].isoformat()}
            )
        if (
            pending
            and pending["mode"] == "off"
            and (not system.error or self.retry_at and dt_util.utcnow() < self.retry_at)
        ):
            self.retry_at = self.retry_at or pending["until"]
            return True
        if pending or state.state != "off" or system.unconfirmed:
            await system.async_set("off", owner="windows", force=True)
            if system.pending:
                self.retry_at = system.pending["until"]
                return True
        self.retry_at = self.error = None
        if self.restore.get("guard_until"):
            until = dt_util.parse_datetime(self.restore["guard_until"])
            if dt_util.utcnow() < until:
                self.retry_at = until
                return True
        if self.restore["phase"] != "paused":
            await self._record({**self.restore, "phase": "paused"})
        return self.active

    async def _restore_once(self):
        system = self.c.system
        target = self.restore["mode"]
        if target == "off":
            await self.async_abandon()
            return False
        source = self.restoration["heat_source"]
        if self.restore["phase"] != "starting":
            # Waiting for idle and identity is safe to repeat. After committing
            # start intent, even a crash in the service call must not replay it.
            system.validate(target, source, owner="windows")
            previous, serial = self.restore, system.sent
            await self._record({**previous, "phase": "starting"})
            self.retry_at = self.error = None
            try:
                await system.async_set(target, source, owner="windows")
            except Exception:
                if system.sent == serial:
                    # Preconditions changed during a save. No service was called.
                    await self._record(previous)
                raise
        if system.pending:
            self.retry_at = system.pending["until"]
            self.error = system.error
            return True
        request = system.last_request or {}
        if (
            system.unconfirmed
            or request.get("owner") != "windows"
            or request.get("mode") != target
            or request.get("source") != source
            or not request.get("confirmation_source")
        ):
            self.error = (
                "Window restoration unconfirmed. Check thermostat and choose Off before restarting."
            )
            self.retry_at = None
            return True
        await self.async_abandon()
        return False

    async def async_step(self, released):
        """Keep control suspended until original mode and fuel are confirmed."""
        if not self.busy:
            return False
        try:
            if self.restore and self.restore.get("phase") == "unknown":
                raise ValueError(
                    "Unverified saved window request. Check the thermostat and confirm Off."
                )
            state = self.hass.states.get(self.climate_entity)
            if not state or state.state not in ("heat", "cool", "heat_cool", "off"):
                raise ValueError("Thermostat unavailable. Waiting to apply Windows open.")
            if self.active and self.restore is None:
                system = self.c.system
                aux_entity = self.c._aux_entity if state.state == "heat" else None
                aux = self.c._aux_selection() if aux_entity and system.aux_ready() else None
                await self._record(
                    {
                        "mode": state.state,
                        "aux_entity": aux_entity,
                        "aux": aux,
                        "released": released,
                        "phase": "pausing",
                    }
                )
                state = self.hass.states.get(self.climate_entity)
            if (self.active or self.restore["phase"] == "pausing") and await self._pause(state):
                return True
            return await self._restore_once()
        except Exception as err:  # noqa: BLE001 - retain intent on any service or storage error
            self.error = str(err) or type(err).__name__
            self.retry_at = dt_util.utcnow() + timedelta(minutes=1)
            self.c.feedback.request_refresh()
            return True
