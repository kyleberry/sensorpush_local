"""Tests for the HT1 readings-stale watcher and its binary sensor (SENS-35)."""

# pylint: disable=protected-access,redefined-outer-name
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorpush_local.binary_sensor import (
    SensorPushStaleSensor,
)
from custom_components.sensorpush_local.binary_sensor import (
    async_setup_entry as async_setup_binary_sensor,
)
from custom_components.sensorpush_local.devices import async_get_source_devices
from custom_components.sensorpush_local.stale import FIX_COOLDOWN, STALE_AFTER

from .const import DOMAIN, MANUFACTURER

HT1 = "AA:BB:CC:DD:EE:FF"
HTW = "11:22:33:44:55:66"
LAST_INFO = "custom_components.sensorpush_local.stale.bluetooth.async_last_service_info"
SCANNER_DEVICES = "custom_components.sensorpush_local.stale.bluetooth.async_scanner_devices_by_address"
UTCNOW = "custom_components.sensorpush_local.stale.dt_util.utcnow"


def _info(manufacturer_data, source="proxy-a"):
    info = MagicMock()
    info.manufacturer_data = manufacturer_data
    info.source = source
    return info


@pytest.fixture
def devices(hass, sp_entry, mock_coordinator):
    """Register an HT1 and an HT.w that audits have already seen."""
    dev_reg = dr.async_get(hass)
    for mac, name in ((HT1, "Nursery"), (HTW, "Freezer")):
        dev_reg.async_get_or_create(
            config_entry_id=sp_entry.entry_id,
            identifiers={("bluetooth", mac)},
            manufacturer=MANUFACTURER,
            name=name,
        )
    mock_coordinator.data = {
        HT1: {"voltage": 2.9, "is_legacy": True},
        HTW: {"voltage": 3.0, "is_legacy": False},
    }


def _heard_by(manufacturer_data, source):
    """A BluetoothScannerDevice: what one scanner holds for the sensor."""
    device = MagicMock()
    device.scanner.source = source
    device.advertisement.manufacturer_data = manufacturer_data
    return device


def _check(coordinator, info, now, others=()):
    """Run a check; info is the owner's view, others are other scanners'."""
    devices = [] if info is None else [*others]
    with (
        patch(LAST_INFO, return_value=info),
        patch(SCANNER_DEVICES, return_value=devices),
        patch(UTCNOW, return_value=now),
    ):
        return coordinator.stale_watcher.async_check()


@pytest.mark.usefixtures("devices")
async def test_unchanged_readings_go_stale_and_recover(mock_coordinator):
    """An HT1 whose advertised data stops changing goes stale, then recovers."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    frozen = _info({0x1234: b"\x01"})
    listener = MagicMock()
    mock_coordinator.async_add_listener(listener)

    assert not _check(mock_coordinator, frozen, start)
    assert watcher.is_tracked(HT1)
    assert not watcher.is_tracked(HTW)  # only HT1s are watched
    assert not _check(mock_coordinator, frozen, start + STALE_AFTER / 2)
    assert HT1 not in watcher.stale

    assert _check(mock_coordinator, frozen, start + STALE_AFTER) == [(HT1, "Nursery")]
    assert HT1 in watcher.stale
    assert listener.call_count == 2  # first heard, then stale

    # A new reading (a new manufacturer ID) clears it
    resumed = _info({0x1234: b"\x01", 0x5678: b"\x02"})
    later = start + STALE_AFTER + timedelta(minutes=5)
    assert not _check(mock_coordinator, resumed, later)
    assert HT1 not in watcher.stale
    assert watcher.last_change(HT1) == later
    assert listener.call_count == 3


@pytest.mark.usefixtures("devices")
async def test_fix_cooldown(mock_coordinator):
    """A sensor that was just checked isn't checked again until the cooldown ends."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    frozen = _info({0x1234: b"\x01"})
    _check(mock_coordinator, frozen, start)
    stale_at = start + STALE_AFTER

    with patch(UTCNOW, return_value=stale_at):
        watcher.async_note_fix_attempt(HT1)
    assert not _check(mock_coordinator, frozen, stale_at + timedelta(minutes=5))
    assert HT1 in watcher.stale
    assert _check(mock_coordinator, frozen, stale_at + FIX_COOLDOWN) == [
        (HT1, "Nursery")
    ]


