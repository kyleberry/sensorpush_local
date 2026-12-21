# pylint: disable=unused-argument,protected-access
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorpush_local import (
    async_setup,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.sensorpush_local.const import DOMAIN

from .const import MANUFACTURER


@pytest.mark.asyncio
async def test_run_audit_service(hass, mock_coordinator):
    """Test that calling the run_audit service triggers a coordinator refresh."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)

    # 1. Set the state to SETUP_IN_PROGRESS so the coordinator allows the refresh
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)

    # 2. Link them up
    mock_coordinator.config_entry = mock_entry

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
    ):

        await async_setup(hass, {})
        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        mock_coordinator.async_refresh.assert_awaited_once()
        mock_coordinator.async_refresh.reset_mock()

        # The action looks up the loaded entry
        mock_entry.mock_state(hass, ConfigEntryState.LOADED)
        await hass.services.async_call(DOMAIN, "run_audit", blocking=True)
        mock_coordinator.async_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_refresh_preserves_data(hass, mock_coordinator, caplog):
    """Test that a concurrent _async_update_data call returns existing data unchanged."""
    coordinator = mock_coordinator
    existing_data = {
        "AA:BB:CC:DD:EE:FF": {
            "voltage": 3.021,
            "rssi": -60,
            "is_legacy": True,
            "source": "hci0",
            "raw_v": 881,
            "temp_at_read": 22,
            "timestamp": "2026-03-21T22:00:00",
        }
    }
    coordinator.data = existing_data

    # Simulate the lock being held by another audit in progress
    async with coordinator.lock:
        result = await coordinator._async_update_data()

    assert result == existing_data
    assert "skipping concurrent refresh" in caplog.text


@pytest.mark.asyncio
async def test_refresh_between_sensors_is_skipped(hass, mock_coordinator, sp_entry):
    """A refresh while an audit is between sensors is skipped.

    The per-connection lock is free between sensors and during retry waits;
    the audit-wide lock must still stop a second pass from starting.
    """
    coordinator = mock_coordinator
    dev_reg = dr.async_get(hass)
    for mac in ("AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"):
        dev_reg.async_get_or_create(
            config_entry_id=sp_entry.entry_id,
            identifiers={("bluetooth", mac)},
            manufacturer=MANUFACTURER,
            name=mac,
        )

    first_sensor_done = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fake_audit(mac, name):  # pylint: disable=unused-argument
        calls.append(mac)
        if len(calls) == 1:
            # Pause between sensors, with the connection lock not held
            first_sensor_done.set()
            await release.wait()
        return {"voltage": 3.0}

    with patch.object(coordinator, "audit_device", side_effect=fake_audit):
        first = asyncio.create_task(coordinator._async_update_data())
        await first_sensor_done.wait()
        assert not coordinator.lock.locked()
        assert coordinator.is_audit_running()

        second = await coordinator._async_update_data()
        assert second == coordinator.data  # skipped, returned existing data
        assert len(calls) == 1

        release.set()
        result = await first

    assert len(calls) == 2
    assert set(result) == {"AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"}
    assert not coordinator.is_audit_running()


@pytest.mark.asyncio
async def test_run_audit_without_loaded_entry(hass):
    """The action is registered by async_setup and fails cleanly with no loaded entry."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)

    await async_setup(hass, {})
    assert hass.services.has_service(DOMAIN, "run_audit")

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "run_audit", blocking=True)
    assert err.value.translation_key == "not_loaded"


@pytest.mark.asyncio
async def test_run_audit_admin_only(hass, hass_admin_user, hass_read_only_user):
    """Only admins can call the action; calls with no user (automations) still run."""
    await async_setup(hass, {})

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "run_audit",
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )

    # An admin gets past the permission check to the handler, which reports
    # that no entry is loaded.
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "run_audit",
            blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )


@pytest.mark.asyncio
async def test_unload_entry(hass, mock_coordinator):
    """Unloading unloads the platforms; the action stays registered."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            return_value=True,
        ),
    ):

        await async_setup(hass, {})
        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert mock_entry.runtime_data is mock_coordinator

        assert await async_unload_entry(hass, mock_entry)
        assert hass.services.has_service(DOMAIN, "run_audit")


@pytest.mark.asyncio
async def test_initial_audit_scheduled_as_background_task(hass, mock_coordinator):
    """Test that setup schedules the initial audit as a background task, not blocking startup."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
        patch.object(mock_entry, "async_create_background_task") as mock_bg_task,
    ):

        await async_setup_entry(hass, mock_entry)

        # Verify a background task was scheduled with the expected name
        mock_bg_task.assert_called_once()
        _, coro, task_name = mock_bg_task.call_args.args
        coro.close()  # prevent "coroutine was never awaited" warning — mock stores but never runs it
        assert task_name == "sensorpush_local_initial_audit"


def _add_source_devices(hass, sp_entry, *macs):
    """Register core SensorPush devices with these MACs."""
    for mac in macs:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=sp_entry.entry_id,
            identifiers={("bluetooth", mac)},
            manufacturer=MANUFACTURER,
            name=f"Sensor {mac}",
        )


async def test_startup_audit_waits_until_every_sensor_is_heard(
    hass, mock_coordinator, sp_entry
):
    """The first audit starts only once a proxy has heard every sensor (SENS-46)."""
    macs = ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    _add_source_devices(hass, sp_entry, *macs)
    heard = set()

    async def hear_next(_delay):
        # Nothing was audited yet, so the saved readings are still available
        mock_coordinator.async_refresh.assert_not_called()
        assert not mock_coordinator.unavailable
        heard.add(macs[len(heard)])

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            side_effect=lambda _hass, mac, connectable: mac in heard,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.asyncio.sleep",
            side_effect=hear_next,
        ) as sleep,
    ):
        await mock_coordinator.async_startup_audit()

    assert sleep.await_count == 2
    mock_coordinator.async_refresh.assert_awaited_once()


async def test_startup_audit_stops_waiting_at_the_limit(
    hass, mock_coordinator, sp_entry, caplog
):
    """A sensor that's never heard doesn't hold up the first audit for good."""
    caplog.set_level("INFO")
    _add_source_devices(hass, sp_entry, "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02")

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            side_effect=lambda _hass, mac, connectable: mac.endswith("01"),
        ),
        patch("custom_components.sensorpush_local.coordinator.asyncio.sleep") as sleep,
    ):
        await mock_coordinator.async_startup_audit()

    assert sum(call.args[0] for call in sleep.await_args_list) == 300
    mock_coordinator.async_refresh.assert_awaited_once()
    assert "without hearing from: AA:BB:CC:DD:EE:02" in caplog.text


@pytest.mark.asyncio
async def test_audit_device_not_found(hass, mock_coordinator, caplog):
    """Test that audit_device returns {} and logs when BLE device is not found."""
    with patch(
        "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
        return_value=None,
    ):
        result = await mock_coordinator.audit_device(
            "AA:BB:CC:DD:EE:FF", "Missing Sensor"
        )

    assert result == {}
    assert "not found by any proxies" in caplog.text


@pytest.mark.asyncio
async def test_audit_device_general_exception(hass, mock_coordinator, caplog):
    """Test that unexpected exceptions are caught and logged without raising."""
    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection",
            side_effect=RuntimeError("proxy died"),
        ),
    ):

        result = await mock_coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Boom Sensor")

    assert result == {}
    assert "RuntimeError" in caplog.text
    assert "proxy died" in caplog.text


@pytest.mark.asyncio
async def test_update_data_stores_successful_audit_result(
    hass, mock_coordinator, sp_entry
):
    """Test that _async_update_data stores the result when audit_device succeeds."""
    dev_reg = dr.async_get(hass)
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_entry_id", data={})
    mock_entry.add_to_hass(hass)

    dev_reg.async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("bluetooth", "AA:BB:CC:DD:EE:FF")},
        manufacturer=MANUFACTURER,
        name="Test Sensor",
    )

    audit_result = {
        "voltage": 3.0,
        "rssi": -55,
        "is_legacy": False,
        "source": "hci0",
        "raw_v": 3000,
        "temp_at_read": 21.0,
        "timestamp": "2026-03-22T00:00:00",
    }

    with patch.object(mock_coordinator, "audit_device", return_value=audit_result):
        result = await mock_coordinator._async_update_data()

    expected = {"AA:BB:CC:DD:EE:FF": audit_result}
    assert result == expected
    mock_coordinator._store.async_save.assert_called_once_with(expected)


