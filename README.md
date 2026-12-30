# FranklinWH for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-blue.svg?style=for-the-badge)](https://github.com/hacs/integration)

Monitoring and control for FranklinWH home batteries: local Modbus TCP for telemetry, the cloud API for control. Unofficial; not affiliated with FranklinWH.

This is the maintained continuation of [richo/homeassistant-franklinwh](https://github.com/richo/homeassistant-franklinwh), with the [cloud client](custom_components/franklin_wh/api/) vendored from [richo/franklinwh-python](https://github.com/richo/franklinwh-python). Both use the same `franklin_wh` domain, so **uninstall the richo version before installing this one** — entity IDs and history carry over.

## Install

Requires Home Assistant 2026.2.2 or newer.

Add `https://github.com/don4of4/homeassistant-franklinwh` as a custom repository of type Integration, in the Marketplace (Home Assistant 2026.11 and newer) or in HACS (older versions). Install it, restart Home Assistant, then go to Settings → Devices & Services → Add Integration → FranklinWH.

After an update, restart Home Assistant as well. The new version is not active before that.

**Updating from 2026.8.0 or earlier:** the repository layout changed. If HACS or the Marketplace reports "no manifest.json found", open the integration there → ⋮ → **Update information**, then update again.

## Connection types

| | Local (Modbus) | Cloud | Local + Cloud |
|---|---|---|---|
| Live telemetry | 30 s, ~60 ms latency, no internet needed | 5 min, rate limited | Modbus |
| Energy totals (Energy dashboard) | — | yes | Cloud |
| Operating mode control | — | yes | **Local**, cloud fallback |
| Export / reserve control | — | yes | Cloud |
| Needs | aGate IP, Modbus enabled | account + gateway ID | both |

**Modbus:** in the FranklinWH app enable the **SPAN panel** toggle — it turns on the Modbus TCP listener on port 502; no SPAN hardware needed. If the toggle isn't offered on your firmware, use Cloud.

**Gateway ID:** FranklinWH app → Settings → Device Info → SN.

## Entities

Local (Modbus): battery SOC, grid / home / battery / solar power, grid voltage and frequency, ambient and cabinet temperature, grid status, operating mode, reserve SOC, battery DC voltage.

Cloud: the energy totals (grid import/export, home use, solar, battery charge/discharge, switch and V2L totals), generator and switch power, plus the controls — operating mode, export mode, export limit, a reserve per operating mode, and a switch per smart circuit (named as in the app). In Local + Cloud, the live power sensors come from Modbus only.

Circuit 3 is the one FranklinWH wires for V2L, and the gateway reports it as the car switch, so `Switch 3 Load` / `Switch 3 Lifetime Use` carry the same values as `V2L Use` / `V2L Export`. `V2L Import` is only meaningful with a V2L-capable vehicle.

**Smart circuits:** turning a circuit on or off takes up to about 30 seconds, because the switch waits until the gateway reports the new state. The gateway also acknowledges commands it then ignores; that is reported as an error. A time schedule active on the circuit is one possible reason. The integration never changes schedules. FranklinWH has two commands for switching circuits, depending on the smart-circuit module. The integration asks for the newer one first and uses the older one if the gateway does not answer or no circuit is set there; on those gateways the first readings after a start can take up to 10 seconds longer.

**Export limit:** the highest value of the control (10 kW) means no limit, so 9.9 kW is the highest limit you can set. YAML setups can raise the maximum with `max_export_kw`.

**Reserves:** `Time Of Use Reserve` and `Self Consumption Reserve` set the battery reserve (0-100%) of that mode, whether or not it is active, and never switch the mode. A change is only reported as done once FranklinWH reports the new value, which can take up to about 15 seconds; if it never does, that is an error. Emergency Backup has no control because FranklinWH does not allow changing its reserve.

**Two gateways on one account:** add each gateway as its own entry and give the second one a different entity name prefix in the cloud step. The login is shared across entries; a fresh login invalidates the previous token, so independent logins per gateway would loop on 401s.

Grid and battery power are signed 16-bit registers on the aGate, so anything above 32.767 kW wraps; the integration resolves that against the energy balance.

## Local mode control

In **Local + Cloud**, the operating mode is read and changed directly on the aGate, over the same LAN connection the FranklinWH app uses in Direct Connection mode (TCP port 9000). The cloud is only the fallback, so mode changes keep working when the FranklinWH login is down.

- A mode change selects the aGate's own programme for that mode, so each mode keeps the reserve you set in the app.
- It is only reported as done once a fresh read from the aGate shows the new mode. The `Operating Mode` entity's `mode_source` attribute says `local` or `cloud`.
- `available_modes` lists the modes your aGate actually has. Choosing one it lacks fails with an explanation instead of writing anything.
- Export mode, export limit and reserve changes have no local path and still use the cloud.

This port has no authentication on the aGate: anything on your LAN that can reach it can do the same. That is how the hardware ships, and worth knowing when you decide which network the aGate lives on.

## Troubleshooting

- **Modbus can't connect** — check the IP and the SPAN toggle.
- **Cloud: mode shows unknown** — please open an issue with the `franklin_wh` log lines; your firmware may report profile IDs we haven't seen.
- **Code 181 (operation without permission)** — FranklinWH refused a read, usually the one for the smart circuits. The circuit and V2L sensors then keep their last value, or show unknown if there is none yet; the other sensors keep updating.
- **Password changed** — Home Assistant asks for the new one under Settings → Devices & Services. A refused password is not sent again until you enter one or reload the integration, because the account locks after three wrong attempts. With YAML setups, correct the password and restart.
- **Cloud slow or down** — reads are retried for up to 45 seconds. Controls keep their last value through three failed polls (15 minutes), then become unavailable.
- Logs: Settings → System → Logs, filter `franklin_wh`. For more detail, use **Enable debug logging** on the integration page. Those logs leave out the login token, gateway ID, serial numbers and names.

## Development

Tests run in a throwaway container built from the Home Assistant image plus pytest. A running Home Assistant is never touched:

```sh
tools/run-tests.sh            # FWH_IMAGE=<image> to pick a version, DOCKER="sudo docker" if you need sudo
```

By default it uses the image your Home Assistant container runs, or the current stable release if there is none. CI runs the same suite on the current release and on the oldest supported one.

The client under `api/` is synced by diffing against the upstream commit noted in its `__init__.py`. Nothing in this integration calls the installer-only `/manage/` endpoints; please keep it that way — probing them got an account disassociated from its device.

## Credits and license

Original integration and client library by [@richo](https://github.com/richo); Modbus register map validated against [mtnears/FranklinWH-Automation](https://github.com/mtnears/FranklinWH-Automation), whose v4.7 also showed local mode switching with read-back confirmation; local protocol reverse-engineered by [@david2069](https://github.com/david2069/franklinwh-local), smart-circuit command notes from his [franklinwh-cloud](https://github.com/david2069/franklinwh-cloud); the newer smart-circuit command captured by [@jkt628](https://github.com/jkt628/franklinwh-python); seed formula by [@voidstarr](https://github.com/voidstarr/franklinwh_local); TOU profile work by [@cd34](https://github.com/cd34) and [@npdsomerhayes](https://github.com/npdsomerhayes). This software is distributed under the terms of both the [MIT license](LICENSE-MIT) and the [Apache License (Version 2.0)](LICENSE-APACHE); the vendored client is MIT.
