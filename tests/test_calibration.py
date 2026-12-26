"""Simulate the complete workflow without sending hardware commands."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.switchbot_enhanced import calibration as cal


@pytest.fixture
def wizard(monkeypatch):
    button = MagicMock()
    button.entity_id = "button.meter"
    button.coordinator.device_name = "Meter Pro"
    button.coordinator.settings.lock = asyncio.Lock()
    button.coordinator.device.disconnect_if_idle = AsyncMock()
    button.coordinator.hass = button.hass
    monkeypatch.setattr(cal, "recently_seen", lambda _: True)
    button.coordinator.device.calibrate_co2_sensor = AsyncMock()
    client = MagicMock()
    client.user.id = "user"
    button.hass.data = {
        cal.STRINGS: cal._wizard_assets()[2],
        cal.CLIENTS: {(client, 10): ("user", "en")},
    }
    monkeypatch.setattr(cal.bluetooth, "async_ble_device_from_address", MagicMock())
    monkeypatch.setattr(cal, "async_call_later", MagicMock())
    monkeypatch.setattr(cal.persistent_notification, "async_create", MagicMock())
    monkeypatch.setattr(cal.persistent_notification, "async_dismiss", MagicMock())
    w = cal.Calibration(button)
    w.open("user")
    client.send_event.assert_called_once_with(
        10, {**w.snapshot(), "strings": cal._strings(button.hass, "en")}
    )
    return w


async def test_confirm_wait_and_resume(wizard):
    w = wizard
    send = w.button.coordinator.device.calibrate_co2_sensor
    session = w.session
    with pytest.raises(ValueError):
        await w.step("user", session, "start")
    await w.step("user", session, "prepare")
    with pytest.raises(ValueError, match="minute"):
        await w.step("user", session, "start")
    send.assert_not_awaited()
    w.until -= 61
    with pytest.raises(ValueError):
        await w.step("other", session, "start")
    result = await w.step("user", session, "start")
    assert result["phase"] == "running" and 299 < result["remaining"] <= 300
    w.open("user")
    assert w.session == session
    for action in ("start", "prepare", "cancel"):
        with pytest.raises(ValueError):
            await w.step("user", session, action)
    send.assert_awaited_once()
    w.finish(None)
    assert w.phase == "finished"
    await w.step("user", session, "done")
    assert w.phase == "idle"


async def test_cancel_and_expired_confirmation(wizard):
    w = wizard
    old = w.session
    await w.step("user", old, "prepare")
    w.until -= 700
    await w.step("user", old, "start")
    assert w.phase == "place"
    await w.step("user", old, "cancel")
    w.open("user")
    with pytest.raises(ValueError):
        await w.step("user", old, "prepare")
    w.button.coordinator.device.calibrate_co2_sensor.assert_not_awaited()


async def test_lost_ack_and_restart(wizard):
    w = wizard
    send = w.button.coordinator.device.calibrate_co2_sensor

    async def lost_ack():
        w.button.coordinator.device.calibration_write_attempted = True
        raise TimeoutError

    send.side_effect = lost_ack
    await w.step("user", w.session, "prepare")
    w.until -= 61
    await w.step("user", w.session, "start")
    assert w.phase == "uncertain"
    resumed = cal.Calibration(w.button)
    resumed.restore({"calibration_phase": "uncertain", "calibration_until": w.until})
    assert resumed.phase == "uncertain" and resumed.until == w.until
    resumed.finish(None)
    assert resumed.phase == "unconfirmed"
    send.assert_awaited_once()


async def test_unreachable_or_busy(wizard):
    w = wizard
    await w.step("user", w.session, "prepare")
    w.until -= 61
    async with w.button.coordinator.settings.lock:
        with pytest.raises(ValueError, match="45 seconds"):
            await w.step("user", w.session, "start")
    cal.bluetooth.async_ble_device_from_address.return_value = None
    with pytest.raises(ValueError, match="Bluetooth"):
        await w.step("user", w.session, "start")
    w.button.coordinator.device.calibrate_co2_sensor.assert_not_awaited()


async def test_real_ha_websocket_press_and_permissions(mock_meter_pro_co2_coordinator):
    """Use HA's real message schemas, dispatch and button press action."""
    import json

    from homeassistant.core import Context

    from custom_components.switchbot_enhanced.button import (
        SwitchBotMeterProCO2CalibrateButton,
    )

    btn = SwitchBotMeterProCO2CalibrateButton(mock_meter_pro_co2_coordinator)
    btn.entity_id = "button.test_meter"
    btn.hass = hass = MagicMock()
    hass.data = {
        cal.STRINGS: cal._wizard_assets()[2],
        cal.CLIENTS: {},
        cal.BUTTONS: {btn.entity_id: btn.wizard},
    }
    hass.async_create_background_task.side_effect = lambda coro, *a, **k: (
        asyncio.create_task(coro)
    )
    cal.ws.async_register_command(hass, cal.subscribe)
    cal.ws.async_register_command(hass, cal.advance)
    user = MagicMock()
    user.id = "test"
    user.permissions.check_entity.return_value = True
    messages = []
    conn = cal.ws.ActiveConnection(MagicMock(), hass, messages.append, user, None, None)
    conn.async_handle({"type": "switchbot_enhanced/subscribe", "id": 1})
    assert json.loads(messages[-1])["success"]
    btn.async_write_ha_state = MagicMock()
    btn.async_set_context(Context(user_id=user.id))
    await btn._async_press_action()
    event = json.loads(messages[-1])["event"]
    assert event["phase"] == "place"
    payload = {
        "type": "switchbot_enhanced/calibration",
        "session": event["session"],
        "entity_id": btn.entity_id,
        "action": "prepare",
    }
    conn.async_handle({**payload, "id": 2})
    await asyncio.sleep(0)
    assert json.loads(messages[-1])["result"]["phase"] == "waiting"
    from unittest.mock import patch

    with patch.object(
        cal.bluetooth,
        "async_last_service_info",
        return_value=MagicMock(rssi=-77, time=cal.time.monotonic() - 3),
    ):
        conn.async_handle({**payload, "id": 3, "action": "signal"})
        await asyncio.sleep(0)
        assert json.loads(messages[-1])["result"] == {"rssi": -77, "age": 3}
    user.permissions.check_entity.return_value = False
    conn.async_handle({**payload, "id": 4, "action": "start"})
    await asyncio.sleep(0)
    assert json.loads(messages[-1])["error"]["code"] == "not_allowed"
    btn.coordinator.device.calibrate_co2_sensor.assert_not_awaited()
    conn.subscriptions[1]()
    assert not hass.data[cal.CLIENTS]


