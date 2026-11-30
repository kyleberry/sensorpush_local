"""Exercise audit cleanup through Home Assistant's config-entry lifecycle."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorpush_local import async_unload_entry
from custom_components.sensorpush_local.const import DOMAIN


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("trigger", ["initial", "daily", "manual", "manual_caller"])
async def test_unload_cancels_running_audit(hass, trigger):
    """Unloading cancels each audit source and releases both coordinator locks."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    started = asyncio.Event()
    release = asyncio.Event()
    audit_task = None
    service_task = None
    unsubscribe = MagicMock()

    async def connect(*_args, **_kwargs):
        nonlocal audit_task
        audit_task = asyncio.current_task()
        started.set()
        await release.wait()
        raise TimeoutError

    devices = [(MagicMock(name_by_user="Kitchen"), "AA:BB:CC:DD:EE:FF")]
    with (
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_load",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_save",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.async_get_source_devices"
        ) as sources,
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address"
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info"
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection",
            side_effect=connect,
        ),
        patch(
            "custom_components.sensorpush_local.async_track_time_change",
            return_value=unsubscribe,
        ) as schedule,
    ):
        sources.return_value = devices if trigger == "initial" else []
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = entry.runtime_data
        try:
            if trigger != "initial":
                await hass.async_block_till_done(wait_background_tasks=True)
                sources.return_value = devices
                if trigger == "daily":
                    schedule.call_args.args[1](None)
                else:
                    service_task = asyncio.create_task(
                        hass.services.async_call(DOMAIN, "run_audit", blocking=True)
                    )
            await asyncio.wait_for(started.wait(), timeout=5)
            assert coordinator.is_audit_running()
            assert coordinator.is_audit_locked()

            if trigger == "manual_caller":
                service_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service_task

            assert await hass.config_entries.async_unload(entry.entry_id)
            if trigger == "manual":
                with pytest.raises(HomeAssistantError) as err:
                    await service_task
                assert err.value.translation_key == "audit_cancelled"
            assert entry.state is ConfigEntryState.NOT_LOADED
            unsubscribe.assert_called_once_with()
            assert not hasattr(entry, "runtime_data")
            assert audit_task.cancelled()
            assert not coordinator.is_audit_running()
            assert not coordinator.is_audit_locked()
        finally:
            # Also clean up on failure, so a regression cannot leave a BLE task behind.
            for task in (audit_task, service_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (audit_task, service_task) if task is not None),
                return_exceptions=True,
            )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("unload_ok", [True, False])
async def test_unload_cleanup_depends_on_platform_unload(hass, unload_ok):
    """Unsubscribe and drop runtime data only after successful platform unload."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    unsubscribe = MagicMock()
    with (
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_load",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_save",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.sensorpush_local.async_track_time_change",
            return_value=unsubscribe,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        with patch.object(
            hass.config_entries, "async_unload_platforms", return_value=unload_ok
        ):
            if unload_ok:
                assert await hass.config_entries.async_unload(entry.entry_id)
            else:
                # Inspect the failed-platform contract before framework teardown.
                assert not await async_unload_entry(hass, entry)
        if unload_ok:
            unsubscribe.assert_called_once_with()
            assert not hasattr(entry, "runtime_data")
        else:
            unsubscribe.assert_not_called()
            assert entry.runtime_data is coordinator
        if not unload_ok:
            assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_remove_entry_clears_repair(hass):
    """Deleting the entry removes the sensorpush_not_set_up repair."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_load",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.Store.async_save",
            new_callable=AsyncMock,
        ),
    ):
        # No core sensorpush entry, so the startup audit raises the repair
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        issue_reg = ir.async_get(hass)
        assert issue_reg.async_get_issue(DOMAIN, "sensorpush_not_set_up")

        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, "sensorpush_not_set_up") is None
