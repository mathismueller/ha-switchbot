# Fork maintenance: tracking upstream

This integration (`switchbot_enhanced`) is a fork of Home Assistant core's
`switchbot` integration, slimmed to Meter Pro / Meter Pro CO2. The BLE
transport comes from Home Assistant’s built-in SwitchBot integration.
The local Meter Pro commands come from the `feature/meter-pro-co2` branch of
`mathismueller/pySwitchbot` (itself branched from `sblibs/pySwitchbot`).
Upstream moves on both sides, so this file records where we stand and how
to pull upstream work in.

## Last synced state

| Upstream | State |
| --- | --- |
| `homeassistant/core` `switchbot/` component | Reviewed through `12f6a28` (2026-11-05). Ported: `None`-returning config entry methods, dropped `_set_confirm_only`. Already aligned: `connectivity`, `categories`, deferred-first-read polling, non-blocking migration, `ConfigType` import source, typed config entries. |
| `sblibs/pySwitchbot` | Home Assistant supplies the transport. Meter-specific code and tests were adapted from [mathismueller/pySwitchbot at 87e9d51](https://github.com/mathismueller/pySwitchbot/tree/87e9d5157a4c7b097cbf465aae81ed8fe490dc55) under the MIT license in `_ble/LICENSE`. |

## Intentional divergences (do not "port back")

- Domain renamed `switchbot` → `switchbot_enhanced` (side-by-side with core).
- Only `METER_PRO` / `METER_PRO_CO2` supported; all other platforms, entity
  branches, services (`add_password`), translations, and icons removed.
- `async_migrate_entry` handles only `hygrometer_co2` → `METER_PRO_CO2`
  and never consults BLE (never blocks setup).
- `documentation` / `issue_tracker` point here, not at core docs.

Consequence for triage: upstream commits touching deleted files
(`climate.py`, `cover.py`, `lock.py`, …) or non-meter devices are
**auto-skip**. Only commits touching the shared core files below need
review: `__init__.py`, `config_flow.py`, `coordinator.py`, `entity.py`,
`manifest.json`, `sensor.py`, `binary_sensor.py`, `button.py`, `number.py`,
`select.py`, `switch.py`, `services.py`, `translations/en.json`.

## Sync SOP

Repeat for each side. The weekly `upstream-watch` workflow posts the
candidate lists into the tracking issue automatically; the steps below are
for acting on them.

### A. HA core component

```bash
# 1. List what's new since the last review (replace SHA with the newest
#    commit from the previous round):
gh api "repos/home-assistant/core/commits?path=homeassistant/components/switchbot&per_page=30" \
  -q '.[] | .sha[0:7] + " " + .commit.author.date + " " + (.commit.message | split("\n")[0])'
# 2. For anything touching a shared file, read the diff:
gh api repos/home-assistant/core/commits/<FULL_SHA> \
  --jq '.files[] | select(.filename | test("switchbot/(__init__|config_flow|coordinator|entity|manifest|sensor|binary_sensor|button|number|select|switch|services)")) | "#### " + .filename + "\n" + .patch'
# 3. Port by hand (cherry-pick does not apply: domain and scope differ),
#    run hassfest + HACS validation, note the new HEAD SHA here.
```

### B. Meter Pro protocol

Review changes to the fork’s Meter Pro commands and parser against `custom_components/switchbot_enhanced/_ble/`. Keep the connection guard and notification cleanup when porting protocol changes. Core and Enhanced share the installed PySwitchbot package, so avoid modifying shared parser results or replacing its classes.

Run `python -m pytest -q` in a Home Assistant development environment with its SwitchBot and Bluetooth requirements, pytest and pytest-asyncio. Install Playwright and its Chromium browser to include the wizard tests. Test both import orders and the oldest supported Home Assistant release when updating the transport.

The dialog loads when the first CO₂ entry starts. Its script URL uses a content hash. Add translations in `wizard_strings/<language>.json` alongside the English catalog. Translations are rendered as text.

## The long-term fix

If the Meter Pro enhancements ever land in core + upstream pySwitchbot,
this fork can be retired. Until then, keep the divergence small: prefer
additive changes in our files over restructuring shared logic, so future
upstream diffs still read cleanly.