async def test_failed_connection_allows_retry(wizard):
    w = wizard
    await w.step("user", w.session, "prepare")
    w.until -= 61
    w.button.coordinator.device.calibrate_co2_sensor.side_effect = TimeoutError
    with pytest.raises(ValueError, match="No command sent"):
        await w.step("user", w.session, "start")
    assert w.phase == "waiting"
    assert not w.button.coordinator.device.calibration_active
    assert w.cancel_timer is None


def test_signal_is_passive_and_reports_age(monkeypatch):
    button = MagicMock()
    lookup = MagicMock(return_value=None)
    monkeypatch.setattr(cal.bluetooth, "async_last_service_info", lookup)
    assert cal.signal_info(button) == {}
    lookup.return_value = MagicMock(rssi=-77, time=cal.time.monotonic() - 13)
    assert cal.signal_info(button) == {"rssi": -77, "age": 13}
    button.coordinator.device.calibrate_co2_sensor.assert_not_called()


async def test_already_outside_requires_separate_start(wizard):
    w = wizard
    with pytest.raises(ValueError):
        await w.step("user", w.session, "already_outside")
    await w.step("user", w.session, "prepare")
    with pytest.raises(ValueError):
        await w.step("other", w.session, "already_outside")
    result = await w.step("user", w.session, "already_outside")
    assert result["phase"] == "waiting" and result["remaining"] == 0
    send = w.button.coordinator.device.calibrate_co2_sensor
    send.assert_not_awaited()
    await w.step("user", w.session, "start")
    with pytest.raises(ValueError):
        await w.step("user", w.session, "already_outside")
    assert w.phase == "running"
    send.assert_awaited_once()


