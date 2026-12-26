"""Optional Chromium smoke tests with a simulated Home Assistant connection."""

import json
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
MODULE = (
    Path(__file__).parents[1] / "custom_components/switchbot_enhanced/calibration.js"
)


@pytest.mark.parametrize(("width", "height"), [(360, 640), (1100, 780)])
def test_dialog(width, height):
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_default_timeout(4000)
        page.clock.install()
        page.set_content("<home-assistant></home-assistant>")
        page.evaluate("""() => {
            window.calls = [];
            const meter = {entity_id:"button.meter",session:"test",name:"Living room"};
            document.querySelector("home-assistant").hass = {
              connection: {subscribeMessage(f) {
                window.eventHandler = f;
                window.openWizard = (phase, remaining, outdoor_sensor) => f({strings:window.strings,...meter,phase,remaining,outdoor_sensor});
              }},
              callWS: async ({action}) => {
                if (action === "signal") return window.signal || {rssi:-77,age:3};
                calls.push(action);
                const phase = {already_outside:"waiting", prepare:"waiting", start:"running", status:"finished",
                               done:"idle", cancel:"idle"}[action];
                return {...meter, phase, remaining:action==="already_outside" ? 0 : action==="prepare" ? 60 : 300};
              }
            };
        }""")
        page.evaluate(
            "dark => document.querySelector('home-assistant').hass.themes = {darkMode:dark}",
            width == 360,
        )
        strings = json.loads((MODULE.parent / "wizard_strings/en.json").read_text())
        page.evaluate("s => window.strings = s", strings)
        page.add_script_tag(path=str(MODULE))
        page.evaluate("openWizard('place', 0)")
        line = page.locator("#signal")
        assert "Bluetooth · Weak" in line.inner_text()
        colors = set()
        for rssi, age, level in [
            (-75, 2, "weak"),
            (-74, 3, "fair"),
            (-66, 4, "fair"),
            (-65, 30, "good"),
            (-60, 31, "unknown"),
            (None, 0, "unknown"),
            (-60, 2, "good"),
        ]:
            page.evaluate("v => window.signal = v", {"rssi": rssi, "age": age})
            page.clock.fast_forward(3100)
            assert line.get_attribute("data-level") == level
            colors.add(line.evaluate("el => getComputedStyle(el).color"))
        assert len(colors) == 4
        assert "Bluetooth · Good" in line.inner_text()
        next_button = page.locator("#next")
        assert (
            next_button.bounding_box()["y"] + next_button.bounding_box()["height"]
            <= height
        )
        next_button.click()
        assert page.locator("#clock").inner_text() == "1:00"
        page.clock.fast_forward(61000)
        assert page.evaluate("calls") == ["prepare"]
        assert next_button.inner_text() == "Start calibration"
        next_button.click()
        assert page.locator("#clock").inner_text() == "5:00"
        next_button.click()
        page.evaluate("openWizard('running', 217)")
        assert page.locator("#clock").inner_text() == "3:37"
        page.clock.fast_forward(218000)
        assert page.locator("h2").inner_text() == "CO₂ calibration summary"
        next_button.click()
        assert page.evaluate("calls") == ["prepare", "start", "status", "done"]
        page.evaluate("""() => {
            window.preview = (phase, remaining, data={}) => window.eventHandler({
                strings:window.strings,entity_id:"button.meter",session:"test",name:"Living room",phase,remaining,
                outdoor_ppm:425, meter_ppm:439,...data
            });
        }""")
        for phase in ["place", "waiting", "sending", "running", "uncertain"]:
            page.evaluate("p => preview(p,42)", phase)
            assert page.locator("#estimate").is_hidden()
            assert "425 ppm" not in page.locator("dialog").inner_text()
        for phase in ["finished", "unconfirmed"]:
            page.evaluate("p => preview(p,0)", phase)
            assert "425 ppm" in page.locator("#estimate").inner_text()
            assert "439 ppm" in page.locator("#meter").inner_text()
        page.evaluate("preview('finished',0,{outdoor_ppm:null,meter_ppm:null})")
        assert page.locator("#estimate").is_hidden()
        assert "No change yet" in page.locator("#meter").inner_text()
        page.evaluate("openWizard('waiting', 42)")
        assert "Cooling down" in page.locator("h2").inner_text()
        assert next_button.inner_text() == "Skip"
        next_button.click()
        assert next_button.inner_text() == "Start calibration"
        assert page.evaluate("calls.at(-1)") == "already_outside"
        assert page.evaluate("calls.filter(c => c === 'start').length") == 1
        browser.close()
