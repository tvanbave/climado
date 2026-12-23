"""Verified snapshots for device commands and persistent control permissions."""

from copy import deepcopy
from uuid import uuid4

from homeassistant.helpers.storage import Store


class ControlStore(Store):
    """Confirm a new atomic disk snapshot before any dependent action."""

    def __init__(self, hass, key):
        super().__init__(hass, 1, key, atomic_writes=True)

    async def async_save(self, data):
        # HA Store can log a write error without raising. Check a unique revision
        # via a separate reader so queued data or an identical old file cannot
        # acknowledge this save. Isolate nested mutable restore dictionaries too.
        record = {**deepcopy(data), "_revision": uuid4().hex}
        await super().async_save(record)
        if await Store(self.hass, self.version, self.key).async_load() != record:
            raise OSError(f"Could not verify the saved state of {self.key}")

    async def async_load(self):
        record = await super().async_load()
        if isinstance(record, dict):
            return {key: value for key, value in record.items() if key != "_revision"}
        return record
