<p align="center">
  <img src=".github/franklinwh.png" alt="FranklinWH" width="420">
</p>

<h1 align="center">FranklinWH for Home Assistant</h1>

<p align="center">
  <a href="https://github.com/don4of4/homeassistant-franklinwh/releases/latest"><img src="https://img.shields.io/github/v/release/don4of4/homeassistant-franklinwh?label=release" alt="Latest release"></a>
  <a href="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/tests.yaml"><img src="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/tests.yaml/badge.svg?branch=main" alt="Tests"></a>
  <a href="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/hassfest.yaml"><img src="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/hassfest.yaml/badge.svg?branch=main" alt="Hassfest"></a>
  <a href="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/validate.yaml"><img src="https://github.com/don4of4/homeassistant-franklinwh/actions/workflows/validate.yaml/badge.svg?branch=main" alt="HACS validation"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2026.2.2%2B-41BDF5" alt="Home Assistant 2026.2.2 or newer">
  <a href="#credits-and-license"><img src="https://img.shields.io/badge/license-MIT%20%2F%20Apache--2.0-blue" alt="License: MIT and Apache 2.0"></a>
</p>

Monitor and control a FranklinWH home battery from Home Assistant. Live readings and energy totals come from the aGate over your own network, controls from the FranklinWH cloud. Use either one, or both.

- **Live power and battery level** every 30 seconds, without internet access
- **Energy dashboard** totals for grid, solar, battery and home
- **Controls** for operating mode, battery reserve, export mode, export limit and smart circuits
- **Local mode changes** that keep working when the FranklinWH cloud is down
- **Confirmed changes:** local mode changes, reserves and smart circuits are read back, and a change that did not take effect is an error

This is an unofficial project, not affiliated with or supported by FranklinWH.

