"""Reflex mode and committed ruleset state."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from .entity import ReflexEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        ReflexBinarySensor(entry.runtime_data, k) for k in ("active", "synced", "peers_connected")
    )


class ReflexBinarySensor(ReflexEntity, BinarySensorEntity):
    @property
    def available(self):
        if self.key == "peers_connected":
            return self.runtime.peers_connected is not None
        return self.runtime.status is not None

    @property
    def is_on(self):
        runtime = self.runtime
        if self.key == "peers_connected":
            return runtime.peers_connected
        if self.key == "active":
            return runtime.status["active"] if runtime.status is not None else None
        return runtime.rules_synchronized
