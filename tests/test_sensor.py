# pylint: disable=unused-argument
import asyncio
import struct
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak import BleakError

from .const import MOCK_BATT_860MV, MOCK_BATT_MALFORMED, MOCK_MODEL_HT1, MOCK_MODEL_HTW

CHAR_CLOCK = "EF090008-11D6-42BA-93B8-9DD7EC090AA9"


def _clock(offset=0):
    """Return an HT1 clock payload ``offset`` seconds from now."""
    return struct.pack("<I", int(time.time()) + offset)


def _mock_service_info(source="hci0", rssi=-60):
    """Return a minimal BluetoothServiceInfo mock."""
    si = MagicMock()
    si.source = source
    si.rssi = rssi
    return si


@pytest.mark.asyncio
async def test_audit_timeout_exhausted_after_retries(hass, mock_coordinator, caplog):
    """Test that all retry attempts are made and the final timeout is logged."""
    coordinator = mock_coordinator

    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch("asyncio.sleep") as mock_sleep,
    ):

        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = asyncio.TimeoutError
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Test Sensor")
        assert result == {}
        assert "Connection timeout" in caplog.text
        # All 3 attempts made, 2 sleeps between them
        assert mock_conn.call_count == 3
        assert mock_sleep.call_count == 2


@pytest.mark.asyncio
async def test_retry_succeeds_on_second_attempt(hass, mock_coordinator, caplog):
    """Test that a timeout on the first attempt is retried and succeeds."""
    coordinator = mock_coordinator

    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    mock_scanner = MagicMock()
    mock_scanner.name = "Living Room Hub"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_scanner_by_source",
            return_value=mock_scanner,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch("asyncio.sleep") as mock_sleep,
    ):

        mock_client = AsyncMock()
        # First read_gatt_char call times out; second attempt returns valid data
        mock_client.read_gatt_char.side_effect = [
            asyncio.TimeoutError,  # attempt 1: model char times out
            MOCK_MODEL_HTW,  # attempt 2: model char OK
            MOCK_BATT_860MV,  # attempt 2: battery char OK
        ]
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Test Sensor")

        assert result["voltage"] == 0.86
        assert mock_conn.call_count == 2
        assert mock_sleep.call_count == 1
        assert "retrying" in caplog.text


@pytest.mark.asyncio
async def test_malformed_battery_payload(hass, mock_coordinator, caplog):
    """Test that a partial payload is rejected."""
    coordinator = mock_coordinator
    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
    ):

        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = [MOCK_MODEL_HT1, MOCK_BATT_MALFORMED]
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Kitchen Sensor")
        assert result == {}
        assert "Malformed battery payload" in caplog.text


@pytest.mark.asyncio
async def test_coordinator_lock_contention(hass, mock_coordinator, caplog):
    """Test the lock guard using the helper method."""
    coordinator = mock_coordinator

    with patch.object(coordinator, "is_audit_locked", return_value=True):
        result = await coordinator.audit_device("AA:11", "Locked Sensor")

        assert result == {}
        assert "deferred: Lock is held" in caplog.text


@pytest.mark.asyncio
async def test_model_detection_logic(hass, mock_coordinator):
    """Test that HT1 and HT.w use different math, and that RSSI/source come from service_info."""
    coordinator = mock_coordinator

    def create_mock_ble(mac_addr):
        mock_ble = MagicMock()
        mock_ble.address = mac_addr
        return mock_ble

    mock_scanner = MagicMock()
    mock_scanner.name = "Living Room Hub"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address"
        ) as mock_bt_lookup,
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(source="hci0", rssi=-60),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_scanner_by_source",
            return_value=mock_scanner,
        ),
    ):

        mock_client = AsyncMock()
        mock_conn.return_value.__aenter__.return_value = mock_client

        # --- CASE 1: HT1 (Legacy/4-byte) ---
        mac_ht1 = "AA:11"
        mock_bt_lookup.return_value = create_mock_ble(mac_ht1)
        mock_client.read_gatt_char.side_effect = [
            MOCK_MODEL_HT1,
            MOCK_BATT_860MV,
            _clock(),
        ]

        res_ht1 = await coordinator.audit_device(mac_ht1, "HT1 Sensor")

        assert res_ht1["voltage"] == 3.0
        assert res_ht1["is_legacy"] is True
        assert res_ht1["rssi"] == -60
        assert res_ht1["source"] == "Living Room Hub"

        # --- CASE 2: HT.w (Modern/2-byte) ---
        mac_htw = "BB:22"
        mock_bt_lookup.return_value = create_mock_ble(mac_htw)
        mock_client.read_gatt_char.side_effect = [MOCK_MODEL_HTW, MOCK_BATT_860MV]

        res_htw = await coordinator.audit_device(mac_htw, "HTw Sensor")

        assert res_htw["voltage"] == 0.86
        assert res_htw["is_legacy"] is False


