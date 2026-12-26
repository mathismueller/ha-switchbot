"""Use Home Assistant's PySwitchbot transport without replacing its Meter Pro classes."""

from dataclasses import replace

from switchbot import (
    Switchbot,
    SwitchbotAccountConnectionError,
    SwitchBotAdvertisement,
    SwitchbotApiError,
    SwitchbotAuthenticationError,
    SwitchbotDevice,
    SwitchbotEncryptedDevice,
    SwitchbotModel,
    SwitchbotOperationError,
    close_stale_connections_by_address,
    fetch_cloud_devices,
)
from switchbot import parse_advertisement_data as _parse

from .meter_pro import MeterProWeatherIcon, SwitchbotMeterPro, SwitchbotMeterProCO2

__all__ = [
    "MeterProWeatherIcon",
    "SwitchBotAdvertisement",
    "Switchbot",
    "SwitchbotAccountConnectionError",
    "SwitchbotApiError",
    "SwitchbotAuthenticationError",
    "SwitchbotDevice",
    "SwitchbotEncryptedDevice",
    "SwitchbotMeterPro",
    "SwitchbotMeterProCO2",
    "SwitchbotModel",
    "SwitchbotOperationError",
    "close_stale_connections_by_address",
    "fetch_cloud_devices",
    "parse_advertisement_data",
]


def parse_advertisement_data(device, advertisement_data, model=None):
    """Add Meter Pro CO₂ power information without mutating the shared parser cache."""
    adv = _parse(device, advertisement_data, model)
    if not adv or adv.data.get("modelName") != SwitchbotModel.METER_PRO_CO2:
        return adv
    raw = advertisement_data.manufacturer_data.get(2409, b"")
    values = adv.data["data"].copy()
    if len(raw) >= 15:
        values["power_type_c"] = bool(raw[7] & 0x80)
        if values.get("battery") is None:
            values["battery"] = raw[7] & 0x7F
    return replace(adv, data={**adv.data, "data": values})
