"""Guided CO₂ calibration. Only an explicit confirmation may send the BLE command."""

import asyncio
import hashlib
import json
import logging
import math
import time
from pathlib import Path
from uuid import uuid4

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import (
    bluetooth,
    persistent_notification,
)
from homeassistant.components import websocket_api as ws
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from .const import CONF_OUTDOOR_CO2, DOMAIN
from .settings_poll import recently_seen, release_link

_LOGGER = logging.getLogger(__name__)
SETUP_LOCK = f"{DOMAIN}.wizard_setup"
STRINGS = f"{DOMAIN}.wizard_strings"
BUTTONS = "switchbot_enhanced.calibration_buttons"
CLIENTS = "switchbot_enhanced.calibration_clients"
CONNECT_TIMEOUT = 45
WAIT = 60
DURATION = 300
ACTIVE = ("sending", "running", "uncertain")


def _strings(hass, language=None):
    catalogs = hass.data[STRINGS]
    language = language or hass.config.language
    return (
        catalogs["en"]
        | catalogs.get(language.split("-")[0], {})
        | catalogs.get(language, {})
    )


def _wizard_assets():
    directory = Path(__file__).parent
    script = directory / "calibration.js"
    revision = hashlib.sha256(script.read_bytes()).hexdigest()[:12]
    strings = {
        file.stem: json.loads(file.read_text(encoding="utf-8"))
        for file in (directory / "wizard_strings").glob("*.json")
    }
    return str(script), f"/{DOMAIN}/calibration-{revision}.js", strings


async def setup_wizard(hass):
    """Register once when the first CO₂ meter loads, including parallel setups."""
    from homeassistant.components import frontend

    async with hass.data.setdefault(SETUP_LOCK, asyncio.Lock()):
        if BUTTONS in hass.data:
            return
        script, url, strings = await hass.async_add_executor_job(_wizard_assets)
        await hass.http.async_register_static_paths(
            [StaticPathConfig(url, script, False)]
        )
        hass.data[STRINGS] = strings
        hass.data[BUTTONS] = {}
        hass.data[CLIENTS] = {}
        ws.async_register_command(hass, subscribe)
        ws.async_register_command(hass, advance)
        frontend.add_extra_js_url(hass, url)


@callback
@ws.websocket_command(
    {
        vol.Required("type"): "switchbot_enhanced/subscribe",
        vol.Optional("language"): str,
    }
)
def subscribe(hass, connection, msg):
    clients = hass.data[CLIENTS]
    key = (connection, msg["id"])
    clients[key] = (connection.user.id, msg.get("language"))
    connection.subscriptions[msg["id"]] = lambda: clients.pop(key, None)
    connection.send_result(msg["id"])


class ConnectionProblem(ValueError):
    """A recoverable error before any calibration write."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def outdoor_ppm(hass, connection, preferred):
    """Use only a registered Open-Meteo CO₂ entity from a loaded integration."""
    candidates = []
    for domain in ("outdoor_environment", "open_meteo_air_quality"):
        if domain not in hass.config.components:
            continue
        for entry in hass.config_entries.async_entries(
            domain, include_ignore=False, include_disabled=False
        ):
            entity_id = er.async_get(hass).async_get_entity_id(
                "sensor", domain, f"{entry.entry_id}_carbon_dioxide"
            )
            if not entity_id or (preferred and preferred != entity_id):
                continue
            candidates.append(entity_id)
    if len(candidates) != 1:
        return None
    return readable_ppm(hass, connection, candidates[0])


def readable_ppm(hass, connection, entity_id, after=None):
    if not entity_id or not connection.user.permissions.check_entity(
        entity_id, POLICY_READ
    ):
        return None
    state = hass.states.get(entity_id)
    if not state or state.attributes.get("unit_of_measurement") != "ppm":
        return None
    # A repeated advertisement can contain a measurement from before calibration.
    if after is not None and state.last_changed.timestamp() <= after:
        return None
    try:
        value = float(state.state)
    except ValueError, TypeError:
        return None
    return round(value) if math.isfinite(value) and value > 0 else None


def allowed(connection, entity_id):
    return all(
        connection.user.permissions.check_entity(entity_id, policy)
        for policy in (POLICY_READ, POLICY_CONTROL)
    )


@ws.websocket_command(
    {
        vol.Required("type"): "switchbot_enhanced/calibration",
        vol.Required("entity_id"): str,
        vol.Required("session"): str,
        vol.Required("action"): vol.In(
            [
                "prepare",
                "reposition",
                "already_outside",
                "start",
                "status",
                "cancel",
                "done",
                "signal",
            ]
        ),
    }
)
@ws.async_response
async def advance(hass, connection, msg):
    wizard = hass.data[BUTTONS].get(msg["entity_id"])
    if not wizard or not allowed(connection, msg["entity_id"]):
        connection.send_error(
            msg["id"], "not_allowed", "Meter unavailable or access denied."
        )
        return
    if msg["action"] == "signal":
        connection.send_result(msg["id"], signal_info(wizard.button))
        return
    try:
        result = await wizard.step(connection.user.id, msg["session"], msg["action"])
    except ConnectionProblem as err:
        connection.send_error(msg["id"], err.code, str(err))
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_step", str(err))
    else:
        connection.send_result(msg["id"], wizard.summary(result, connection))


def signal_info(button):
    """Report the connectable scanner's last advertisement without opening a link."""
    info = bluetooth.async_last_service_info(
        button.hass, button.coordinator.ble_device.address, connectable=True
    )
    if info is None:
        return {}
    return {"rssi": info.rssi, "age": max(0, int(time.monotonic() - info.time))}


