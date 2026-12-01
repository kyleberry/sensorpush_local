import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import SensorPushConfigEntry, SensorPushCoordinator
from .devices import async_get_source_devices, async_track_source_devices

_LOGGER = logging.getLogger(__name__)

# The coordinator does all the I/O, one GATT connection at a time.
PARALLEL_UPDATES = 0


def _unique_id(mac: str) -> str:
    """Return the entity's unique ID for a sensor MAC."""
    return f"sp_{mac.replace(':', '').lower()}_volt_native"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SensorPushConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up SensorPush entities from a config entry."""
    coordinator = entry.runtime_data

    async_add_entities(
        [
            SensorPushVoltageSensor(coordinator, device, mac)
            for device, mac in async_get_source_devices(hass)
        ]
    )

    @callback
    def _add_device(device: dr.DeviceEntry, mac: str) -> None:
        async_add_entities([SensorPushVoltageSensor(coordinator, device, mac)])

    entry.async_on_unload(
        async_track_source_devices(hass, "sensor", _unique_id, on_create=_add_device)
    )


class SensorPushVoltageSensor(CoordinatorEntity[SensorPushCoordinator], SensorEntity):
    """Native Voltage Sensor pulling from the central Coordinator."""

    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "V"
    _attr_has_entity_name = True
    # Name from strings.json (entity.sensor.battery_voltage)
    _attr_translation_key = "battery_voltage"
    # Battery health of the device, like core integrations' battery sensors
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: SensorPushCoordinator, device: dr.DeviceEntry, mac: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._mac = mac
        self._attr_unique_id = _unique_id(mac)
        # Link to the core sensorpush device instead of declaring DeviceInfo.
        # Since HA 2026.8, DeviceInfo always creates a device owned by *this*
        # config entry, which shows up as a duplicate of the sensor.
        self.device_entry = device

    @property
    def native_value(self) -> float | None:
        """Return the voltage from the last successful coordinator audit."""
        if self.coordinator.data is None:
            return None
        device_data = self.coordinator.data.get(self._mac, {})
        return device_data.get("voltage")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the hardened audit attributes."""
        if self.coordinator.data is None:
            return {}
        device_data = self.coordinator.data.get(self._mac, {})

        if not device_data:
            return {}

        return {
            "rssi_at_read": device_data.get("rssi"),
            "proxy_source": device_data.get("source"),
            "raw_value": device_data.get("raw_v"),
            "battery_flag": device_data.get("battery_flag", False),
            "temp_at_read": device_data.get("temp_at_read"),
            "last_audit": device_data.get("timestamp"),
            "clock_offset": device_data.get("clock_offset"),
            "clock_set_at": device_data.get("clock_set_at"),
            "model_type": (
                "Legacy (HT1)"
                if device_data.get("is_legacy")
                else "Modern (HT.w/HTP.xw)"
            ),
        }

    @property
    def available(self) -> bool:
        """Return True if this device has a reading and its last audit succeeded."""
        if not super().available:
            return False
        if self.coordinator.data is None:
            return True  # Audit pending after startup; not truly unavailable
        return (
            self._mac in self.coordinator.data
            and self._mac not in self.coordinator.unavailable
        )