[Installation](#installation) · [Connection types](#connection-types) · [Entities](#entities) · [Controls](#controls) · [Energy dashboard](#energy-dashboard) · [Example](#example-reserve-from-the-solar-forecast) · [Troubleshooting](#troubleshooting) · [Reporting a problem](#reporting-a-problem) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

## Installation

You need Home Assistant 2026.2.2 or newer.

1. Open the Marketplace (Home Assistant 2026.11 and newer) or HACS (older versions).
2. Add `https://github.com/don4of4/homeassistant-franklinwh` as a custom repository of type **Integration**, and install **FranklinWH**.
3. Restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and choose **FranklinWH**.

After every update, restart Home Assistant again. The new version is not active before that. The [changelog](CHANGELOG.md) says what changed and whether you need to do anything.

> [!IMPORTANT]
> **Coming from richo/homeassistant-franklinwh?** Uninstall it before you install this one. Both use the `franklin_wh` domain. Your entity IDs and history carry over.

<details>
<summary>Updating from 2026.8.0 or earlier</summary>

The repository layout changed. If HACS or the Marketplace reports "no manifest.json found", open the integration there → ⋮ → **Update information**, then update again.

</details>

## Connection types

| | Local | Cloud | Local + Cloud |
|---|---|---|---|
| Live readings | every 30 s, no internet needed | every 5 min | local |
| Energy totals | every 5 min, no internet needed | every 5 min | local, cloud as fallback |
| Operating mode | read only | read and change | read and change **locally**, cloud as fallback |
| Reserve, export and smart circuits | no | yes | cloud |
| You need | the aGate's IP address | FranklinWH account | both |

**Local + Cloud** gives you everything.

- **Local access:** in the FranklinWH app, switch on the **SPAN panel** toggle. It opens the Modbus port (TCP 502) on the aGate, which the live readings use; you do not need a SPAN panel. If your firmware does not offer the toggle, use Cloud. Energy totals come over TCP port 9000. If your aGate does not answer there, a Local entry has no energy sensors.
- **Gateway:** found from your account. If setup asks for the ID, it is in the FranklinWH app under Settings → Device Info → SN.
- **Two gateways on one account:** add each one as its own entry, and give the second a different name in the account step. They share one login, because every new FranklinWH login ends the one before.
- **New IP address or account:** open the menu (⋮) of the entry and choose **Reconfigure**. Entities and history stay. A fixed address for the aGate in your router avoids the first case.

## Entities

| Group | Entities | Local | Cloud | Local + Cloud |
|---|---|:---:|:---:|:---:|
| Live power | grid, home, battery, solar | ✓ | ✓ | ✓ |
| Battery level and grid status | state of charge, grid status | ✓ | ✓ | ✓ |
| Electrical details | grid voltage and frequency, battery DC voltage, ambient and cabinet temperature | ✓ | | ✓ |
| Active mode and reserve | operating mode, reserve in force | ✓ | | ✓ |
| Energy totals | grid import and export, solar, battery charge and discharge, home use | ✓ | ✓ | ✓ |
| Generator | power and energy | ✓ | ✓ | ✓ |
| Circuits and V2L | power and lifetime energy per circuit and for V2L | | ✓ | ✓ |
| [Controls](#controls) | operating mode, reserves, export mode, export limit, smart circuits | | ✓ | ✓ |

Grid power is positive while importing. Battery power is positive while discharging.

<details>
<summary>Details on V2L and very large systems</summary>

- Circuit 3 is the one FranklinWH wires for V2L, and the gateway reports it as the car switch. `Switch 3 Load` and `Switch 3 Lifetime Use` therefore carry the same values as `V2L Use` and `V2L Export`. `V2L Import` only means something with a V2L-capable vehicle.
- The aGate reports grid and battery power as signed 16-bit numbers, so anything above 32.767 kW wraps around. The integration corrects that from the energy balance.

</details>

<p align="center">
  <img src=".github/device-page.png" alt="Device page of a gateway with its controls and sensors" width="560">
</p>

## Controls

A control that fails raises an error with the reason, which stops an automation at that step. Add `continue_on_error: true` to the action if the rest should still run.

### Operating mode

`time_of_use`, `self_consumption` or `emergency_backup`. Changing it keeps the reserve you set for each mode. In Local + Cloud, `available_modes` lists the modes your aGate has, and choosing another one fails without writing anything.

In **Local + Cloud**, the mode is changed on the aGate itself (TCP port 9000), over the same connection the FranklinWH app uses in Direct Connection mode. The change counts as done once the aGate reports the new mode. The `mode_source` attribute says whether the mode was read locally or from the cloud.

> [!NOTE]
> The aGate has no authentication on this port, with or without this integration: any device on your network that can reach it can change the mode. Keep that in mind when you choose a network for the aGate.

### Battery reserve

`Time Of Use Reserve` and `Self Consumption Reserve` set the reserve of that mode, whether or not the mode is active. The range is what your gateway allows, for example 5 to 100%. They never switch the mode. You get one for each of these modes that your gateway has.

A change counts as done once FranklinWH reports the new value, which can take about 15 seconds. Emergency Backup has no control because it always holds a 100% reserve.

### Export

- **Export mode:** `solar_only`, `solar_and_apower` or `no_export`.
- **Export limit:** the highest value (10 kW) means no limit, so 9.9 kW is the highest limit you can set. It cannot be set in `no_export`, because FranklinWH keeps no limit in that mode: change the export mode first. YAML setups can raise the maximum with `max_export_kw`.

### Smart circuits

One switch per circuit, named as in the FranklinWH app. Switching takes up to about 30 seconds, because the switch waits until the gateway reports the new state. The gateway sometimes accepts a command and then ignores it; you get an error when that happens. One possible reason is a time schedule on the circuit. The integration never changes schedules.

<details>
<summary>Two generations of smart-circuit modules</summary>

FranklinWH has two commands for switching circuits, depending on the module. The integration asks for the newer one first, and uses the older one if the gateway does not answer or no circuit is set there. On those gateways the first readings after a start can take up to 10 seconds longer.

</details>

## Energy dashboard

Go to **Settings → Dashboards → Energy** and choose:

| Energy dashboard | Entity |
|---|---|
| Grid consumption | `Grid Import` |
| Return to grid | `Grid Export` |
| Solar production | `Solar Energy` |
| Battery: energy going in | `Battery Charge` |
| Battery: energy coming out | `Battery Discharge` |

The totals start again at 0 every midnight. With a local connection the new day shows about ten minutes later, and nothing is lost: the integration first makes sure that it is not one of the short dips to 0 that an aGate can report after a mode change.

## Example: reserve from the solar forecast

Every evening, keep more in the battery if tomorrow looks cloudy. Replace the forecast sensor and the numbers with your own.

```yaml
alias: Battery reserve from the solar forecast
triggers:
  - trigger: time
    at: "20:00:00"
conditions:
  - condition: template
    value_template: "{{ has_value('sensor.energy_production_tomorrow') }}"
actions:
  - action: number.set_value
    target:
      entity_id: number.franklinwh_time_of_use_reserve
    data:
      value: "{{ 60 if states('sensor.energy_production_tomorrow') | float < 15 else 25 }}"
```

## Troubleshooting

| Problem | What to do |
|---|---|
| The local connection fails | Check the aGate's IP address and the SPAN panel toggle in the FranklinWH app. If the address changed, use **Reconfigure** in the menu (⋮) of the entry. |
| Home Assistant asks for the password again | FranklinWH refused the stored one, for example after you changed it. It is not sent again until you enter a new one or reload the integration, because the account locks after three wrong attempts. With YAML, correct it and restart. |
| Setup says the account uses multi-factor authentication | The integration cannot enter the one-time code, so the cloud connection needs an account without it. The Local connection needs no account. If you switch multi-factor authentication on later, cloud values stop and Home Assistant asks for the login again. |
| Cloud values stop updating | Reads are retried for up to 45 seconds. Controls keep their last value through three failed polls (15 minutes), then become unavailable. |
| Code 181 (operation without permission) | FranklinWH refused a read, usually the one for the smart circuits. Circuit and V2L sensors keep their last value; the others keep updating. |
| The operating mode is unknown with Cloud | Please [open an issue](https://github.com/don4of4/homeassistant-franklinwh/issues/new/choose) with the `franklin_wh` log lines. Your firmware may use profile IDs we have not seen. |

## Reporting a problem

Open **Settings → Devices & Services → FranklinWH → Configure → Report a problem**. It asks what happened and prepares a GitHub issue with the versions, the connection type and the latest errors filled in. Nothing is sent until you have read and submitted it on GitHub.

Please attach the file from **Download diagnostics** (menu ⋮ of the entry). It holds the current values and a record of what the integration asked FranklinWH and the aGate, and what they answered:

- the last hour of reads, and the last 100 failures and changes since Home Assistant started
- without names, addresses, serial numbers, gateway ID or login; they are taken out before anything is stored

If a problem is hard to catch, switch on **Configure → Keep a longer record** while you wait for it. It keeps 24 hours, also across restarts.

You can also read the log under Settings → System → Logs, filter `franklin_wh`.

## Help and contributing

Missing something? [Open an issue](https://github.com/don4of4/homeassistant-franklinwh/issues/new/choose). For a bug, start with [Reporting a problem](#reporting-a-problem). Reports from other gateways and firmware versions are especially useful.

Pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to run the tests and which FranklinWH endpoints are off limits. Every change is tested on the current Home Assistant release and on the oldest supported one.

## Credits and license

This is the maintained continuation of [richo/homeassistant-franklinwh](https://github.com/richo/homeassistant-franklinwh), with the [cloud client](custom_components/franklin_wh/api/) taken over from [richo/franklinwh-python](https://github.com/richo/franklinwh-python). It builds on the work of:

- [@richo](https://github.com/richo): the original integration and client library
- [mtnears/FranklinWH-Automation](https://github.com/mtnears/FranklinWH-Automation): the Modbus register map was checked against it, and its v4.7 also showed local mode switching with read-back
- [@david2069](https://github.com/david2069): the [local protocol](https://github.com/david2069/franklinwh-local) and [smart-circuit command notes](https://github.com/david2069/franklinwh-cloud)
- [@jkt628](https://github.com/jkt628/franklinwh-python): the newer smart-circuit command
- [@voidstarr](https://github.com/voidstarr/franklinwh_local): the seed formula of the local protocol
- [@cd34](https://github.com/cd34) and [@npdsomerhayes](https://github.com/npdsomerhayes): time-of-use profiles

Distributed under the terms of both the [MIT license](LICENSE-MIT) and the [Apache License 2.0](LICENSE-APACHE). The cloud client is MIT.