class Calibration:
    def __init__(self, button):
        self.button = button
        button.coordinator.settings.preparing = self.preparing
        self.phase = "idle"
        self.until = 0
        self.finished_at = None
        self.session = ""
        self.owner = None
        self.opened_at = 0
        self.cancel_timer = None

    def preparing(self):
        """Defer background GATT reads until confirmation, cancel or expiry."""
        return self.phase in ("place", "waiting") and time.time() <= max(
            self.opened_at, self.until
        ) + 600

    @property
    def notice(self):
        return f"switchbot_calibration_{self.button.unique_id}"

    def notify(self, key):
        strings = _strings(self.button.hass)
        persistent_notification.async_create(
            self.button.hass,
            strings[key],
            strings["noticeTitle"],
            self.notice,
        )

    def snapshot(self):
        return {
            "entity_id": self.button.entity_id,
            "session": self.session,
            "name": self.button.coordinator.device_name,
            "phase": self.phase,
            "remaining": max(0, self.until - time.time()),
        }

    def open(self, user_id):
        """A press opens or resumes the dialog, even if the command is in flight."""
        hass = self.button.hass
        source = ws.current_connection.get()
        clients = [
            (conn, key, language)
            for (conn, key), (uid, language) in hass.data[CLIENTS].items()
            if uid == user_id and allowed(conn, self.button.entity_id)
        ]
        if source is not None:
            clients = [
                (conn, key, lang) for conn, key, lang in clients if conn is source
            ]
        if not clients:
            if self.phase not in ACTIVE:
                self.notify("noticeOpen" if user_id else "noticeManual")
            return
        preparing = self.phase in ("place", "waiting")
        expired = time.time() > max(self.opened_at, self.until) + 600
        if preparing and not expired and self.owner != user_id:
            for conn, key, lang in clients:
                conn.send_event(
                    key,
                    {
                        "name": self.button.coordinator.device_name,
                        "phase": "in_use",
                        "strings": _strings(hass, lang),
                    },
                )
            return
        if self.phase == "idle" or (preparing and expired):
            self.opened_at = time.time()
            self.phase, self.until = "place", 0
            self.session = uuid4().hex
            self.owner = user_id
        for conn, key, lang in clients:
            conn.send_event(
                key,
                {
                    **self.summary(self.snapshot(), conn),
                    "strings": _strings(hass, lang),
                },
            )

    def summary(self, payload, connection):
        """Read optional comparisons only after the timer, for this viewer."""
        if payload["phase"] not in ("finished", "unconfirmed"):
            return payload
        hass = self.button.hass
        sensor = None
        try:
            sensor = er.async_get(hass).async_get_entity_id(
                "sensor", DOMAIN, f"{self.button.coordinator.base_unique_id}-co2"
            )
            if self.finished_at is not None:
                payload["meter_ppm"] = readable_ppm(
                    hass, connection, sensor, self.finished_at
                )
        except Exception:
            _LOGGER.debug("Meter reading unavailable", exc_info=True)
        try:
            reference = self.button.coordinator.config_entry.options.get(
                CONF_OUTDOOR_CO2
            )
            payload["outdoor_ppm"] = outdoor_ppm(hass, connection, reference)
        except Exception:
            _LOGGER.debug("Outdoor estimate unavailable", exc_info=True)
        return payload

    async def step(self, user_id, session, action):
        if not self.session or session != self.session:
            raise ValueError("This wizard expired. Open it again from the meter.")
        if action == "status":
            return self.snapshot()
        if self.phase in ACTIVE:
            raise ValueError(
                "A calibration may already be running. Reopen the wizard to check it."
            )
        if self.owner != user_id and self.phase not in ("finished", "unconfirmed"):
            raise ValueError("Open the wizard again to continue.")
        if action == "reposition" and self.phase == "waiting":
            self.phase, self.until = "place", 0
        elif action == "prepare" and self.phase == "place":
            self.phase, self.until = "waiting", time.time() + WAIT
        elif (
            action == "already_outside"
            and self.phase == "waiting"
            and time.time() <= self.until + 2
        ):
            # Acknowledge preparation only. Starting still requires a separate action.
            self.until = min(self.until, time.time())
        elif action == "cancel" or (
            action == "done" and self.phase in ("finished", "unconfirmed")
        ):
            self.phase, self.until, self.session = "idle", 0, ""
            persistent_notification.async_dismiss(self.button.hass, self.notice)
        elif action == "start" and self.phase == "waiting":
            if time.time() < self.until:
                raise ConnectionProblem(
                    "too_early", "Wait for the full minute outdoors."
                )
            if time.time() > self.until + 600:
                self.phase, self.until = "place", 0
            else:
                await self.start()
        else:
            raise ValueError("Reopen the wizard to check the current step.")
        self.button.async_write_ha_state()
        return self.snapshot()

    async def start(self):
        button = self.button
        settings = button.coordinator.settings
        device = bluetooth.async_ble_device_from_address(
            button.hass, button.coordinator.ble_device.address, connectable=True
        )
        if device is None or not recently_seen(button.coordinator):
            raise ConnectionProblem(
                "out_of_range",
                "No Bluetooth connection. Check the adapter range. If you move the meter, cancel and repeat the outdoor minute.",
            )
        if settings.lock.locked():
            raise ConnectionProblem(
                "meter_busy",
                "Home Assistant is using Bluetooth. Wait up to 45 seconds and try again.",
            )
        # Set the guard before the first await. Never retry a lost acknowledgement.
        prepared_at = self.until
        self.phase = "sending"
        self.until = time.time() + DURATION + CONNECT_TIMEOUT
        meter = button.coordinator.device
        meter.calibration_write_attempted = False
        meter.calibration_active = True
        button.async_write_ha_state()
        try:
            async with settings.lock, asyncio.timeout(CONNECT_TIMEOUT):
                button.coordinator.device._device = device
                await button.coordinator.device.calibrate_co2_sensor()
        except (Exception, asyncio.CancelledError) as err:
            if not meter.calibration_write_attempted:
                meter.calibration_active = False
                self.phase, self.until = "waiting", prepared_at
                button.async_write_ha_state()
                if isinstance(err, asyncio.CancelledError):
                    raise
                _LOGGER.debug(
                    "Calibration connection failed before write", exc_info=True
                )
                raise ConnectionProblem(
                    "connect_failed",
                    "Could not connect. No command sent. Close the SwitchBot app. "
                    "If you move the meter closer outdoors, cancel and repeat the outdoor minute.",
                ) from err
            self.phase = "uncertain"
            _LOGGER.warning(
                "Calibration acknowledgement unavailable (%s)", type(err).__name__
            )
            if isinstance(err, asyncio.CancelledError):
                raise
        else:
            self.phase = "running"
        finally:
            if self.phase in ("running", "uncertain"):
                self.until = time.time() + DURATION
                self.schedule()
                button.async_write_ha_state()
                self.notify(
                    "noticeStarted" if self.phase == "running" else "noticeUncertain"
                )
            await release_link(meter)

    def schedule(self):
        self.button.coordinator.device.calibration_active = True
        self.cancel_timer = async_call_later(
            self.button.hass, max(0, self.until - time.time()), self.finish
        )

    @callback
    def finish(self, _now):
        self.cancel_timer = None
        self.button.coordinator.device.calibration_active = False
        self.finished_at = time.time()
        self.phase = "finished" if self.phase == "running" else "unconfirmed"
        self.until = 0
        self.button.async_write_ha_state()
        self.notify(
            "noticeFinished" if self.phase == "finished" else "noticeUnconfirmed"
        )

    def restore(self, attributes):
        phase = attributes.get("calibration_phase")
        if phase in ACTIVE:
            self.phase = "running" if phase == "running" else "uncertain"
            until = attributes.get("calibration_until")
            if not isinstance(until, (int, float)) or not math.isfinite(until):
                self.phase = "uncertain"
                until = time.time() + DURATION
            self.until = until
            self.session = uuid4().hex
            self.schedule()

    def close(self):
        self.button.coordinator.settings.preparing = None
        if self.cancel_timer:
            self.cancel_timer()
            self.cancel_timer = None
        self.button.coordinator.device.calibration_active = False