@pytest.mark.asyncio
async def test_update_data_keeps_clock_set_at(hass, mock_coordinator, sp_entry):
    """clock_set_at survives later audits that didn't need to set the clock."""
    dr.async_get(hass).async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("bluetooth", "AA:BB:CC:DD:EE:FF")},
        manufacturer=MANUFACTURER,
        name="Test Sensor",
    )
    mock_coordinator.data = {
        "AA:BB:CC:DD:EE:FF": {"voltage": 2.9, "clock_set_at": "2026-11-30T21:55:59"}
    }

    with patch.object(
        mock_coordinator,
        "audit_device",
        return_value={"voltage": 2.91, "clock_offset": -20},
    ):
        result = await mock_coordinator._async_update_data()

    assert result["AA:BB:CC:DD:EE:FF"] == {
        "voltage": 2.91,
        "clock_offset": -20,
        "clock_set_at": "2026-11-30T21:55:59",
    }


@pytest.mark.asyncio
async def test_persisted_data_loaded_on_startup(hass, mock_coordinator):
    """Test that async_load_persisted_data seeds coordinator.data from storage."""
    stored = {"AA:BB:CC:DD:EE:FF": {"voltage": 3.0, "rssi": -55, "source": "hci0"}}
    mock_coordinator._store.async_load.return_value = stored

    await mock_coordinator.async_load_persisted_data()

    assert mock_coordinator.data == stored


@pytest.mark.asyncio
async def test_persisted_data_none_leaves_data_empty(hass, mock_coordinator):
    """Test that async_load_persisted_data with no stored data leaves coordinator.data unchanged."""
    mock_coordinator._store.async_load.return_value = None

    await mock_coordinator.async_load_persisted_data()

    assert mock_coordinator.data == {}


@pytest.mark.asyncio
async def test_setup_loads_persisted_data(hass, mock_coordinator):
    """Test that async_setup_entry calls async_load_persisted_data before the background audit."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
    ):

        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    mock_coordinator._store.async_load.assert_called_once()


@pytest.mark.asyncio
async def test_update_data_skips_device_without_bluetooth_identifier(
    hass, mock_coordinator, sp_entry
):
    """Test that devices lacking a bluetooth identifier are skipped silently."""
    dev_reg = dr.async_get(hass)
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_entry_id", data={})
    mock_entry.add_to_hass(hass)

    # Register a SensorPush device with only a non-bluetooth identifier
    dev_reg.async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("some_other_domain", "12345")},
        manufacturer=MANUFACTURER,
        name="Bluetooth-less Sensor",
    )

    result = await mock_coordinator._async_update_data()
    assert result == {}


@pytest.mark.asyncio
async def test_daily_audit_callback_triggers_refresh(hass, mock_coordinator):
    """Test that the 3am daily callback schedules an async_refresh task."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry

    captured_callback = None

    def fake_track_time_change(_hass, callback, **kwargs):
        nonlocal captured_callback
        captured_callback = callback
        return lambda: None

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
        patch(
            "custom_components.sensorpush_local.async_track_time_change",
            side_effect=fake_track_time_change,
        ),
    ):
        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert captured_callback is not None
    mock_coordinator.async_refresh.reset_mock()

    captured_callback(None)  # pylint: disable=not-callable  # simulate 3am firing
    await hass.async_block_till_done()

    mock_coordinator.async_refresh.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_running", [False, True])