@pytest.mark.usefixtures("devices")
async def test_sensor_out_of_range_is_not_stale(mock_coordinator):
    """A sensor Bluetooth no longer hears is dropped, not reported as stale."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    frozen = _info({0x1234: b"\x01"})
    _check(mock_coordinator, frozen, start)
    _check(mock_coordinator, frozen, start + STALE_AFTER)
    assert HT1 in watcher.stale

    assert not _check(mock_coordinator, None, start + STALE_AFTER * 2)
    assert HT1 not in watcher.stale
    assert not watcher.is_tracked(HT1)


@pytest.mark.usefixtures("devices")
async def test_fix_stale_audits_and_stores(mock_coordinator):
    """async_fix_stale audits the sensor, keeps clock_set_at and starts the cooldown."""
    mock_coordinator.data[HT1]["clock_set_at"] = "2026-11-30T21:55:59"
    _check(mock_coordinator, _info({1: b"\x01"}), dt_util.utcnow())
    result = {"voltage": 2.91, "is_legacy": True, "clock_offset": -20}

    with patch.object(
        mock_coordinator, "audit_device", AsyncMock(return_value=result)
    ) as audit:
        await mock_coordinator.async_fix_stale([(HT1, "Nursery")])

    audit.assert_awaited_once_with(HT1, "Nursery")
    assert mock_coordinator.data[HT1]["voltage"] == 2.91
    assert mock_coordinator.data[HT1]["clock_set_at"] == "2026-11-30T21:55:59"
    assert mock_coordinator.data[HTW]["voltage"] == 3.0
    mock_coordinator._store.async_save.assert_awaited_once()
    assert HT1 in mock_coordinator.stale_watcher._fix_attempts


@pytest.mark.usefixtures("devices")
async def test_fix_stale_failure_marks_unavailable(mock_coordinator):
    """A failed fix audit counts like any failed audit."""
    with patch.object(mock_coordinator, "audit_device", AsyncMock(return_value={})):
        await mock_coordinator.async_fix_stale([(HT1, "Nursery")])

    assert HT1 in mock_coordinator.unavailable
    assert mock_coordinator.data[HT1]["voltage"] == 2.9


@pytest.mark.usefixtures("devices")
async def test_fix_stale_skipped_during_audit(mock_coordinator):
    """While an audit pass runs, it checks the clocks itself."""
    with (
        patch.object(mock_coordinator, "is_audit_running", return_value=True),
        patch.object(mock_coordinator, "audit_device", AsyncMock()) as audit,
    ):
        await mock_coordinator.async_fix_stale([(HT1, "Nursery")])

    audit.assert_not_awaited()


@pytest.mark.usefixtures("devices")
async def test_binary_sensor_entities(hass, mock_coordinator, sp_entry):
    """Only HT1s get the sensor, added as audits identify them."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_entry_id", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = mock_coordinator

    added = []
    await async_setup_binary_sensor(hass, entry, added.extend)
    assert [e._mac for e in added] == [HT1]
    sensor = added[0]
    assert isinstance(sensor, SensorPushStaleSensor)
    assert sensor.unique_id == "sp_aabbccddeeff_readings_stale"
    assert sensor.device_entry.identifiers == {("bluetooth", HT1)}
    assert sensor.available is False  # not heard yet

    start = dt_util.utcnow()
    frozen = _info({1: b"\x01"})
    _check(mock_coordinator, frozen, start)
    assert sensor.available is True
    assert sensor.is_on is False
    assert not sensor.extra_state_attributes
    _check(mock_coordinator, frozen, start + STALE_AFTER)
    assert sensor.is_on is True
    assert sensor.extra_state_attributes == {"last_reading_change": start.isoformat()}

    # A third HT1 identified by a later audit gets its sensor then
    dr.async_get(hass).async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("bluetooth", "77:88:99:AA:BB:CC")},
        manufacturer=MANUFACTURER,
        name="Garage",
    )
    mock_coordinator.async_set_updated_data(
        {**mock_coordinator.data, "77:88:99:AA:BB:CC": {"is_legacy": True}}
    )
    assert [e._mac for e in added] == [HT1, "77:88:99:AA:BB:CC"]