@pytest.mark.asyncio
async def test_bleak_error_exhausted_after_retries(hass, mock_coordinator, caplog):
    """Test that all retry attempts are made on BleakError and the final warning is logged."""
    coordinator = mock_coordinator

    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch("asyncio.sleep") as mock_sleep,
    ):

        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = BleakError("proxy died")
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Test Sensor")

    assert result == {}
    assert mock_conn.call_count == 3
    assert mock_sleep.call_count == 2
    assert "all 3 attempts exhausted" in caplog.text


@pytest.mark.asyncio
async def test_bleak_error_triggers_retry(hass, mock_coordinator, caplog):
    """Test that a BleakError is retried and succeeds on the second attempt."""
    coordinator = mock_coordinator

    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"

    mock_scanner = MagicMock()
    mock_scanner.name = "Living Room Hub"

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_scanner_by_source",
            return_value=mock_scanner,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch("asyncio.sleep") as mock_sleep,
    ):

        mock_client = AsyncMock()
        # First attempt: BleakError mid-read; second attempt: success
        mock_client.read_gatt_char.side_effect = [
            BleakError("Peripheral changed connection status"),
            MOCK_MODEL_HTW,
            MOCK_BATT_860MV,
        ]
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Test Sensor")

    assert result["voltage"] == 0.86
    assert mock_conn.call_count == 2
    assert mock_sleep.call_count == 1
    assert "BLE error" in caplog.text
    assert "retrying" in caplog.text


@pytest.mark.asyncio
async def test_source_and_rssi_fallback_when_service_info_none(hass, mock_coordinator):
    """Test that source falls back to ble_device.details and rssi is None when service_info is unavailable."""
    mock_ble = MagicMock()
    mock_ble.address = "AA:11"
    mock_ble.details = {"source": "hci0"}

    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=None,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_scanner_by_source",
            return_value=None,
        ),
    ):

        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = [MOCK_MODEL_HTW, MOCK_BATT_860MV]
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await mock_coordinator.audit_device("AA:11", "Test Sensor")

    assert result["rssi"] is None
    assert result["source"] == "hci0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "payload", "voltage", "flag"),
    [
        # HT1 with bit 15 set: masked to 0x0274 = 628 -> 2.768 V, not 35.536 V
        (MOCK_MODEL_HT1, b"\x74\x82\x00\x00", 2.768, True),
        (MOCK_MODEL_HT1, MOCK_BATT_860MV, 3.0, False),
        # HT.w readings are plain millivolts; no flag handling
        (MOCK_MODEL_HTW, b"\x6c\x0c\x00\x00", 3.18, False),
    ],
)
async def test_ht1_battery_flag_bit_is_masked(
    mock_coordinator, model, payload, voltage, flag
):
    """HT1's bit 15 is a flag, not part of the voltage (SENS-24)."""
    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"
    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
    ):
        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = [model, payload, _clock()]
        mock_conn.return_value.__aenter__.return_value = mock_client

        result = await mock_coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Sensor")

    assert result["voltage"] == voltage
    assert result["battery_flag"] is flag
    # raw_v keeps the value as read, flag bit included, for troubleshooting
    assert result["raw_v"] == int.from_bytes(payload[:2], "little")