async def test_stale_check_starts_clock_fix(hass, mock_coordinator, audit_running):
    """The 5-minute stale check starts a fix for stale HT1s, unless an audit runs."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry
    to_fix = [("AA:BB:CC:DD:EE:FF", "Nursery")]
    mock_coordinator.stale_watcher.async_check = MagicMock(return_value=to_fix)
    mock_coordinator.async_fix_stale = AsyncMock()
    captured = []

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
        patch(
            "custom_components.sensorpush_local.async_track_time_change",
            return_value=lambda: None,
        ),
        patch(
            "custom_components.sensorpush_local.async_track_time_interval",
            side_effect=lambda _hass, cb, _interval: captured.append(cb)
            or (lambda: None),
        ),
        patch.object(mock_coordinator, "is_audit_running", return_value=audit_running),
    ):
        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        # Checked once at setup; only the interval starts fixes
        mock_coordinator.stale_watcher.async_check.assert_called_once()
        mock_coordinator.async_fix_stale.assert_not_awaited()
        captured[0](None)
        await hass.async_block_till_done(wait_background_tasks=True)

    if audit_running:
        mock_coordinator.async_fix_stale.assert_not_awaited()
    else:
        mock_coordinator.async_fix_stale.assert_awaited_once_with(to_fix)


@pytest.mark.asyncio
async def test_options_update_triggers_reload(hass, mock_coordinator):
    """Test that updating options calls async_reload on the config entry."""
    mock_entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_id", data={}, options={})
    mock_entry.add_to_hass(hass)
    mock_entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    mock_coordinator.config_entry = mock_entry

    with (
        patch(
            "custom_components.sensorpush_local.SensorPushCoordinator",
            return_value=mock_coordinator,
        ),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups"),
        patch(
            "custom_components.sensorpush_local.async_track_time_change",
            return_value=lambda: None,
        ),
    ):
        await async_setup_entry(hass, mock_entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    mock_coordinator.async_refresh.assert_awaited_once()

    with patch.object(hass.config_entries, "async_reload") as mock_reload:
        hass.config_entries.async_update_entry(
            mock_entry, options={"daily_audit_hour": 6}
        )
        await hass.async_block_till_done()
        mock_reload.assert_awaited_once_with(mock_entry.entry_id)


@pytest.mark.asyncio
async def test_failed_audit_marks_unavailable_and_logs_transitions_once(
    hass, mock_coordinator, sp_entry, caplog
):
    """A failed audit makes the sensor unavailable; each transition logs once."""
    dev_reg = dr.async_get(hass)
    dev_reg.async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("bluetooth", "AA:BB:CC:DD:EE:FF")},
        manufacturer=MANUFACTURER,
        name="Freezer",
    )
    mac = "AA:BB:CC:DD:EE:FF"
    good = {"voltage": 3.0, "timestamp": "2026-11-29T03:00:00"}
    mock_coordinator.data = {mac: good}
    unavailable_msg = "Freezer (AA:BB:CC:DD:EE:FF) is unavailable"
    available_msg = "Freezer (AA:BB:CC:DD:EE:FF) is available again"

    with patch.object(mock_coordinator, "audit_device", return_value={}):
        result = await mock_coordinator._async_update_data()
        mock_coordinator.data = result
        assert mac in mock_coordinator.unavailable
        # The last good reading stays in data for diagnostics
        assert result[mac] == good
        assert caplog.text.count(unavailable_msg) == 1

        # A second failed audit doesn't log again
        mock_coordinator.data = await mock_coordinator._async_update_data()
        assert caplog.text.count(unavailable_msg) == 1

    fresh = {"voltage": 2.9, "timestamp": "2026-11-30T03:00:00"}
    with patch.object(mock_coordinator, "audit_device", return_value=fresh):
        result = await mock_coordinator._async_update_data()
    assert mac not in mock_coordinator.unavailable
    assert result[mac] == fresh
    assert caplog.text.count(available_msg) == 1


@pytest.mark.asyncio
async def test_repair_issue_when_core_sensorpush_missing(hass, mock_coordinator):
    """An audit with no core sensorpush entry raises a repair; adding one clears it."""
    issue_reg = ir.async_get(hass)

    await mock_coordinator._async_update_data()
    issue = issue_reg.async_get_issue(DOMAIN, "sensorpush_not_set_up")
    assert issue is not None
    assert issue.translation_key == "sensorpush_not_set_up"

    MockConfigEntry(domain="sensorpush", data={}).add_to_hass(hass)
    await mock_coordinator._async_update_data()
    assert issue_reg.async_get_issue(DOMAIN, "sensorpush_not_set_up") is None
