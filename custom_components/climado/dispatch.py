"""Bound the wait on HA services without assuming cancellation stops hardware."""

import asyncio
import logging

from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

_LOGGER = logging.getLogger(__name__)
SERVICE_TIMEOUT = 15


class EquipmentCalls:
    """Let a protective Off preempt the wait, never an in-flight device call."""

    def __init__(self, coordinator):
        self.c = coordinator
        self._interrupt = None
        self._stops = 0
        # Entry reload cannot cancel work already submitted to an adapter.
        self._late = coordinator.hass.data.setdefault("climado_inflight", {}).setdefault(
            coordinator.entry.entry_id, {}
        )
        self._closed = False

    @property
    def busy(self):
        return bool(self._late)

    @property
    def stopping(self):
        return self._stops > 0

    @property
    def starting(self):
        return "start" in self._late.values()

    def request_stop(self):
        self._stops += 1
        if self._interrupt and not self._interrupt.done():
            self._interrupt.set_result(None)

    def finish_stop(self):
        self._stops -= 1

    def close(self):
        self._closed = True
        self.request_stop()

    @callback
    def _finished(self, task):
        self._late.pop(task, None)
        if not task.cancelled() and (error := task.exception()):
            _LOGGER.warning("Delayed Climado service failed: %s", error)
        current = (
            self.c
            if not self._closed
            else self.c.hass.data.get("climado", {}).get(self.c.entry.entry_id)
        )
        if current and not current.closed:
            current.feedback.request_refresh()
            current.hass.async_create_task(current.async_request_refresh())

    async def async_call(self, domain, service, data, **kwargs):
        kind = "comfort"
        if service == "set_hvac_mode" or domain == "switch":
            kind = "off" if data.get("hvac_mode") == "off" else "start"
        if self._closed or (kind != "off" and (self.stopping or self.busy)):
            raise ServiceValidationError("Waiting for previous thermostat request to finish")
        if kind == "off" and "off" in self._late.values():
            raise ServiceValidationError("An Off request is still in progress")
        hass = self.c.hass
        interrupt = None if kind == "off" else hass.loop.create_future()
        self._interrupt = interrupt
        task = hass.async_create_background_task(
            hass.services.async_call(domain, service, data, **kwargs),
            f"Climado {domain}.{service}",
            eager_start=True,
        )
        try:
            if not task.done():
                await asyncio.wait(
                    {task, interrupt} if interrupt else {task},
                    timeout=SERVICE_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if task.done():
                return task.result()
            reason = (
                "Superseded by Off" if interrupt and interrupt.done() else "Thermostat call timed out"
            )
            raise TimeoutError(f"{reason}. Delivery is uncertain. Verify equipment.")
        finally:
            self._interrupt = None
            if interrupt:
                interrupt.cancel()
            if not task.done():
                # The adapter may be waiting on uncancellable network I/O.
                # Never retry a start or let its completion confirm a later Off.
                self._late[task] = kind
                task.add_done_callback(self._finished)
