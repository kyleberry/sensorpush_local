"""Find the SensorPush devices this integration attaches its entities to.

Since Home Assistant 2026.8 a device belongs to exactly one config entry. The
devices for SensorPush sensors are owned by the core ``sensorpush`` integration;
this integration only links its entities to them and must never own devices
itself.
"""

import logging
from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.helper_integration import async_remove_helper_devices

from .const import DOMAIN, SENSORPUSH_DOMAIN

_LOGGER = logging.getLogger(__name__)


def mac_from_identifiers(identifiers: Iterable[tuple[str, str]]) -> str | None:
    """Return the upper-case MAC from a device's ("bluetooth", mac) identifier."""
    return next(
        (str(i[1]).upper() for i in identifiers if i[0] == "bluetooth"),
        None,
    )


@callback
def async_get_source_devices(hass: HomeAssistant) -> list[tuple[dr.DeviceEntry, str]]:
    """Return (device, mac) for every device owned by a core sensorpush entry."""
    dev_reg = dr.async_get(hass)
    devices = []
    for sp_entry in hass.config_entries.async_entries(SENSORPUSH_DOMAIN):
        for device in dr.async_entries_for_config_entry(dev_reg, sp_entry.entry_id):
            if mac := mac_from_identifiers(device.identifiers):
                devices.append((device, mac))
    return devices


@callback
def async_track_source_devices(
    hass: HomeAssistant,
    platform: str,
    unique_id: Callable[[str], str],
    *,
    on_create: Callable[[dr.DeviceEntry, str], None] | None = None,
    on_remove: Callable[[str], None] | None = None,
) -> CALLBACK_TYPE:
    """Follow core SensorPush devices being added and removed.

    on_create gets (device, mac) for a new device owned by a sensorpush entry
    whose entity doesn't exist yet. When a device is removed, this platform's
    entity for that MAC is removed once no core SensorPush device has it, and
    on_remove gets the MAC.
    Returns the unsubscribe callback; pass it to entry.async_on_unload.
    """
    ent_reg = er.async_get(hass)

    @callback
    def _handle_device_added(device_id: str) -> None:
        if on_create is None:
            return
        # (device, None) when the device isn't owned by a sensorpush entry
        device, sp_entry = dr.async_get_device_and_config_entry_for_domain(
            hass, device_id, domain=SENSORPUSH_DOMAIN, include_child_devices=False
        )
        if device is None or sp_entry is None:
            return
        mac = mac_from_identifiers(device.identifiers)
        if not mac:
            return
        if ent_reg.async_get_entity_id(platform, DOMAIN, unique_id(mac)):
            return
        on_create(device, mac)

    @callback
    def _handle_device_removed(device_dict: dict[str, Any]) -> None:
        mac = mac_from_identifiers(tuple(i) for i in device_dict.get("identifiers", ()))
        if not mac:
            return
        # Only drop our entity once no core SensorPush device has this MAC
        if any(m == mac for _d, m in async_get_source_devices(hass)):
            return
        # Defer: HA is still dispatching the entity registry update that
        # detaches our entity from the removed device, and removing the entity
        # mid-dispatch makes that update fail.
        hass.loop.call_soon(_remove_entity, mac)

    @callback
    def _remove_entity(mac: str) -> None:
        if entity_id := ent_reg.async_get_entity_id(platform, DOMAIN, unique_id(mac)):
            _LOGGER.info("SensorPush device %s removed; removing %s", mac, entity_id)
            ent_reg.async_remove(entity_id)
        if on_remove is not None:
            on_remove(mac)

    @callback
    def _handle_device_registry_update(
        event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        data = event.data
        if data["action"] == "create":
            _handle_device_added(data["device_id"])
        elif data["action"] == "remove":
            _handle_device_removed(data["device"])

    return hass.bus.async_listen(
        EVENT_DEVICE_REGISTRY_UPDATED, _handle_device_registry_update
    )


@callback
def async_remove_duplicate_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove devices this integration owns and relink its entities.

    HA 2026.8 split every device that was shared with the core sensorpush
    integration into one copy per config entry, so each sensor showed up twice.
    Earlier versions of this integration also created such copies directly via
    DeviceInfo. Relink our entities to the core device and delete the copies.
    """
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    own_devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)

    for device, _mac in async_get_source_devices(hass):
        # Other integrations may have linked entities to our copy — e.g. after
        # the 2026.8 split, Battery Notes' entities ended up on it next to our
        # voltage sensor. async_remove_helper_devices only relinks *our*
        # entities and HA detaches the rest when the device is removed, so
        # move every entity on the copy to the core device first.
        for duplicate in own_devices:
            if not (
                duplicate.identifiers & device.identifiers
                or duplicate.connections & device.connections
            ):
                continue
            for entity in er.async_entries_for_device(
                ent_reg, duplicate.id, include_disabled_entities=True
            ):
                if entity.config_entry_id != entry.entry_id:
                    _LOGGER.info(
                        "Moving %s from duplicate device %s to %s",
                        entity.entity_id,
                        duplicate.id,
                        device.id,
                    )
                    ent_reg.async_update_entity(entity.entity_id, device_id=device.id)

        async_remove_helper_devices(
            hass,
            helper_config_entry_id=entry.entry_id,
            source_device_id=device.id,
        )

    # Anything still owned by this entry has no matching core device (the
    # sensor was removed from the sensorpush integration). Removing the device
    # also removes our entities that were linked to it.
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        _LOGGER.info(
            "Removing orphaned SensorPush Local device %s (%s)",
            device.name,
            device.id,
        )
        dev_reg.async_remove_device(device.id)
