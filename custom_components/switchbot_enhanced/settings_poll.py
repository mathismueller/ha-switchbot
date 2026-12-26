"""One bounded GATT settings refresh per meter, independent of advertisements."""

import asyncio
import logging
from datetime import datetime
from time import monotonic

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started

from ._ble import SwitchbotOperationError

_LOGGER = logging.getLogger(__name__)
REFRESH_SECONDS = 900
RETRY_SECONDS = 120
BATCH_TIMEOUT = 40
READ_TIMEOUT = 20
MAX_AD_AGE = 60
CHECK_SECONDS = 15
DISCONNECT_TIMEOUT = 5


def recently_seen(coord):
    """Require a recent connectable advertisement before starting a BLE operation."""
    info = bluetooth.async_last_service_info(
        coord.hass, coord.ble_device.address, connectable=True
    )
    return info is not None and monotonic() - info.time <= MAX_AD_AGE


async def release_link(device):
    """Bound cleanup separately, even after the batch timeout has expired."""
    try:
        async with asyncio.timeout(DISCONNECT_TIMEOUT):
            await device.disconnect_if_idle()
    except TimeoutError, BleakError, OSError:
        _LOGGER.debug("Could not release the meter link", exc_info=True)


class SettingsPoller:
    """Keep slow settings queries off the entity platform polling loops."""

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.readers = {}
        self.history = None
        self.preparing = None
        self._settings_due = 0.0
        self.lock = asyncio.Lock()
        self._stop = None
        self._closed = False

    @callback
    def start(self) -> None:
        self.coordinator.config_entry.async_on_unload(self.close)
        self.coordinator.config_entry.async_on_unload(
            async_at_started(self.coordinator.hass, self._schedule_first)
        )

    @callback
    def _schedule_first(self, hass: HomeAssistant) -> None:
        self._stop = async_call_later(hass, 3, self._run)

    @callback
    def on_reconnect(self):
        """Bring the next scheduled download forward after a Bluetooth gap."""
        if self.history and self._stop and not self._closed:
            self._stop()
            self._schedule_first(self.coordinator.hass)

    @callback
    def close(self) -> None:
        self._closed = True
        if self._stop:
            self._stop()

    @callback
    def _run(self, now: datetime) -> None:
        self._stop = None
        if not self._closed:
            self.coordinator.config_entry.async_create_background_task(
                self.coordinator.hass, self._refresh(), "SwitchBot settings"
            )

    async def _refresh(self) -> None:
        delay = RETRY_SECONDS
        try:
            if not self.readers and self.history is None:
                delay = REFRESH_SECONDS
                return
            coord = self.coordinator
            if not recently_seen(coord):
                # A cached BLEDevice can outlive the radio link. Only check
                # HA's cache until the adapter hears the meter again.
                delay = CHECK_SECONDS
                return
            if await self.read() and not (self.history and self.history.pending):
                delay = REFRESH_SECONDS
        finally:
            if not self._closed:
                self._stop = async_call_later(self.coordinator.hass, delay, self._run)

    async def read(self, only=None) -> bool:
        """Serialize reads and retry later if the radio is busy or unreachable."""
        if (
            self._closed
            or self.coordinator.device.calibration_active
            or (only is None and self.preparing and self.preparing())
            or self.lock.locked()
        ):
            return False
        coord = self.coordinator
        device = bluetooth.async_ble_device_from_address(
            coord.hass, coord.ble_device.address, connectable=True
        )
        if not device:
            return False
        coord.device._device = device
        cache = {}
        try:
            async with self.lock, asyncio.timeout(BATCH_TIMEOUT):
                try:
                    catch_up = (
                        only is None
                        and self.history
                        and self.history.pending
                        and monotonic() < self._settings_due
                    )
                    entities = [only] if only is not None else list(self.readers)
                    for entity in [] if catch_up else entities:
                        if self._closed or entity not in self.readers:
                            continue
                        try:
                            async with asyncio.timeout(READ_TIMEOUT):
                                await entity.async_read_settings(cache)
                        except SwitchbotOperationError:
                            # Some firmware versions lack individual settings.
                            _LOGGER.debug(
                                "Unsupported setting %s",
                                entity.entity_id,
                                exc_info=True,
                            )
                            continue
                        if only is None and entity in self.readers:
                            entity.async_write_ha_state()
                    if only is None and not catch_up:
                        self._settings_due = monotonic() + REFRESH_SECONDS
                    if only is None and self.history and not self._closed:
                        if self.preparing and self.preparing():
                            return False
                        try:
                            await self.history.sync(coord.device)
                        except SwitchbotOperationError, ValueError:
                            _LOGGER.debug("Meter history unavailable", exc_info=True)
                        except Exception:
                            _LOGGER.debug("History sync interrupted", exc_info=True)
                            return False
                finally:
                    await release_link(coord.device)
        except TimeoutError, BleakError, OSError:
            _LOGGER.debug("Meter settings refresh interrupted", exc_info=True)
            return False
        return True
