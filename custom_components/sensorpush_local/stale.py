"""Spot HT1s whose readings stopped while they still advertise (SENS-35).

After a power loss an HT1's clock resets to 0, and until something sets it the
sensor advertises without its readings. Home Assistant can't see that
directly: habluetooth merges an advertisement that has no manufacturer data
with the previous one, and skips callbacks for unchanged advertisements. What
it can see is that the merged manufacturer data stops changing. An HT1 puts
its readings in the manufacturer ID itself, so a working one adds a new entry
every sample (every 60 s), while the device stays in Bluetooth's history.

That merged data is per scanner: each Bluetooth proxy merges what it heard
itself, and Home Assistant reports the scanner that currently owns the device.
When ownership moves to another proxy, the data changes without a new reading
(SENS-39: an hour into a freeze, a weaker proxy took over and the watcher
started its clock again). So the watcher compares each proxy only with what it
saw from that same proxy, and counts a change only when an entry is new.

Every proxy that hears the sensor is compared on every check, not only the one
that owns it. A proxy that isn't the owner still merges what it hears, so when
it takes the sensor back after a freeze, its data can hold readings from before
the freeze that the watcher never saw from it (SENS-41: five minutes after 8E93
was flagged, a proxy took it back with such entries and cleared the flag).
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
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from homeassistant.core import HomeAssistant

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

    # Merged manufacturer data seen at the last check, per scanner source
    by_source: dict[str, dict[int, bytes]]
    changed_at: datetime


def _new_keys(
    previous: dict[int, bytes] | None, current: dict[int, bytes]
) -> list[int]:
    """Return the keys of entries in current that previous doesn't hold.

    A source not seen before has nothing to compare with, so it doesn't count:
    if the sensor is working, the next check sees that source add an entry.
    Entries going missing don't count either: a scanner can drop its merge
    history (a proxy restart, or Bluetooth clearing the device's history).
    A frozen HT1 sends no manufacturer data, so that history stays empty; a
    working one refills it, even with readings it sent before, and that counts.
    """
    if previous is None:
        return []
    return [key for key, value in current.items() if previous.get(key) != value]


def _describe_sources(new_from: dict[str, list[int]]) -> str:
    """Describe the new entries per source for a log line."""
    return ", ".join(
        f"{source} [{' '.join(f'{key:04x}' for key in keys)}]"
        for source, keys in new_from.items()
    )


def _data_by_source(
    hass: HomeAssistant, mac: str, service_info: BluetoothServiceInfoBleak
) -> dict[str, dict[int, bytes]]:
    """Return the merged manufacturer data each scanner holds for the sensor."""
    by_source = {
        device.scanner.source: dict(device.advertisement.manufacturer_data)
        for device in bluetooth.async_scanner_devices_by_address(
            hass, mac, connectable=False
        )
    }
    # The owner's view is what Home Assistant reports; prefer it if they differ
    by_source[service_info.source] = dict(service_info.manufacturer_data)
    return by_source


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
            current = _data_by_source(self._coordinator.hass, mac, service_info)
            if track is None:
                self._tracks[mac] = _Track(current, now)
                changed = True
                continue
            # Sources not heard this check are dropped: a scanner that expires
            # the device loses its merge history, so its next data starts fresh.
            previous, track.by_source = track.by_source, current
            new_from = {
                source: _new_keys(previous.get(source), data)
                for source, data in current.items()
            }
            if new_from := {source: keys for source, keys in new_from.items() if keys}:
                sources = _describe_sources(new_from)
                _LOGGER.debug(
                    "%s (%s): new reading from %s (owner %s)",
                    name,
                    mac,
                    sources,
                    service_info.source,
                )
                if mac in self.stale:
                    self.stale.discard(mac)
                    changed = True
                    attempted = self._fix_attempts.get(mac)
                    # The sources, the time since the clock check and the
                    # entries tell a real recovery from a false one (SENS-41).
                    _LOGGER.info(
                        "%s (%s) is sending readings again: new entries from %s "
                        "(owner %s), %s after the last change, last clock "
                        "check %s",
                        name,
                        mac,
                        sources,
                        service_info.source,
                        now - track.changed_at,
                        f"{now - attempted} ago" if attempted else "never",
                    )
                track.changed_at = now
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
