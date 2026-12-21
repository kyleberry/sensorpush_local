"""Coordinator that runs the SensorPush Local GATT audits."""

import asyncio
import logging
import struct
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache as BleakClient
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CHAR_BATTERY,
    CHAR_CLOCK,
    CHAR_MODEL,
    CONF_MAX_RETRIES,
    DEFAULT_MAX_RETRIES,
    DOMAIN,
    SENSORPUSH_DOMAIN,
)
from .devices import async_get_source_devices
from .stale import StaleWatcher

_LOGGER = logging.getLogger(__name__)

_RETRY_DELAY_SECS = 10  # seconds between retry attempts
# The startup audit waits this long for Bluetooth to hear every sensor. ESPHome
# proxies connect after startup: after a restart on 2026-12-21 the last of 13
# sensors was heard 166 s in, and an audit 43 s in found none (SENS-46).
_STARTUP_WAIT_SECS = 300
_STARTUP_POLL_SECS = 5
_HT1_FLAG_BIT = 0x8000  # HT1 battery flag, not part of the reading
# Set an HT1's clock when it's this far off. Healthy sensors read 16-36 s
# behind, since the value tracks the latest sample (every 60 s).
_CLOCK_TOLERANCE_SECS = 300
ISSUE_SENSORPUSH_NOT_SET_UP = "sensorpush_not_set_up"
_STORAGE_KEY = f"{DOMAIN}.data"
_STORAGE_VERSION = 1

# One sensor's last successful audit (voltage, rssi, raw_v, ...)
type AuditData = dict[str, Any]
# Audit data by upper-case MAC
type CoordinatorData = dict[str, AuditData]


class SensorPushCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Manage Bluetooth audits centrally with a global lock."""

    config_entry: "SensorPushConfigEntry"

    def __init__(self, hass: HomeAssistant, entry: "SensorPushConfigEntry") -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,
            config_entry=entry,
        )
        # Held per GATT connection, so only one connection runs at a time.
        self.lock = asyncio.Lock()
        # Held for a whole audit pass. self.lock is released between sensors
        # and during retry waits, so it can't tell a second refresh that an
        # audit is already running.
        self._audit_lock = asyncio.Lock()
        self.data = {}
        self._store: Store[CoordinatorData] = Store(
            hass, _STORAGE_VERSION, _STORAGE_KEY
        )
        # MACs whose last audit failed. Their entities are unavailable until
        # the next successful audit; coordinator.data keeps the last good
        # reading for diagnostics. Not persisted: the startup audit decides.
        self.unavailable: set[str] = set()
        self.stale_watcher = StaleWatcher(self)

    def is_audit_locked(self) -> bool:
        """Check if the shared lock is currently held."""
        return self.lock.locked()

    def is_audit_running(self) -> bool:
        """Check if an audit pass is in progress."""
        return self._audit_lock.locked()

    async def async_load_persisted_data(self) -> None:
        """Seed coordinator data from storage so entities survive a restart."""
        stored = await self._store.async_load()
        if stored:
            self.data = stored
            _LOGGER.debug("Loaded persisted data for %d device(s)", len(stored))

    @callback
    def _async_unheard_sensors(self) -> list[str]:
        """Return the MACs no connectable scanner has heard, so can't be audited."""
        return [
            mac
            for _, mac in async_get_source_devices(self.hass)
            if not bluetooth.async_ble_device_from_address(
                self.hass, mac, connectable=True
            )
        ]

    async def async_startup_audit(self) -> None:
        """Run the first audit once Bluetooth has heard every sensor.

        Until then entities keep their saved readings. Auditing a sensor that
        no proxy has heard yet fails at once and leaves its entity unavailable
        until the daily audit (SENS-46). A sensor still unheard at the time
        limit is out of range or dead, so the audit then counts it as failed.
        """
        for _ in range(_STARTUP_WAIT_SECS // _STARTUP_POLL_SECS):
            if not (unheard := self._async_unheard_sensors()):
                break
            await asyncio.sleep(_STARTUP_POLL_SECS)
        else:
            _LOGGER.info(
                "Starting the first audit without hearing from: %s",
                ", ".join(unheard),
            )
        await self.async_refresh()

    async def _async_update_data(self) -> CoordinatorData:
        """Fetch data for all registered SensorPush devices in a serial loop."""
        if self.is_audit_running() or self.lock.locked():
            _LOGGER.debug(
                "Audit already in progress — skipping concurrent refresh to preserve existing data."
            )
            return self.data

        async with self._audit_lock:
            self._async_update_issues()

            # Carry forward last-known data; only overwrite on successful audit
            new_data = dict(self.data or {})

            # Devices owned by the core sensorpush integration
            sensor_devices = async_get_source_devices(self.hass)

            updated = 0
            for device, mac in sensor_devices:
                name = device.name_by_user or device.name or "Unknown Sensor"

                # Perform the GATT audit
                result = await self.audit_device(mac, name)
                if self._apply_result(new_data, mac, name, result):
                    updated += 1

            _LOGGER.info(
                "SensorPush Local audit complete — %d/%d device(s) updated",
                updated,
                len(sensor_devices),
            )
            await self._store.async_save(new_data)
            return new_data

    def _apply_result(
        self, new_data: CoordinatorData, mac: str, name: str, result: AuditData
    ) -> bool:
        """Store one audit's result in new_data and track availability."""
        if not result:
            if mac not in self.unavailable:
                # Logged once; the next line is the recovery below.
                self.unavailable.add(mac)
                _LOGGER.info(
                    "%s (%s) is unavailable: its battery audit failed", name, mac
                )
            return False
        # Keep when the clock was last set across later audits
        if "clock_set_at" not in result and (
            prev_set := new_data.get(mac, {}).get("clock_set_at")
        ):
            result["clock_set_at"] = prev_set
        new_data[mac] = result
        if mac in self.unavailable:
            self.unavailable.discard(mac)
            _LOGGER.info("%s (%s) is available again", name, mac)
        return True

    async def async_fix_stale(self, sensors: list[tuple[str, str]]) -> None:
        """Audit HT1s whose readings went stale, which sets a reset clock.

        Skipped while an audit pass runs, since that pass checks every clock
        anyway; the watcher asks again at its next check.
        """
        if self.is_audit_running() or self.lock.locked():
            return
        async with self._audit_lock:
            new_data = dict(self.data or {})
            for mac, name in sensors:
                self.stale_watcher.async_note_fix_attempt(mac)
                result = await self.audit_device(mac, name)
                self._apply_result(new_data, mac, name, result)
            await self._store.async_save(new_data)
            self.async_set_updated_data(new_data)

    @callback
    def _async_update_issues(self) -> None:
        """Raise or clear the repair issue for a missing core SensorPush integration.

        Checked at every audit, so adding the integration clears it on the next
        one. There's deliberately no issue for "no connectable Bluetooth
        scanner": ESPHome proxies connect after startup, so the startup audit
        would raise it on a working system and leave it up for a day.
        """
        if self.hass.config_entries.async_entries(SENSORPUSH_DOMAIN):
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SENSORPUSH_NOT_SET_UP)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_SENSORPUSH_NOT_SET_UP,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_SENSORPUSH_NOT_SET_UP,
            learn_more_url="https://www.home-assistant.io/integrations/sensorpush/",
        )

    async def audit_device(self, mac: str, name: str) -> AuditData:
        """Perform a GATT audit, retrying on timeout or BLE errors.

        Retry count is read from entry options at call time (default: DEFAULT_MAX_RETRIES).
        The lock is released between retry attempts so that other devices in the
        audit queue are not blocked during the backoff sleep.  Each attempt calls
        async_ble_device_from_address fresh, so a retry may be routed to a
        different (now-free) proxy than the one that failed.
        """
        max_retries = self.config_entry.options.get(
            CONF_MAX_RETRIES, DEFAULT_MAX_RETRIES
        )
        max_attempts = int(max_retries) + 1

        for attempt in range(1, max_attempts + 1):
            should_retry = False
            if self.is_audit_locked():
                _LOGGER.debug("Audit for %s (%s) deferred: Lock is held...", name, mac)
                return {}

            async with self.lock:
                ble_device = bluetooth.async_ble_device_from_address(
                    self.hass, mac, connectable=True
                )
                if not ble_device:
                    _LOGGER.debug("Device %s (%s) not found by any proxies.", mac, name)
                    return {}

                # Capture pre-connection advertisement data for RSSI and source.
                # BLEDevice.rssi was removed in newer bleak/habluetooth; service_info
                # is the correct way to obtain it in HA.
                service_info = bluetooth.async_last_service_info(
                    self.hass, mac, connectable=True
                )

                try:
                    async with await establish_connection(
                        BleakClient, ble_device, name, timeout=45.0
                    ) as client:
                        result = await self._read_gatt_chars(
                            client, service_info, ble_device, name
                        )
                        return result

                except asyncio.TimeoutError:
                    should_retry = True
                    if attempt < max_attempts:
                        _LOGGER.debug(
                            "Timeout for %s (%s) — attempt %d/%d, retrying in %ds",
                            name,
                            mac,
                            attempt,
                            max_attempts,
                            _RETRY_DELAY_SECS,
                        )
                    else:
                        _LOGGER.debug(
                            "Connection timeout for %s (%s) — all %d attempts exhausted.",
                            name,
                            mac,
                            max_attempts,
                        )
                except BleakError as err:
                    should_retry = True
                    if attempt < max_attempts:
                        _LOGGER.debug(
                            "BLE error for %s (%s): %s — attempt %d/%d, retrying in %ds",
                            name,
                            mac,
                            err,
                            attempt,
                            max_attempts,
                            _RETRY_DELAY_SECS,
                        )
                    else:
                        _LOGGER.debug(
                            "BLE error for %s (%s): %s — all %d attempts exhausted.",
                            name,
                            mac,
                            err,
                            max_attempts,
                        )
                except Exception as err:  # pylint: disable=broad-exception-caught
                    _LOGGER.error(
                        "Audit error for %s: %s - %s", name, type(err).__name__, err
                    )
                    return {}

            # Lock released. Wait before retry so the proxy has time to free up
            # and HA may select a different proxy on the next attempt.
            if should_retry and attempt < max_attempts:
                await asyncio.sleep(_RETRY_DELAY_SECS)

        return {}

    async def _read_gatt_chars(
        self,
        client: BleakClient,
        service_info: BluetoothServiceInfoBleak | None,
        ble_device: BLEDevice,
        name: str,
    ) -> AuditData:
        """Read model and battery GATT characteristics and return parsed audit data."""
        res_model = await asyncio.wait_for(client.read_gatt_char(CHAR_MODEL), 10.0)
        res_batt = await asyncio.wait_for(client.read_gatt_char(CHAR_BATTERY), 10.0)

        if len(res_batt) != 4:
            _LOGGER.error(
                "Malformed battery payload from %s: %d bytes",
                name,
                len(res_batt),
            )
            return {}

        # v_raw: millivolts; t_at_read: raw uint16 from device (units device-dependent)
        v_raw, t_at_read = struct.unpack("<HH", res_batt)
        is_legacy = len(res_model) == 4

        voltage, battery_flag = _decode_battery(v_raw, is_legacy)

        source = (
            service_info.source
            if service_info
            else (ble_device.details or {}).get("source", "unknown")
        )
        scanner = bluetooth.async_scanner_by_source(self.hass, source)
        source_name = scanner.name if (scanner and scanner.name) else source

        return {
            "voltage": round(voltage, 3),
            "rssi": service_info.rssi if service_info else None,
            "raw_v": v_raw,
            "temp_at_read": t_at_read,
            "is_legacy": is_legacy,
            "battery_flag": battery_flag,
            "source": source_name,
            "timestamp": dt_util.utcnow().isoformat(),
            **(await self._sync_clock(client, name) if is_legacy else {}),
        }

    async def _sync_clock(self, client: BleakClient, name: str) -> dict[str, Any]:
        """Read an HT1's clock and set it when it's reset or off (SENS-35).

        After a power loss (battery swap, or a brownout on a weak cell) the
        clock reads 0, and the sensor keeps advertising without its readings,
        so the core sensorpush entities keep their last values. SensorPush
        gateways and the app used to set it; this does the same. A failure
        here doesn't fail the battery audit.
        """
        try:
            raw = await asyncio.wait_for(client.read_gatt_char(CHAR_CLOCK), 10.0)
            if len(raw) != 4:
                _LOGGER.debug(
                    "Unexpected clock payload from %s: %d bytes", name, len(raw)
                )
                return {}
            sensor_clock: int = struct.unpack("<I", raw)[0]
            now = int(dt_util.utcnow().timestamp())
            offset = sensor_clock - now
            if abs(offset) <= _CLOCK_TOLERANCE_SECS:
                return {"clock_offset": offset}
            await asyncio.wait_for(
                client.write_gatt_char(
                    CHAR_CLOCK, struct.pack("<I", now), response=True
                ),
                10.0,
            )
        except (asyncio.TimeoutError, BleakError) as err:
            _LOGGER.debug("Clock check for %s failed: %s", name, err)
            return {}
        if sensor_clock == 0:
            _LOGGER.warning(
                "%s's clock was reset (0); set it to the current time. An HT1 "
                "sends no readings while its clock is reset, usually after a "
                "battery swap or a low-battery brownout",
                name,
            )
        else:
            # Drift, not a reset: the sensor kept sending readings. Without a
            # gateway or the app, nothing else corrects it (HT1s drifted by
            # 1-2.5 h between about 2026-04 and 2026-12).
            _LOGGER.info(
                "%s's clock was %d s %s; set it to the current time",
                name,
                abs(offset),
                "fast" if offset > 0 else "slow",
            )
        return {
            "clock_offset": offset,
            "clock_set_at": dt_util.utcnow().isoformat(),
        }


def _decode_battery(v_raw: int, is_legacy: bool) -> tuple[float, bool]:
    """Return (volts, battery_flag) for a raw battery reading.

    HT1 sets bit 15 once its battery runs low (seen at about 2.85-2.9 V), and
    the reading stops changing while it's set. It isn't part of the value:
    without the mask, raw 0x8274 read as 35.5 V (SENS-24).
    wxfield/ha-sensorpush-ht1's decoder masks it the same way. HT.w readings
    are plain millivolts.
    """
    if not is_legacy:
        return float(v_raw) / 1000.0, False
    battery_flag = bool(v_raw & _HT1_FLAG_BIT)
    return (float(v_raw & ~_HT1_FLAG_BIT) + 2140.0) / 1000.0, battery_flag


type SensorPushConfigEntry = ConfigEntry[SensorPushCoordinator]
