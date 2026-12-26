"""Regression tests for settings polling and Home Assistant DeviceInfo."""

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.switchbot_enhanced import settings_poll as poll
from custom_components.switchbot_enhanced.switch import (
    SwitchBotMeterProButtonToggleDataSourceSwitch,
    SwitchBotMeterProButtonToggleUnitSwitch,
)


@pytest.fixture
def meter(mock_meter_pro_coordinator, monkeypatch):
    coordinator = mock_meter_pro_coordinator
    coordinator.hass = MagicMock()
    coordinator.device.calibration_active = False
    monkeypatch.setattr(poll.bluetooth, "async_ble_device_from_address", MagicMock())
    settings = poll.SettingsPoller(coordinator)
    for cls in (
        SwitchBotMeterProButtonToggleUnitSwitch,
        SwitchBotMeterProButtonToggleDataSourceSwitch,
    ):
        entity = cls(coordinator)
        entity.async_write_ha_state = MagicMock()
        settings.readers[entity] = None
    return settings


async def test_batch_reads_once_and_expires(meter):
    for entity in meter.readers:
        assert not entity.should_poll
    assert await meter.read()
    meter.coordinator.device.get_button_function.assert_awaited_once()
    for entity in meter.readers:
        entity.async_write_ha_state.assert_called_once()
    assert await meter.read()
    assert meter.coordinator.device.get_button_function.await_count == 2


async def test_hung_request_does_not_queue(meter, monkeypatch):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(poll, "READ_TIMEOUT", 0.1)
    meter.coordinator.device.get_button_function.side_effect = hang
    first = asyncio.create_task(meter.read())
    await asyncio.wait_for(started.wait(), 1)
    assert not await meter.read()
    assert not await first
    assert not meter.lock.locked()
    meter.coordinator.device.get_button_function.side_effect = None
    assert await meter.read()


async def test_no_connection_or_unloaded(meter, monkeypatch):
    monkeypatch.setattr(
        poll.bluetooth, "async_ble_device_from_address", lambda *a, **k: None
    )
    assert not await meter.read()
    meter.close()
    assert not await meter.read()
    meter.coordinator.device.get_button_function.assert_not_awaited()


def test_firmware_dataclass(mock_meter_pro_coordinator):
    device = mock_meter_pro_coordinator.device
    device.parsed_data = {}
    entity = SwitchBotMeterProButtonToggleUnitSwitch(mock_meter_pro_coordinator)
    before = entity.device_info
    device.parsed_data["firmware"] = 1.8
    entity._async_update_attrs()
    assert entity.device_info.sw_version == "1.8"
    assert entity.device_info.connections == before.connections


async def test_refresh_waits_for_recent_broadcast(meter, monkeypatch):
    info = MagicMock(time=poll.monotonic() - 300)
    monkeypatch.setattr(poll.bluetooth, "async_last_service_info", lambda *a, **k: info)
    schedule = MagicMock()
    monkeypatch.setattr(poll, "async_call_later", schedule)
    await meter._refresh()
    meter.coordinator.device.get_button_function.assert_not_awaited()
    assert schedule.call_args.args[1] == poll.CHECK_SECONDS
    info.time = poll.monotonic()
    await meter._refresh()
    meter.coordinator.device.get_button_function.assert_awaited_once()
    meter.coordinator.device.disconnect_if_idle.assert_awaited_once()
    assert schedule.call_args.args[1] == poll.REFRESH_SECONDS


async def test_timeout_releases_link(meter):
    meter.coordinator.device.get_button_function.side_effect = TimeoutError
    assert not await meter.read()
    meter.coordinator.device.disconnect_if_idle.assert_awaited_once()


async def test_calibration_prevents_poll(meter):
    meter.coordinator.device.calibration_active = True
    assert not await meter.read()
    meter.coordinator.device.get_button_function.assert_not_awaited()


async def test_batch_and_disconnect_both_hung(meter, monkeypatch):
    monkeypatch.setattr(poll, "BATCH_TIMEOUT", 0.03)
    monkeypatch.setattr(poll, "DISCONNECT_TIMEOUT", 0.03)
    device = meter.coordinator.device
    device.get_button_function.side_effect = asyncio.Event().wait
    device.disconnect_if_idle.side_effect = asyncio.Event().wait
    assert not await asyncio.wait_for(meter.read(), 1)
    device.disconnect_if_idle.assert_awaited_once()
    assert not meter.lock.locked()


async def test_history_on_reconnect_and_background_only(meter, monkeypatch):
    from unittest.mock import AsyncMock

    schedule = MagicMock()
    monkeypatch.setattr(poll, "async_call_later", schedule)
    meter.history = AsyncMock()
    cancel = meter._stop = MagicMock()
    meter.on_reconnect()
    cancel.assert_called_once()
    schedule.assert_called_once()
    await meter.read(next(iter(meter.readers)))
    meter.history.sync.assert_not_called()
    await meter.read()
    meter.history.sync.assert_awaited_once_with(meter.coordinator.device)


async def test_catch_up_uses_history_only_and_yields_to_wizard(meter, monkeypatch):
    from unittest.mock import AsyncMock

    schedule = MagicMock()
    monkeypatch.setattr(poll, "async_call_later", schedule)
    monkeypatch.setattr(poll, "recently_seen", lambda _: True)
    meter.history = AsyncMock(pending=False)
    meter.preparing = lambda: True
    await meter._refresh()
    meter.history.sync.assert_not_awaited()
    meter.preparing = lambda: False
    await meter._refresh()
    meter.history.pending = True
    await meter._refresh()
    assert schedule.call_args.args[1] == poll.RETRY_SECONDS
    meter.coordinator.device.get_button_function.assert_awaited_once()
    assert meter.history.sync.await_count == 2
    meter._settings_due = 0
    meter.history.pending = False
    await meter._refresh()
    assert meter.coordinator.device.get_button_function.await_count == 2
    assert schedule.call_args.args[1] == poll.REFRESH_SECONDS


def test_reconnect_after_unavailability(monkeypatch):
    from custom_components.switchbot_enhanced import coordinator as module

    cls = module.SwitchbotDataUpdateCoordinator
    instance = object.__new__(cls)
    instance.device = MagicMock()
    instance.device.advertisement_changed.return_value = False
    instance.settings = MagicMock()
    instance.model = MagicMock()
    instance.device_name = "Meter"
    base = module.ActiveBluetoothDataUpdateCoordinator
    monkeypatch.setattr(base, "_async_handle_unavailable", MagicMock())
    monkeypatch.setattr(base, "_async_handle_bluetooth_event", MagicMock())
    monkeypatch.setattr(module.switchbot, "parse_advertisement_data", MagicMock())
    info = MagicMock()
    instance._async_handle_unavailable(info)
    for _ in range(2):
        instance._async_handle_bluetooth_event(info, MagicMock())
    instance.settings.on_reconnect.assert_called_once()
