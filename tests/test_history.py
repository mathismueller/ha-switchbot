"""Simulate paired Meter Pro CO₂ pages and Recorder imports."""

from unittest.mock import AsyncMock, MagicMock, call

import pytest
from bleak.exc import BleakError
from homeassistant.components.recorder import statistics

from custom_components.switchbot_enhanced import history as hist, services

START = 1800000000
PAIR = bytes.fromhex("963c13963c01f40258")


def window(n, offset=0):
    return dict(
        start_time=START + offset,
        end_time=START + offset + (n - 1) * 120,
        total_records=n,
        step_seconds=120,
    )


@pytest.fixture
def meter(monkeypatch):
    monkeypatch.setattr(hist, "time", lambda: START + 20000)
    hass, entry, device = MagicMock(), MagicMock(), AsyncMock()
    hass.config.components = {"recorder"}
    entry.entry_id = "DEMO"
    store = AsyncMock()
    store.async_load.return_value = None
    monkeypatch.setattr(hist, "history_store", lambda *_: store)
    device.get_history_page.side_effect = lambda i, n: PAIR * (n // 2)
    return hist.MeterHistory(hass, entry), device


async def test_backlog_and_clock_drift(meter, monkeypatch):
    history, device = meter
    recorder = MagicMock()
    submit = recorder.async_import_statistics
    monkeypatch.setattr(statistics, "get_instance", lambda hass: recorder)
    device.get_history_range.return_value = window(82)
    await history.sync(device)
    assert history.pending and len(history.records()) == 32
    assert submit.call_count == 3
    metadata, stats, _ = submit.call_args_list[0].args
    assert metadata["statistic_id"] == "switchbot_enhanced:meter_demo_co2"
    assert len(stats) == 1 and stats[0]["start"].timestamp() == START
    assert stats[0]["mean"] == 550 and stats[0]["mean_weight"] == 30
    assert stats[0]["min"] == 500 and stats[0]["max"] == 600
    await history.sync(device)
    assert len(history.records()) == 82
    assert not history.pending
    history.store.async_load.return_value = history.store.async_save.call_args.args[0]
    restored = hist.MeterHistory(history.hass, history.entry)
    await restored.load()
    device.get_history_page.reset_mock()
    device.get_history_range.return_value = window(84, -87)
    await restored.sync(device)
    await restored.sync(device)
    device.get_history_page.assert_awaited_once_with(82, 2)
    assert [r["timestamp"] for r in restored.records()] == [
        START + 120 * i for i in range(84)
    ]
    device.get_history_range.return_value = window(84, 240)
    await restored.sync(device)
    assert len(restored.records()) == 86


@pytest.mark.parametrize("error", [TimeoutError, BleakError])
async def test_interrupt_resume_and_odd_tail(meter, monkeypatch, error):
    history, device = meter
    history.hass.config.components.clear()
    device.get_history_range.return_value = window(9)
    device.get_history_page.side_effect = [PAIR * 2, error(), PAIR * 2]
    with pytest.raises(error):
        await history.sync(device)
    assert len(history.records()) == 4
    await history.sync(device)
    assert device.get_history_page.await_args_list == [
        call(0, 4),
        call(4, 4),
        call(4, 4),
    ]
    entry = history.entry
    entry.runtime_data.settings.history = history
    monkeypatch.setattr(
        services, "_async_get_switchbot_entry_for_device_id", lambda *_: entry
    )
    response = await services.async_get_meter_history(MagicMock())
    assert len(response["records"]) == 8
    assert response["records"][0] == dict(
        timestamp=START, temperature=22.1, humidity=60, co2=500
    )
    device.erase_history.assert_not_called()


async def test_reject_invalid_range_and_short_page(meter):
    history, device = meter
    device.get_history_range.return_value = window(4, 30000)
    await history.sync(device)
    device.get_history_page.assert_not_called()
    device.get_history_range.return_value = window(4)
    device.get_history_page.side_effect = [PAIR]
    with pytest.raises(ValueError):
        await history.sync(device)
    history.store.async_save.assert_not_called()


@pytest.mark.parametrize("jitter", [-87, 87])
async def test_full_buffer_overlap(meter, jitter):
    history, device = meter
    history.hass.config.components.clear()
    offset = 0

    def page(index, size):
        result = b""
        for i in range(index, index + size, 2):
            ppm = 500 + i + offset
            result += PAIR[:5] + ppm.to_bytes(2, "big") + (ppm + 1).to_bytes(2, "big")
        return result

    device.get_history_page.side_effect = page
    for offset in (0, 2, 4):
        device.get_history_range.return_value = window(
            8, offset * 120 + (jitter if offset else 0)
        )
        await history.sync(device)
    assert [r["co2"] for r in history.records()] == list(range(500, 512))
    assert [r["timestamp"] for r in history.records()] == [
        START + i * 120 for i in range(12)
    ]


async def test_deferred_recorder_and_invalid_samples(meter, monkeypatch):
    history, device = meter
    history.hass.config.components.clear()
    history.entry.entry_id = "01J5K12M9J3R0FZARBP1ZRH4JP"
    recorder = MagicMock()
    monkeypatch.setattr(statistics, "get_instance", lambda hass: recorder)
    device.get_history_range.return_value = window(32)
    bad = bytes.fromhex("ff7f00963cffff0258")
    device.get_history_page.side_effect = lambda i, n: (bad if i == 0 else PAIR) + PAIR
    await history.sync(device)
    assert all(history.records()[0][k] is None for k in hist.UNITS)
    recorder.async_import_statistics.assert_not_called()
    history.hass.config.components.add("recorder")
    recorder.async_import_statistics.side_effect = RuntimeError()
    await history.sync(device)
    assert history.data["published_until"] == 0
    recorder.async_import_statistics.side_effect = None
    recorder.async_import_statistics.reset_mock()
    await history.sync(device)
    assert recorder.async_import_statistics.call_count == 3
    for args in recorder.async_import_statistics.call_args_list:
        assert args.args[1][0]["mean_weight"] == 29


async def test_remove_cache_and_unsupported_device(meter, monkeypatch):
    from custom_components import switchbot_enhanced as component

    history, _ = meter
    monkeypatch.setattr(component, "history_store", lambda *_: history.store)
    await component.async_remove_entry(history.hass, history.entry)
    history.store.async_remove.assert_awaited_once()
    history.entry.runtime_data.settings.history = None
    monkeypatch.setattr(
        services, "_async_get_switchbot_entry_for_device_id", lambda *_: history.entry
    )
    with pytest.raises(services.ServiceValidationError):
        await services.async_get_meter_history(MagicMock())
