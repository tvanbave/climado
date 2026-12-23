"""One journal and one set of start interlocks for all HVAC mode requests."""

import logging
from datetime import timedelta

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .feedback import MAX_AGE
from .fuel import running_source, valid_aux_entity
from .storage import ControlStore

_LOGGER = logging.getLogger(__name__)
CONFIRMATION_TIME = timedelta(minutes=5)
OFF_TIME = timedelta(minutes=5)


def _timestamp(value):
    try:
        at = dt_util.parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at and at.tzinfo is not None else None


def _fresh(state):
    return bool(state and timedelta(0) <= dt_util.utcnow() - state.last_reported < MAX_AGE)


def _idle(state, *, local=False):
    if not state or state.attributes.get("hvac_action") not in ("idle", "off", "fan"):
        return False
    if local and "equipment_running" not in state.attributes:
        return True
    return running_source(
        state.attributes.get("equipment_running"), state.attributes.get("hvac_action")
    ) in ("idle", "fan")


class SystemControl:
    """Send once. Resume observation, never dispatch, from a saved request."""

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.pending = None
        self.error = None
        self.unconfirmed = False
        self.rest_required = False
        self.idle_since = None
        self._rest_fresh_until = None
        self._reported_at = None
        self._aux_reported_at = None
        self._request_key = None
        self.sent = 0
        self.last_request = None
        self._store = ControlStore(coordinator.hass, f"climado.{coordinator.entry.entry_id}.system")
        self._saved = None

    def _data(self):
        c = self.coordinator
        return {
            "climate_entity": c.windows.climate_entity,
            "aux_entity": c._aux_entity,
            "equipment": self._request_key if self.pending else c.equipment_key(),
            "pending": {**self.pending, "until": self.pending["until"].isoformat()}
            if self.pending
            else None,
            "reported_at": self._reported_at.isoformat() if self._reported_at else None,
            "aux_reported_at": self._aux_reported_at.isoformat() if self._aux_reported_at else None,
            "local_entity": c.feedback.snapshot()["configured_entity"],
            "error": self.error,
            "unconfirmed": self.unconfirmed,
            # Time while HA was down is never counted as observed rest.
            "rest_required": self.rest_required,
        }

    async def async_save(self):
        data = self._data()
        if data != self._saved:
            await self._store.async_save(data)
            self._saved = data

    async def async_load(self):
        saved = await self._store.async_load()
        c = self.coordinator
        if saved is None:
            return
        if not isinstance(saved, dict):
            self.error = "Unreadable system request. Verify the thermostat and confirm Off."
            self.unconfirmed = True
            return
        if saved.get("climate_entity") != c.windows.climate_entity:
            return
        self.error = saved.get("error")
        self.rest_required = saved.get("rest_required") is True
        # Older snapshots had no separate delivery flag. A retained error
        # cannot safely authorize comfort on the observed source.
        self.unconfirmed = saved.get("unconfirmed", bool(self.error)) is True
        self._saved = saved
        request = saved.get("pending")
        if request is None:
            return
        if isinstance(request, dict):
            mode = request.get("mode")
            until = _timestamp(request.get("until"))
            reported = _timestamp(saved.get("reported_at"))
            requested = _timestamp(request.get("requested_at"))
            if (
                saved.get("aux_entity") == c._aux_entity
                and saved.get("equipment", c.equipment_key()) == c.equipment_key()
                and mode in ("off", "cool", "heat", "heat_cool")
                and (
                    request.get("source") in ("gas", "heat_pump")
                    if mode == "heat"
                    else request.get("source") is None
                )
                and until
                and reported
                and requested
                and requested <= dt_util.utcnow()
                and timedelta(0) < until - requested <= CONFIRMATION_TIME
                and not request.get("preparing")
                # A platform reload can reconnect to the same running HA task.
                # A cold start must never reconstruct a late device operation.
                and (not request.get("waiting_for_start") or mode == "off" and c.dispatch.starting)
                and not request.get("start_finished_at")
            ):
                self.pending = {**request, "source": request.get("source"), "until": until}
                self._request_key = c.equipment_key()
                self._reported_at = reported
                self._aux_reported_at = _timestamp(saved.get("aux_reported_at"))
                if saved.get("local_entity") != c.feedback.snapshot()["configured_entity"]:
                    self.pending["ignore_local"] = True
                return
        self.error = (
            "Saved system request could not be recovered. Check thermostat. No command replayed."
        )
        self.unconfirmed = True

    def aux_ready(self):
        c = self.coordinator
        if not c.thermostat_matches() or not valid_aux_entity(
            c.hass, c.windows.climate_entity, c._aux_entity
        ):
            return False
        aux = c.hass.states.get(c._aux_entity)
        return _fresh(aux) and aux.state in ("on", "off")

    def observe_event(self, entity_id, state, old=None):
        """Invalidate an interrupted rest immediately, before HA combines events."""
        if not self.rest_required:
            return
        c = self.coordinator
        local = entity_id == c.feedback.snapshot()["configured_entity"]
        if local or entity_id == c.windows.climate_entity:
            if (
                not _fresh(state)
                or (old and state.last_reported - old.last_reported > MAX_AGE)
                or state.state != "off"
                or not _idle(state, local=local)
            ):
                self.idle_since = None
        elif entity_id == c._aux_entity and (not _fresh(state) or state.state not in ("off", "on")):
            self.idle_since = None

    def equipment_blocked(self, *, require_local=False):
        c = self.coordinator
        if not c.thermostat_matches():
            return "Thermostat registration changed. Check the configured device."
        climate, local = c.feedback.cloud(), c.feedback.local()
        if c.native_vacation():
            return "Ecobee vacation is active"
        if not climate or climate.state in ("unknown", "unavailable"):
            return "Thermostat unavailable"
        if climate.state != "off":
            return "Mode and source changes locked while system is active"
        if require_local and c.feedback.snapshot()["configured_entity"] and not local:
            return "Waiting for fresh local feedback"
        if local and (local.state != "off" or not _idle(local, local=True)):
            return "Waiting for local equipment to stop or report its state"
        if not _fresh(climate):
            return "Thermostat reading is stale"
        if not _idle(climate):
            return "Waiting for equipment to stop or report its state"
        return None

    def observe_rest(self):
        if not self.rest_required:
            return
        if (
            self.equipment_blocked(require_local=True)
            or self.pending
            and self.pending["mode"] == "off"
            or not self.aux_ready()
        ):
            self.idle_since = None
            self._rest_fresh_until = None
            return
        now = dt_util.utcnow()
        if (
            not self.idle_since
            or self.idle_since > now
            or self._rest_fresh_until
            and now > self._rest_fresh_until
        ):
            self.idle_since = now
        c = self.coordinator
        reports = (c.feedback.cloud(), c.feedback.local(), c.hass.states.get(c._aux_entity))
        self._rest_fresh_until = min(r.last_reported + MAX_AGE for r in reports if r)

    def start_blocked(self, *, owner="manual", preparing=False):
        c = self.coordinator
        if c.dispatch.busy or c.dispatch.stopping:
            return "Waiting for previous thermostat request to finish"
        if self.unconfirmed:
            return "Confirm Off or acknowledge the previous request before restarting"
        if c.windows.busy and owner != "windows":
            return "Windows open pause or restoration is active"
        if self.pending and not preparing:
            return "Waiting for thermostat confirmation"
        self.observe_rest()
        if reason := self.equipment_blocked(require_local=owner != "manual" or self.rest_required):
            return reason
        if self.rest_required and (
            self.idle_since is None or dt_util.utcnow() - self.idle_since < OFF_TIME
        ):
            return "Waiting for five-minute equipment rest"
        return None

    def snapshot(self):
        c = self.coordinator
        climate, local = c.feedback.cloud(), c.feedback.local()
        available = climate is not None and climate.state not in ("unknown", "unavailable")
        modes = (climate.attributes.get("hvac_modes") or []) if available else []
        current = climate.state if available else None
        aux_ready = self.aux_ready()
        reason = self.start_blocked()
        return {
            "entry_id": c.entry.entry_id,
            "hvac_mode": local.state if local else current,
            "cloud_hvac_mode": current,
            "modes": [mode for mode in ("off", "cool", "heat") if mode in modes],
            "can_stop": available
            and c.thermostat_matches()
            and "off" in modes
            and (not c.windows.busy or c.windows.can_abandon),
            "can_start": reason is None,
            "can_abandon": c.windows.can_abandon,
            "source_available": aux_ready,
            "heat_source": ("gas" if c._aux_selection() else "heat_pump")
            if aux_ready and current == "heat"
            else None,
            "blocked_reason": reason,
            "pending": {key: value for key, value in self.pending.items() if key != "until"}
            if self.pending
            else None,
            "error": self.error,
            "request": self._request_status(),
        }

    def _request_status(self):
        request = self.pending or self.last_request
        if not request:
            return None
        started = request.get("requested_at")
        at = _timestamp(started)
        if not self.pending and at and dt_util.utcnow() - at > timedelta(minutes=5):
            return None
        observed = self.coordinator.feedback.local() or self.coordinator.feedback.cloud()
        if (
            not self.pending
            and not self.error
            and (
                not observed
                or observed.state != request["mode"]
                or request["mode"] == "heat"
                and self.coordinator._aux_selection() is not (request["source"] == "gas")
            )
        ):
            return None
        return {
            "mode": request["mode"],
            "source": request["source"],
            "requested_at": started,
            "elapsed_seconds": max(0, int((dt_util.utcnow() - at).total_seconds())) if at else None,
            "status": "failed" if self.error else "pending" if self.pending else "confirmed",
            "mode_confirmed_locally": self.coordinator.feedback.local_mode_after(
                request["mode"], at
            ),
            "confirmation_source": request.get("confirmation_source"),
        }

    def confirm(self):
        request = self.pending
        if not request or request.get("preparing"):
            return
        c, now = self.coordinator, dt_util.utcnow()
        if not c.thermostat_matches() or self._request_key != c.equipment_key():
            self.last_request, self.pending = request, None
            self.unconfirmed = True
            self.error = "Thermostat or auxiliary switch changed during a request. Check equipment."
            return
        # Expiry wins over a matching snapshot, including on restart.
        if now >= request["until"]:
            self.last_request, self.pending = request, None
            self.unconfirmed = True
            self.error = "Thermostat did not confirm the requested mode or fuel. Check thermostat. No automatic retry."
            return
        if request.get("waiting_for_start"):
            return
        mode, source = request["mode"], request["source"]
        requested_at = _timestamp(request.get("start_finished_at") or request["requested_at"])
        climate, local = c.feedback.cloud(), c.feedback.local()
        if request.get("start_finished_at") and climate and climate.state != "off":
            # Do not let a cached local Off hide the older start taking effect.
            return
        cloud_match = (
            climate
            and climate.state == mode
            and max(requested_at, self._reported_at) < climate.last_reported <= now
        )
        local_match = not request.get("ignore_local") and c.feedback.local_mode_after(
            mode, requested_at
        )
        if not (cloud_match or local_match) or local and local.state != mode:
            return
        if mode == "heat":
            if not self.aux_ready() or c._aux_selection() is not (source == "gas"):
                return
            aux = c.hass.states.get(c._aux_entity)
            if aux.last_reported <= max(requested_at, self._aux_reported_at or requested_at):
                return
        via = "Ecobee"
        if local_match:
            via = "local + Ecobee fuel" if mode == "heat" else "local"
        self.last_request = {**request, "confirmation_source": via}
        self.pending = self.error = None
        self.unconfirmed = False
        if mode != "off":
            self.rest_required, self.idle_since = False, None
        self.observe_rest()

    async def async_reconcile_stop(self):
        """Watch a superseded call separately from the Off acknowledgement."""
        c = self.coordinator
        # Off can time out before the original adapter call returns. Keep the
        # failure visible. No late observation can confirm an expired request.
        request = self.pending or (self.last_request if self.unconfirmed else None)
        if not request or request["mode"] != "off" or c.dispatch.starting:
            return
        now = dt_util.utcnow()
        if request.pop("waiting_for_start", False):
            request["start_finished_at"] = now.isoformat()
            c.feedback.request_refresh()
        finished = _timestamp(request.get("start_finished_at"))
        if finished is None:
            return
        climate = c.feedback.cloud()
        if (
            not c.thermostat_matches()
            or self._request_key != c.equipment_key()
            or c.native_vacation()
            or not timedelta(0) <= now - finished < CONFIRMATION_TIME
            or (
                climate
                and climate.state == "off"
                and finished < climate.last_reported <= now
                and not c.feedback.mode_disagrees()
            )
        ):
            # A new Off observation retires the guard. Subsequent user changes
            # must remain untouched even if the earlier request expired.
            request.pop("start_finished_at", None)
            return
        if (
            not _fresh(climate)
            or climate.state not in ("heat", "cool", "heat_cool")
            or climate.last_reported <= _timestamp(request["requested_at"])
            or c.dispatch.busy
        ):
            return
        # Reassert the protective Off once, even if the mode report followed
        # the completion callback. Never reissue the earlier start.
        request.pop("start_finished_at", None)
        owner = "windows" if c.windows.busy else "protective"
        try:
            await self.async_set("off", owner=owner, force=True)
        except Exception as err:  # Keep the controller available to report and recover.
            _LOGGER.exception("Could not verify protective Off for %s", c.windows.climate_entity)
            if self.pending is request:
                self.last_request, self.pending = request, None
            self.unconfirmed = True
            self.error = f"Could not verify protective Off. Check thermostat. {err}"
            c.feedback.request_refresh()

    def command(self, mode, source=None, *, owner="manual"):
        """Check actuator identity, capability and availability without sending."""
        c = self.coordinator
        if c.closed or not c.thermostat_matches():
            raise ServiceValidationError("Configured thermostat has changed")
        modes = c._climate_attr("hvac_modes") or ()
        allowed = (
            ("off", "cool", "heat", "heat_cool") if owner == "windows" else ("off", "cool", "heat")
        )
        if mode not in allowed or mode not in modes or c._hvac_mode() in ("unknown", "unavailable"):
            raise ServiceValidationError("System mode is unavailable or unsupported")
        if mode != "heat" and source is not None:
            raise ServiceValidationError("A heating source is only valid with Heat mode")
        if mode == "heat":
            if source not in ("heat_pump", "gas"):
                raise ServiceValidationError("Choose Heat pump or Gas furnace")
            if not self.aux_ready():
                raise ServiceValidationError(
                    "Auxiliary heat switch is unavailable, stale or not linked to this Ecobee"
                )
        if source == "gas":
            # Ecobee Aux ON starts auxHeatOnly. Aux OFF can restore heat_cool,
            # so heat pump requests always use explicit climate Heat.
            spec = "switch", "turn_on", {"entity_id": c._aux_entity}
        else:
            spec = (
                "climate",
                "set_hvac_mode",
                {"entity_id": c.windows.climate_entity, "hvac_mode": mode},
            )
        if not c.hass.services.has_service(*spec[:2]):
            raise ServiceValidationError("Thermostat service is unavailable")
        return spec

    def validate(self, mode, source=None, *, owner="manual", preparing=False):
        c = self.coordinator
        if owner == "protective" and (mode != "off" or c.native_vacation()):
            raise ServiceValidationError("Protective Off no longer applies. Check thermostat.")
        if c.windows.busy and owner != "windows" and not (mode == "off" and c.windows.can_abandon):
            raise ServiceValidationError("Windows open pause or restoration is active")
        if mode != "off" and (reason := self.start_blocked(owner=owner, preparing=preparing)):
            raise ServiceValidationError(reason)
        if owner == "automatic":
            c.auto_fuel.validate_dispatch(mode, source)
        if owner == "windows":
            c.windows.validate_dispatch(mode, source)
        return self.command(mode, source, owner=owner)

    async def async_set(self, mode, source=None, context=None, *, owner="manual", force=False):
        c = self.coordinator
        self.confirm()
        if (
            not force
            and not c.dispatch.starting
            and owner == "manual"
            and not self.pending
            and not self.unconfirmed
            and not c.windows.busy
            and mode == c._hvac_mode()
            and not c.feedback.mode_disagrees()
            and (mode != "heat" or self.snapshot()["heat_source"] == source)
        ):
            self.command(mode, source)
            return
        equipment = c.equipment_key()
        spec = self.validate(mode, source, owner=owner)
        supersedes_start = (
            mode == "off" and self.pending is not None and self.pending["mode"] != "off"
        )
        takeover = owner == "manual" and (c.auto_fuel.enabled or c.auto_fuel.phase)
        previous_error = self.error
        previous = (
            self.pending,
            self._reported_at,
            self._aux_reported_at,
            self.rest_required,
            self._request_key,
        )
        self._request_key = equipment
        self.error = None
        self._reported_at = c.feedback.cloud().last_reported
        aux = c.hass.states.get(c._aux_entity) if c._aux_entity else None
        self._aux_reported_at = aux.last_reported if aux else None
        now = dt_util.utcnow()
        if owner == "automatic" and mode == "off":
            self.rest_required, self.idle_since = True, None
        self.pending = {
            "mode": mode,
            "source": source,
            "owner": owner,
            "preparing": True,
            "until": now + CONFIRMATION_TIME,
            "requested_at": now.isoformat(),
        }
        if mode == "off" and c.dispatch.starting:
            self.pending["waiting_for_start"] = True
        try:
            await self.async_save()
        except Exception:
            (
                self.pending,
                self._reported_at,
                self._aux_reported_at,
                self.rest_required,
                self._request_key,
            ) = previous
            self.error = (
                previous_error if takeover else "Could not save system request. No command sent."
            )
            raise

        # HA state continues to change while writing to disk. Check again at
        # dispatch and exclude all reports that arrived during the write.
        def revalidate():
            if (
                equipment != c.equipment_key()
                or self.validate(mode, source, owner=owner, preparing=True) != spec
                or dt_util.utcnow() >= self.pending["until"]
            ):
                raise ServiceValidationError("System request changed or expired before dispatch")

        try:
            revalidate()
            if takeover:
                await c.auto_fuel.set_enabled(False)
                revalidate()
        except Exception:
            (
                self.pending,
                self._reported_at,
                self._aux_reported_at,
                self.rest_required,
                self._request_key,
            ) = previous
            self.error = (
                previous_error
                if takeover and c.auto_fuel.enabled
                else "Thermostat state changed. No command sent."
            )
            await self.async_save()
            raise
        self.pending.pop("preparing")
        self.pending["requested_at"] = dt_util.utcnow().isoformat()
        if supersedes_start and not self.pending.get("waiting_for_start"):
            # The start service already returned but its report may still
            # arrive. Keep watching until a fresh Off supersedes that intent.
            self.pending["start_finished_at"] = self.pending["requested_at"]
        c.clear_prearrival()
        c.clear_manual_hold()
        self.sent += 1
        try:
            await c.dispatch.async_call(*spec, blocking=True, context=context)
        except Exception as err:
            self.error = str(err) or type(err).__name__
            raise
        finally:
            c.feedback.request_refresh()
            self.confirm()
            await self.async_save()