async def _audit_with_reads(coordinator, reads):
    """Run audit_device against a client returning ``reads`` in order."""
    mock_ble = MagicMock()
    mock_ble.address = "AA:BB:CC:DD:EE:FF"
    with (
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_ble_device_from_address",
            return_value=mock_ble,
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.bluetooth.async_last_service_info",
            return_value=_mock_service_info(),
        ),
        patch(
            "custom_components.sensorpush_local.coordinator.establish_connection"
        ) as mock_conn,
    ):
        mock_client = AsyncMock()
        mock_client.read_gatt_char.side_effect = reads
        mock_conn.return_value.__aenter__.return_value = mock_client
        result = await coordinator.audit_device("AA:BB:CC:DD:EE:FF", "Nursery")
    return result, mock_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clock", "message", "level"),
    [
        (b"\x00\x00\x00\x00", "reset (0)", "WARNING"),
        (_clock(-3600), "s slow", "INFO"),
    ],
)
async def test_ht1_clock_reset_is_set(mock_coordinator, caplog, clock, message, level):
    """A reset or wrong HT1 clock is written with the current time (SENS-35)."""
    before = int(time.time())
    result, client = await _audit_with_reads(
        mock_coordinator, [MOCK_MODEL_HT1, MOCK_BATT_860MV, clock]
    )

    client.write_gatt_char.assert_awaited_once()
    char, payload = client.write_gatt_char.await_args.args
    assert char == CHAR_CLOCK
    assert client.write_gatt_char.await_args.kwargs == {"response": True}
    assert before <= struct.unpack("<I", payload)[0] <= int(time.time())
    assert result["voltage"] == 3.0
    assert result["clock_offset"] < -300
    assert result["clock_set_at"]
    assert [r.levelname for r in caplog.records if message in r.getMessage()] == [level]


@pytest.mark.asyncio
async def test_ht1_clock_in_tolerance_is_left_alone(mock_coordinator):
    """A clock within a few minutes isn't written; healthy HT1s lag by up to a sample."""
    result, client = await _audit_with_reads(
        mock_coordinator, [MOCK_MODEL_HT1, MOCK_BATT_860MV, _clock(-30)]
    )

    client.write_gatt_char.assert_not_awaited()
    assert -35 <= result["clock_offset"] <= -29
    assert "clock_set_at" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clock_read", [BleakError("disconnected"), asyncio.TimeoutError, b"\x00\x00"]
)
async def test_ht1_clock_failure_keeps_battery_reading(mock_coordinator, clock_read):
    """A failed or odd clock read doesn't fail the battery audit."""
    result, client = await _audit_with_reads(
        mock_coordinator, [MOCK_MODEL_HT1, MOCK_BATT_860MV, clock_read]
    )

    client.write_gatt_char.assert_not_awaited()
    assert result["voltage"] == 3.0
    assert "clock_offset" not in result


@pytest.mark.asyncio
async def test_htw_clock_not_read(mock_coordinator):
    """Only HT1s get the clock check; HT.w's GATT layout isn't verified."""
    result, client = await _audit_with_reads(
        mock_coordinator, [MOCK_MODEL_HTW, MOCK_BATT_860MV]
    )

    assert client.read_gatt_char.await_count == 2
    client.write_gatt_char.assert_not_awaited()
    assert "clock_offset" not in result


@pytest.mark.asyncio
async def test_ht1_fast_clock_is_set(mock_coordinator, caplog):
    """A clock that drifted ahead is corrected and logged at info (SENS-35)."""
    result, client = await _audit_with_reads(
        mock_coordinator, [MOCK_MODEL_HT1, MOCK_BATT_860MV, _clock(8886)]
    )

    client.write_gatt_char.assert_awaited_once()
    # The read and the audit can straddle a second boundary
    assert result["clock_offset"] in (8885, 8886)
    assert f"{result['clock_offset']} s fast" in caplog.text
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