@pytest.mark.usefixtures("devices")
async def test_binary_sensor_removed_with_device(hass, mock_coordinator, sp_entry):
    """Removing the core device removes the entity; re-adding it creates a new one."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="mock_entry_id", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = mock_coordinator
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    device = next(d for d, mac in async_get_source_devices(hass) if mac == HT1)
    ent_reg.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        "sp_aabbccddeeff_readings_stale",
        config_entry=entry,
        device_id=device.id,
    )

    added = []
    await async_setup_binary_sensor(hass, entry, added.extend)
    assert [e._mac for e in added] == [HT1]

    dev_reg.async_remove_device(device.id)
    await hass.async_block_till_done()
    assert (
        ent_reg.async_get_entity_id(
            "binary_sensor", DOMAIN, "sp_aabbccddeeff_readings_stale"
        )
        is None
    )

    # Re-added: the device event alone doesn't add it (audits decide that)...
    dev_reg.async_get_or_create(
        config_entry_id=sp_entry.entry_id,
        identifiers={("bluetooth", HT1)},
        manufacturer=MANUFACTURER,
        name="Nursery",
    )
    await hass.async_block_till_done()
    assert len(added) == 1
    # ...and the next coordinator update does
    mock_coordinator.async_set_updated_data(dict(mock_coordinator.data))
    assert [e._mac for e in added] == [HT1, HT1]


@pytest.mark.usefixtures("devices")
async def test_cooldown_survives_dropping_out(mock_coordinator):
    """A sensor that leaves Bluetooth's history and returns keeps its cooldown."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    frozen = _info({1: b"\x01"})
    _check(mock_coordinator, frozen, start)
    with patch(UTCNOW, return_value=start + STALE_AFTER):
        watcher.async_note_fix_attempt(HT1)

    back = start + STALE_AFTER + timedelta(minutes=5)
    _check(mock_coordinator, None, back)
    _check(mock_coordinator, frozen, back)
    assert not _check(mock_coordinator, frozen, back + STALE_AFTER)
    assert HT1 in watcher.stale


@pytest.mark.usefixtures("devices")
async def test_listeners_follow_tracking(mock_coordinator):
    """Listeners hear when tracking starts or stops, not on each reading change."""
    listener = MagicMock()
    mock_coordinator.async_add_listener(listener)
    start = dt_util.utcnow()

    _check(mock_coordinator, _info({1: b"\x01"}), start)
    assert listener.call_count == 1  # first heard: entity becomes available
    _check(mock_coordinator, _info({1: b"\x01", 2: b"\x02"}), start)
    assert listener.call_count == 1  # a new reading alone doesn't notify
    _check(mock_coordinator, None, start)
    assert listener.call_count == 2  # out of range: entity unavailable
    _check(mock_coordinator, None, start)
    assert listener.call_count == 2


@pytest.mark.usefixtures("devices")
async def test_scanner_handoff_is_not_a_reading(mock_coordinator):
    """Another proxy taking over a frozen sensor doesn't restart the clock (SENS-39).

    Each proxy merges its own manufacturer data, so the dict changes on a
    handoff even though the sensor sent nothing new.
    """
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    near = _info({1: b"\x01", 2: b"\x02", 3: b"\x03"}, "proxy-a")
    far = _info({1: b"\x01", 2: b"\x02"}, "proxy-b")

    _check(mock_coordinator, near, start)
    _check(mock_coordinator, far, start + STALE_AFTER / 2)
    assert watcher.last_change(HT1) == start
    # ...and back again, each proxy's data unchanged since it was last seen
    _check(mock_coordinator, near, start + STALE_AFTER * 3 / 4)
    _check(mock_coordinator, far, start + STALE_AFTER * 7 / 8)
    assert _check(mock_coordinator, far, start + STALE_AFTER) == [(HT1, "Nursery")]
    assert watcher.last_change(HT1) == start

    # A new entry from the proxy that owns the sensor now is a reading
    later = start + STALE_AFTER + timedelta(minutes=5)
    _check(
        mock_coordinator, _info({**far.manufacturer_data, 4: b"\x04"}, "proxy-b"), later
    )
    assert HT1 not in watcher.stale
    assert watcher.last_change(HT1) == later


