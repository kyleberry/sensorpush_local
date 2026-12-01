"""Spot HT1s whose readings stopped while they still advertise (SENS-35).

After a power loss an HT1's clock resets to 0, and until something sets it the
sensor advertises without its readings. Home Assistant can't see that
directly: habluetooth merges an advertisement that has no manufacturer data
with the previous one, and skips callbacks for unchanged advertisements. What
it can see is that the merged manufacturer data stops changing. An HT1 puts
its readings in the manufacturer ID itself, so a working one adds a new entry
every sample (every 60 s), while the device stays in Bluetooth's history.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.components import bluetooth
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .devices import async_get_source_devices

if TYPE_CHECKING:
    from .coordinator import SensorPushCoordinator

_LOGGER = logging.getLogger(__name__)

CHECK_INTERVAL = timedelta(minutes=5)
# A working HT1 samples every 60 s, but in stable conditions its readings can
# repeat for a while: over 2026-06 to 11, 11 healthy HT1s had 56 runs of
# identical temperature and humidity longer than 30 min, and the longest was
# 84 min (SENS-35). Two hours never fired on a healthy sensor.
STALE_AFTER = timedelta(hours=2)
# Each fix is a GATT connection, which costs a weak cell. Don't retry a sensor
# whose clock check didn't help more often than this.
FIX_COOLDOWN = timedelta(hours=6)


@dataclass
class _Track:
    """What the watcher last saw from one sensor."""

    manufacturer_data: dict[int, bytes]
    changed_at: datetime


class StaleWatcher:
    """Track when each HT1's advertised readings last changed."""

    def __init__(self, coordinator: SensorPushCoordinator) -> None:
        """Initialize the watcher."""
        self._coordinator = coordinator
        self._tracks: dict[str, _Track] = {}
        # Kept apart from _tracks, so a sensor that drops out of Bluetooth's
        # history and comes back doesn't skip its cooldown.
        self._fix_attempts: dict[str, datetime] = {}
        # MACs whose readings are stale right now
        self.stale: set[str] = set()

    def is_tracked(self, mac: str) -> bool:
        """Return True once the sensor's advertisements have been seen."""
        return mac in self._tracks

    def last_change(self, mac: str) -> datetime | None:
        """Return when the sensor's advertised readings last changed."""
        track = self._tracks.get(mac)
        return track.changed_at if track else None

    @callback
    def async_note_fix_attempt(self, mac: str) -> None:
        """Start the cooldown for a sensor that's just been checked."""
        self._fix_attempts[mac] = dt_util.utcnow()

    @callback
    def async_check(self) -> list[tuple[str, str]]:
        """Update each HT1's state; return (mac, name) for sensors to fix.

        Listeners are notified when a sensor starts or stops being tracked
        (its entity's availability) or goes stale or recovers, not on every
        reading change, so entities don't write a state every check.
        """
        now = dt_util.utcnow()
        data = self._coordinator.data or {}
        to_fix: list[tuple[str, str]] = []
        changed = False

        for device, mac in async_get_source_devices(self._coordinator.hass):
            # The model is known once an audit has read it; HT.w's
            # advertisements haven't been checked, so only HT1s are watched.
            if not data.get(mac, {}).get("is_legacy"):
                continue
            name = device.name_by_user or device.name or mac
            service_info = bluetooth.async_last_service_info(
                self._coordinator.hass, mac, connectable=False
            )
            if service_info is None:
                # Not heard recently: out of range or dead, not frozen.
                if self._tracks.pop(mac, None) is not None:
                    changed = True
                self.stale.discard(mac)
                continue

            track = self._tracks.get(mac)
            if track is None or service_info.manufacturer_data != (
                track.manufacturer_data
            ):
                self._tracks[mac] = _Track(dict(service_info.manufacturer_data), now)
                if track is None:
                    changed = True
                if mac in self.stale:
                    self.stale.discard(mac)
                    changed = True
                    _LOGGER.info("%s (%s) is sending readings again", name, mac)
                continue

            if now - track.changed_at < STALE_AFTER:
                continue
            if mac not in self.stale:
                self.stale.add(mac)
                changed = True
                _LOGGER.warning(
                    "%s (%s) is advertising but its readings haven't changed "
                    "since %s; checking its clock",
                    name,
                    mac,
                    track.changed_at.isoformat(),
                )
            attempted = self._fix_attempts.get(mac)
            if attempted is None or now - attempted >= FIX_COOLDOWN:
                to_fix.append((mac, name))

        if changed:
            self._coordinator.async_update_listeners()
        return to_fix
