"""SensorPush Local: battery voltage for SensorPush sensors over Bluetooth."""

import asyncio
import logging
from datetime import datetime

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .const import CONF_DAILY_AUDIT_HOUR, DEFAULT_DAILY_AUDIT_HOUR, DOMAIN
from .coordinator import (
    ISSUE_SENSORPUSH_NOT_SET_UP,
    SensorPushConfigEntry,
    SensorPushCoordinator,
)
from .devices import async_remove_duplicate_devices
from .stale import CHECK_INTERVAL

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
SERVICE_RUN_AUDIT = "run_audit"


async def async_setup(
    hass: HomeAssistant, config: ConfigType  # pylint: disable=unused-argument
) -> bool:
    """Register the integration's actions.

    Actions are registered once for the integration, not per config entry, so
    they exist even while the entry isn't loaded and can report that instead
    of disappearing.
    """

    async def handle_manual_audit(
        call: ServiceCall,  # pylint: disable=unused-argument
    ) -> None:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_loaded"
            )
        entry: SensorPushConfigEntry = entries[0]
        _LOGGER.info("Manual SensorPush Local Audit triggered")
        try:
            await entry.async_create_background_task(
                hass,
                entry.runtime_data.async_refresh(),
                "sensorpush_local_manual_audit",
            )
        except asyncio.CancelledError as err:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="audit_cancelled"
            ) from err

    # Admin-only: an audit opens a Bluetooth connection to every sensor, which
    # takes 10-45 s each and uses battery. Calls with no user, such as from
    # automations, still pass; user-attributed calls need an admin.
    async_register_admin_service(hass, DOMAIN, SERVICE_RUN_AUDIT, handle_manual_audit)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SensorPushConfigEntry) -> bool:
    """Set up SensorPush Local from a config entry."""
    coordinator = SensorPushCoordinator(hass, entry)

    # Seed coordinator with last-known values so entities are not "Unavailable"
    # immediately after a restart while the background audit is still running.
    await coordinator.async_load_persisted_data()

    # Clean up duplicate devices left by HA 2026.8's device split before the
    # sensor platform links entities to the core sensorpush devices.
    async_remove_duplicate_devices(hass, entry)

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Run the initial audit in the background so HA startup is not blocked.
    # GATT connections can take 10-45s per device; blocking setup causes the
    # stage 2 bootstrap timeout to fire on systems with multiple sensors.
    # It first waits for the Bluetooth proxies to hear the sensors.
    entry.async_create_background_task(
        hass,
        coordinator.async_startup_audit(),
        "sensorpush_local_initial_audit",
    )

    # Schedule the recurring daily audit at the configured hour.
    daily_hour = entry.options.get(CONF_DAILY_AUDIT_HOUR, DEFAULT_DAILY_AUDIT_HOUR)

    @callback
    def _handle_daily_audit(_now: datetime) -> None:
        _LOGGER.info(
            "Scheduled daily SensorPush Local audit firing (hour=%d)", daily_hour
        )
        entry.async_create_background_task(
            hass,
            coordinator.async_refresh(),
            "sensorpush_local_daily_audit",
        )

    # Unsubscribed when the entry unloads (only once the platforms unloaded).
    entry.async_on_unload(
        async_track_time_change(
            hass, _handle_daily_audit, hour=int(daily_hour), minute=0, second=0
        )
    )

    # Watch HT1 advertisements for readings that stopped (SENS-35) and set
    # the clock of any that did, instead of waiting for the daily audit.
    @callback
    def _check_stale(_now: datetime) -> None:
        to_fix = coordinator.stale_watcher.async_check()
        if to_fix and not coordinator.is_audit_running():
            entry.async_create_background_task(
                hass,
                coordinator.async_fix_stale(to_fix),
                "sensorpush_local_stale_fix",
            )

    entry.async_on_unload(async_track_time_interval(hass, _check_stale, CHECK_INTERVAL))
    # Check once now, so sensors already heard get available Readings stale
    # entities without waiting for the first interval. A first look never
    # finds a sensor stale, so there's nothing to fix yet.
    coordinator.stale_watcher.async_check()

    # Reload the entry when options change so the new schedule/retry values take effect.
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    return True


async def _async_reload_entry(
    hass: HomeAssistant, entry: SensorPushConfigEntry
) -> None:
    """Reload the config entry when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: SensorPushConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: SensorPushConfigEntry  # pylint: disable=unused-argument
) -> None:
    """Clear this integration's repair when the entry is deleted.

    Audits clear it once the core integration is set up, but with the entry
    gone no audit runs, and the repair would outlive the integration.
    """
    ir.async_delete_issue(hass, DOMAIN, ISSUE_SENSORPUSH_NOT_SET_UP)