@pytest.mark.usefixtures("devices")
async def test_cleared_merge_history(mock_coordinator):
    """A proxy dropping its merged data isn't a reading; refilling it is.

    A frozen HT1 sends no manufacturer data, so a cleared history stays empty.
    A working one refills it, even with readings it sent before the clear.
    """
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    _check(mock_coordinator, _info({1: b"\x01", 2: b"\x02"}), start)
    _check(mock_coordinator, _info({}), start + STALE_AFTER / 2)
    assert watcher.last_change(HT1) == start
    assert _check(mock_coordinator, _info({}), start + STALE_AFTER)

    later = start + STALE_AFTER + timedelta(minutes=5)
    _check(mock_coordinator, _info({2: b"\x02"}), later)
    assert HT1 not in watcher.stale
    assert watcher.last_change(HT1) == later


@pytest.mark.usefixtures("devices")
async def test_returning_proxy_is_not_a_reading(mock_coordinator):
    """A proxy taking a frozen sensor back with older entries isn't a reading (SENS-41).

    Proxy B kept hearing the sensor while A owned it, so when it takes over again
    after the freeze, its data holds readings from before the freeze. Those were
    already seen from B at the checks while A owned the sensor.
    """
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    _check(mock_coordinator, _info({1: b"\x01"}, "proxy-b"), start)

    # A takes over; both hear reading 2, then the sensor freezes
    sent = start + timedelta(minutes=5)
    _check(
        mock_coordinator,
        _info({1: b"\x01", 2: b"\x02"}, "proxy-a"),
        sent,
        [_heard_by({1: b"\x01", 2: b"\x02"}, "proxy-b")],
    )
    assert watcher.last_change(HT1) == sent

    # B takes it back, holding nothing it didn't have at the last check
    frozen_b = _info({1: b"\x01", 2: b"\x02"}, "proxy-b")
    still_a = [_heard_by({1: b"\x01", 2: b"\x02"}, "proxy-a")]
    _check(mock_coordinator, frozen_b, sent + STALE_AFTER / 2, still_a)
    assert watcher.last_change(HT1) == sent
    assert _check(mock_coordinator, frozen_b, sent + STALE_AFTER, still_a) == [
        (HT1, "Nursery")
    ]
    _check(mock_coordinator, frozen_b, sent + STALE_AFTER + timedelta(minutes=5))
    assert HT1 in watcher.stale


@pytest.mark.usefixtures("devices")
async def test_recovery_log_names_sources(mock_coordinator, caplog):
    """The recovery line says where the new entries came from (SENS-41)."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    owner = _info({1: b"\x01"}, "proxy-a")
    _check(mock_coordinator, owner, start)
    stale_at = start + STALE_AFTER
    _check(mock_coordinator, owner, stale_at)
    with patch(UTCNOW, return_value=stale_at):
        watcher.async_note_fix_attempt(HT1)

    caplog.set_level("INFO", logger="custom_components.sensorpush_local.stale")
    later = stale_at + timedelta(minutes=5)
    _check(
        mock_coordinator,
        owner,
        later,
        [_heard_by({0x1234: b"\x02"}, "proxy-b")],
    )
    assert HT1 in watcher.stale  # proxy-b is new: nothing to compare with
    _check(
        mock_coordinator,
        owner,
        later + timedelta(minutes=5),
        [_heard_by({0x1234: b"\x02", 0xBEEF: b"\x03"}, "proxy-b")],
    )
    assert HT1 not in watcher.stale
    assert (
        "is sending readings again: new entries from proxy-b [beef] (owner proxy-a),"
        " 2:10:00 after the last change, last clock check 0:10:00 ago" in caplog.text
    )


@pytest.mark.usefixtures("devices")
async def test_reading_heard_by_another_proxy_counts(mock_coordinator):
    """A new entry counts even when a proxy that doesn't own the sensor heard it."""
    watcher = mock_coordinator.stale_watcher
    start = dt_util.utcnow()
    owner = _info({1: b"\x01"}, "proxy-a")
    _check(mock_coordinator, owner, start, [_heard_by({1: b"\x01"}, "proxy-b")])
    _check(
        mock_coordinator,
        owner,
        start + STALE_AFTER,
        [_heard_by({1: b"\x01"}, "proxy-b")],
    )
    assert HT1 in watcher.stale

    later = start + STALE_AFTER + timedelta(minutes=5)
    _check(
        mock_coordinator,
        owner,
        later,
        [_heard_by({1: b"\x01", 2: b"\x02"}, "proxy-b")],
    )
    assert HT1 not in watcher.stale
    assert watcher.last_change(HT1) == later
