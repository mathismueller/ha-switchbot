"""Reproduce the two integration load orders in fresh Python processes."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("core_first", [True, False])
def test_load_order(core_first):
    core = "import homeassistant.components.switchbot as core\nimport switchbot\n"
    enhanced = """from custom_components.switchbot_enhanced import (
    _ble, binary_sensor, button, config_flow, diagnostics, number, select, sensor, switch
)
"""
    check = """
assert select.MeterProWeatherIcon is _ble.MeterProWeatherIcon
assert button.switchbot is _ble
assert _ble.SwitchbotMeterProCO2 is not switchbot.SwitchbotMeterProCO2
assert callable(_ble.SwitchbotMeterProCO2.calibrate_co2_sensor)
assert core.switchbot is switchbot
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            (core + enhanced if core_first else enhanced + core) + check,
        ],
        check=True,
    )
