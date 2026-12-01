from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CONF_DAILY_AUDIT_HOUR,
    CONF_MAX_RETRIES,
    DEFAULT_DAILY_AUDIT_HOUR,
    DEFAULT_MAX_RETRIES,
)
from .coordinator import SensorPushConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # pylint: disable=unused-argument
    entry: SensorPushConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data

    return {
        "options": {
            "daily_audit_hour": entry.options.get(
                CONF_DAILY_AUDIT_HOUR, DEFAULT_DAILY_AUDIT_HOUR
            ),
            "max_retries": entry.options.get(CONF_MAX_RETRIES, DEFAULT_MAX_RETRIES),
        },
        "coordinator": {
            "device_count": len(coordinator.data) if coordinator.data else 0,
            "audit_locked": coordinator.is_audit_locked(),
            "audit_running": coordinator.is_audit_running(),
            "last_update_success": coordinator.last_update_success,
        },
        "devices": {
            mac: {
                "voltage": data.get("voltage"),
                "rssi_at_read": data.get("rssi"),
                "proxy_source": data.get("source"),
                "model_type": (
                    "Legacy (HT1)" if data.get("is_legacy") else "Modern (HT.w/HTP.xw)"
                ),
                "battery_flag": data.get("battery_flag", False),
                "last_audit": data.get("timestamp"),
                "clock_offset": data.get("clock_offset"),
                "clock_set_at": data.get("clock_set_at"),
                "unavailable": mac in coordinator.unavailable,
                "readings_stale": mac in coordinator.stale_watcher.stale,
            }
            for mac, data in (coordinator.data or {}).items()
        },
    }