def test_summary_permissions_and_freshness(wizard, monkeypatch):
    hass = wizard.button.hass
    conn = MagicMock()
    conn.user.permissions.check_entity.return_value = True
    registry = MagicMock()
    monkeypatch.setattr(cal.er, "async_get", lambda h: registry)
    registry.async_get_entity_id.side_effect = lambda _, domain, uid: (
        "sensor.renamed" if domain == cal.DOMAIN else "sensor.outside"
    )
    hass.config.components = {"outdoor_environment"}
    hass.config_entries.async_entries.return_value = [MagicMock(entry_id="home")]
    wizard.button.coordinator.config_entry.options = {
        cal.CONF_OUTDOOR_CO2: "sensor.outside"
    }
    state = MagicMock(state="548", attributes={"unit_of_measurement": "ppm"})
    estimate = MagicMock(state="556.2", attributes={"unit_of_measurement": "ppm"})
    hass.states.get.side_effect = {
        "sensor.renamed": state,
        "sensor.outside": estimate,
    }.get
    for phase in ("place", "waiting", "sending", "running", "uncertain"):
        assert wizard.summary({"phase": phase}, conn) == {"phase": phase}
    hass.states.get.assert_not_called()
    wizard.finished_at = 100
    state.last_changed.timestamp.return_value = 95
    result = wizard.summary({"phase": "finished"}, conn)
    assert result["meter_ppm"] is None and result["outdoor_ppm"] == 556
    state.last_changed.timestamp.return_value = 102
    estimate.state = "unavailable"
    result = wizard.summary({"phase": "unconfirmed"}, conn)
    assert result["meter_ppm"] == 548 and result["outdoor_ppm"] is None
    conn.user.permissions.check_entity.return_value = False
    estimate.state = "556"
    result = wizard.summary({"phase": "finished"}, conn)
    assert result["meter_ppm"] is None and result["outdoor_ppm"] is None


@pytest.mark.parametrize("written", [False, True])
async def test_interrupted_start_preserves_uncertainty(wizard, written):
    w = wizard
    device = w.button.coordinator.device

    async def interrupt():
        device.calibration_write_attempted = written
        raise asyncio.CancelledError

    device.calibrate_co2_sensor.side_effect = interrupt
    await w.step("user", w.session, "prepare")
    w.until -= 61
    with pytest.raises(asyncio.CancelledError):
        await w.step("user", w.session, "start")
    assert w.phase == ("uncertain" if written else "waiting")
    assert device.calibration_active is written
    assert not w.button.coordinator.settings.lock.locked()
    device.disconnect_if_idle.assert_awaited_once()
    assert w.button.async_write_ha_state.call_count >= 3


async def test_stale_advertisement_and_reposition(wizard, monkeypatch):
    monkeypatch.setattr(cal, "recently_seen", lambda _: False)
    w = wizard
    await w.step("user", w.session, "prepare")
    w.until -= 61
    with pytest.raises(cal.ConnectionProblem) as exc:
        await w.step("user", w.session, "start")
    assert exc.value.code == "out_of_range"
    await w.step("user", w.session, "reposition")
    assert w.phase == "place"
    w.button.coordinator.device.calibrate_co2_sensor.assert_not_awaited()


def test_session_and_source_filtering(wizard):
    w = wizard
    clients = w.button.hass.data[cal.CLIENTS]
    source, other = MagicMock(), MagicMock()
    clients[source, 11] = ("user", "en")
    clients[other, 12] = ("other", "en")
    token = cal.ws.current_connection.set(source)
    try:
        w.open("user")
    finally:
        cal.ws.current_connection.reset(token)
    source.send_event.assert_called_once()
    other.send_event.assert_not_called()
    original = w.session
    w.open("other")
    assert w.owner == "user" and w.session == original
    assert other.send_event.call_args.args[1]["phase"] == "in_use"
    assert "session" not in other.send_event.call_args.args[1]


def test_restore_and_close(wizard):
    w = wizard
    w.restore({"calibration_phase": "running"})
    assert w.phase == "uncertain"
    cancel = w.cancel_timer
    w.close()
    cancel.assert_called_once()
    assert w.cancel_timer is None
    assert not w.button.coordinator.device.calibration_active
    w.restore(
        {"calibration_phase": "running", "calibration_until": cal.time.time() - 1}
    )
    assert cal.async_call_later.call_args.args[1] == 0
    w.finish(None)
    assert w.phase == "finished"


async def test_stale_connectable_cache_is_rejected(monkeypatch):
    from custom_components.switchbot_enhanced.settings_poll import recently_seen

    monkeypatch.setattr(
        cal.bluetooth,
        "async_last_service_info",
        MagicMock(return_value=MagicMock(time=cal.time.monotonic() - 120)),
    )
    assert not recently_seen(MagicMock())


