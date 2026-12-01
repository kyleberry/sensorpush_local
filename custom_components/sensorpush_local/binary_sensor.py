"""Readings-stale problem sensor for HT1s (SENS-35)."""

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SensorPushConfigEntry, SensorPushCoordinator
from .devices import async_get_source_devices, async_track_source_devices

# The coordinator does all the I/O.
PARALLEL_UPDATES = 0


def _unique_id(mac: str) -> str:
    """Return the entity's unique ID for a sensor MAC."""
    return f"sp_{mac.replace(':', '').lower()}_readings_stale"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SensorPushConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a readings-stale sensor for each HT1.

    The model is known only after an audit has read it, so sensors are added
    as audits find HT1s, not all at setup.
    """
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_ht1s() -> None:
        data = coordinator.data or {}
        new = []
        for device, mac in async_get_source_devices(hass):
            if mac in added or not data.get(mac, {}).get("is_legacy"):
                continue
            added.add(mac)
            new.append(SensorPushStaleSensor(coordinator, device, mac))
        if new:
            async_add_entities(new)

    _add_new_ht1s()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_ht1s))

    # Creation follows audits (above); this removes the entity with its device,
    # and forgets the MAC so a re-added device gets a new entity.
    entry.async_on_unload(
        async_track_source_devices(
            hass, "binary_sensor", _unique_id, on_remove=added.discard
        )
    )


class SensorPushStaleSensor(
    CoordinatorEntity[SensorPushCoordinator], BinarySensorEntity
):
    """On while an HT1 advertises but its readings have stopped changing."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "readings_stale"

    def __init__(
        self, coordinator: SensorPushCoordinator, device: dr.DeviceEntry, mac: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._mac = mac
        self._attr_unique_id = _unique_id(mac)
        # Link to the core sensorpush device; see SensorPushVoltageSensor.
        self.device_entry = device

    @property
    def available(self) -> bool:
        """Return True once the sensor's advertisements have been seen."""
        return self.coordinator.stale_watcher.is_tracked(self._mac)

    @property
    def is_on(self) -> bool:
        """Return True while the sensor's readings are stale."""
        return self._mac in self.coordinator.stale_watcher.stale

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """While stale, return when the advertised readings last changed.

        Only while stale: the value doesn't move then, while a working sensor's
        would change every check and write a new state each time.
        """
        changed = self.coordinator.stale_watcher.last_change(self._mac)
        if not self.is_on or changed is None:
            return {}
        return {"last_reading_change": changed.isoformat()}