async def test_command_during_calibration_is_reported_as_ha_error():
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.switchbot_enhanced._ble import SwitchbotOperationError
    from custom_components.switchbot_enhanced.entity import exception_handler

    @exception_handler
    async def command(entity):
        raise SwitchbotOperationError("Wait for CO2 calibration to finish.")

    with pytest.raises(HomeAssistantError) as exc:
        await command(MagicMock())
    assert exc.value.translation_key == "operation_error"


async def test_wizard_assets_registered_once(monkeypatch):
    from homeassistant.components import frontend

    hass = MagicMock()
    hass.data = {}
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
    hass.http.async_register_static_paths = AsyncMock()
    monkeypatch.setattr(frontend, "add_extra_js_url", MagicMock())
    monkeypatch.setattr(cal.ws, "async_register_command", MagicMock())
    await asyncio.gather(cal.setup_wizard(hass), cal.setup_wizard(hass))
    hass.http.async_register_static_paths.assert_awaited_once()
    frontend.add_extra_js_url.assert_called_once()
    assert cal._strings(hass, "xx")["start"] == "Start calibration"
    assert cal.ws.async_register_command.call_count == 2


def test_schema_fallback_after_ha_import():
    import subprocess
    import sys

    code = """
import sys, importlib
from custom_components.switchbot_enhanced import calibration
import voluptuous
sys.modules['probatio'] = None
importlib.reload(calibration)
assert calibration.vol is voluptuous
"""
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize(
    "model,expected", [("meter_pro_co2", True), ("meter_pro", False)]
)
async def test_optional_comparison_sensor_options(model, expected):
    from custom_components.switchbot_enhanced.config_flow import (
        CONF_SENSOR_TYPE,
        SwitchbotOptionsFlowHandler,
    )

    flow = MagicMock()
    flow.config_entry.data = {CONF_SENSOR_TYPE: model}
    flow.config_entry.options = {}
    await SwitchbotOptionsFlowHandler.async_step_init(flow)
    schema = flow.async_show_form.call_args.kwargs["data_schema"]
    assert (cal.CONF_OUTDOOR_CO2 in schema.schema) is expected
    assert cal.CONF_OUTDOOR_CO2 not in schema({})
    if expected:
        value = {cal.CONF_OUTDOOR_CO2: "sensor.outdoor"}
        assert schema(value)[cal.CONF_OUTDOOR_CO2] == "sensor.outdoor"


@pytest.mark.parametrize("provider", ["outdoor_environment", "open_meteo_air_quality"])
def test_auto_estimate_only_from_installed_provider(provider, monkeypatch):
    hass, conn, registry = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(cal.er, "async_get", lambda h: registry)
    hass.config.components = set()
    assert cal.outdoor_ppm(hass, conn, "sensor.outside") is None
    hass.states.get.assert_not_called()
    hass.config.components.add(provider)
    entries = [MagicMock(entry_id="home")]
    hass.config_entries.async_entries.return_value = entries
    registry.async_get_entity_id.side_effect = lambda _, domain, uid: {
        "home_carbon_dioxide": "sensor.renamed",
        "away_carbon_dioxide": "sensor.away",
    }.get(uid)
    state = MagicMock(state="428", attributes={"unit_of_measurement": "ppm"})
    hass.states.get.return_value = state
    assert cal.outdoor_ppm(hass, conn, None) == 428
    entries.append(MagicMock(entry_id="away"))
    assert cal.outdoor_ppm(hass, conn, None) is None
    hass.states.get.side_effect = {"sensor.renamed": state}.get
    assert cal.outdoor_ppm(hass, conn, None) is None
    assert cal.outdoor_ppm(hass, conn, "sensor.renamed") == 428
    state.attributes["unit_of_measurement"] = "ppb"
    assert cal.outdoor_ppm(hass, conn, "sensor.renamed") is None


async def test_preparation_defers_polls_until_cancel_or_expiry(wizard):
    preparing = wizard.button.coordinator.settings.preparing
    assert preparing()
    await wizard.step("user", wizard.session, "prepare")
    assert preparing()
    wizard.opened_at = wizard.until = 1
    assert not preparing()
    await wizard.step("user", wizard.session, "cancel")
    assert not preparing()
    wizard.close()
    assert wizard.button.coordinator.settings.preparing is None
