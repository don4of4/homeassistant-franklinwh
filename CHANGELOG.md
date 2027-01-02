# Changelog

## Unreleased
- Setup says so when the FranklinWH account uses multi-factor authentication, which the integration does not support. It said that the gateway could not be read, or asked for the gateway ID. If it is switched on later, Home Assistant asks for the login again instead of trying the same one at every poll. #31.

## 2026.12.4
- Each gateway is now a device with its model, firmware and serial number, and has all its entities on one page. Entity IDs, names and history stay. If you gave an entity a name of your own, recent Home Assistant versions now show the device name (`FranklinWH`) in front of it, as they do for other devices. YAML setups have no device.
- Energy totals and generator power now come from the aGate itself in Local and Local + Cloud. The aGate counts the totals up about every 5 minutes, as the cloud does; generator power is read every minute. In Local + Cloud the cloud is the fallback, so the Energy dashboard keeps working without internet. The new day can show 10 to 16 minutes after midnight. Local entries get these sensors for the first time. YAML setups are unchanged.
- Setup finds the gateway from your account. It asks only if there are several, or if the aGate at the local address is not on the account.
- **Reconfigure** (menu ⋮ of the entry) changes the aGate's IP address or the account, and keeps entities and history. An address that belongs to another aGate is refused.
- New controls `Time Of Use Reserve` and `Self Consumption Reserve` set the battery reserve of that mode without switching modes (Cloud and Local + Cloud). The range is what the gateway allows, for example 5 to 100%. The README listed reserve control, but there was no entity for it.
- **Report a problem** under Settings → Devices & Services → FranklinWH → Configure prepares a GitHub issue with the versions, the connection type and the latest errors. You read and submit it yourself.
- **Download diagnostics** gives a file to attach: the states, and a record of the last hour of requests and answers plus the last 100 failures and changes. Names, addresses, serial numbers and the login are taken out before anything is stored.
- **Keep a longer record** (off by default) keeps 24 hours, also across restarts, for problems that are hard to catch.
- Changing the mode through the cloud never writes an out-of-date reserve. When the first read of the settings failed, the reserve came from an older command, which can say 20% while 35% is set. The change now fails with an error instead.
- An export limit of 0 kW stays when you change the export mode. Switching to `solar_and_apower` used to remove the limit.
- Setting an export limit while the export mode is `no_export` is now an error that says what to do. FranklinWH keeps no limit in that mode, so the value was lost without a message. An automation that sets both has to set the mode first.
- Export mode and limit changed at the same moment both take effect. One used to undo the other. The same goes for several smart circuits on Home Assistant 2026.2.2.
- New sensor `Generator Energy`. It was in the code but never added.
- Local sensors show unknown when the aGate has no value. They showed numbers such as 6553.5%, and `Grid Status` showed Disconnected. An operating mode this integration does not know is unknown and logged once, instead of an error at every read.
- Setup accepts an aGate that sends its answer in several pieces, and passwords with letters outside a to z.
- YAML setups with local Modbus and no `prefix` are named `FranklinWH ...` instead of `False ...`. If you have no `id` there either, their entity IDs change with it.

## 2026.12.3
- Smart circuits: gateways that answer the newer circuit command (387), which the FranklinWH app uses for the newer smart-circuit module, are now read and switched with it. With the older command, one gateway stored and reported the change without switching the circuit, so the switch showed a state that was not real. Gateways that do not answer the newer command, or answer it without any circuit set, are switched as before. Confirmed by the reporter on that gateway. #6.
- Daily energy totals no longer step back when the FranklinWH cloud briefly reports a lower value or 0. Home Assistant logged a "not strictly increasing" warning for small drops. For drops of more than 10% it counted the day's total again, mostly for grid export and battery charge. Statistics already recorded are not corrected.

## 2026.12.2
Before you update:
- Home Assistant 2026.2.2 or newer is required. On older versions the controls may not load.
- A control that fails now raises an error, which stops an automation or script at that step. Add `continue_on_error: true` to the action if the rest should still run.
- Entity IDs, names and settings stay the same.

Changes:
- A wrong or changed password is sent to FranklinWH once, not on every retry. Home Assistant then asks for the new password instead of leaving the account to lock after three attempts.
- Platforms starting together share one login. They used to log in separately and cancel each other's session.
- Deleting and re-adding the integration, or reloading it, uses the password you entered. The old one was kept until a restart.
- Setup says whether the login was refused, the cloud did not answer, or the gateway could not be read. An outage is no longer reported as invalid credentials.
- Cloud requests wait up to 20 seconds instead of 5, and the operating mode, export and circuit controls retry like the sensors do. They keep their last value through three failed polls before they become unavailable. #7.
- A control that fails raises an error that names the reason. A change that timed out is not sent again.
- Debug logging no longer contains the login token, gateway ID or names, and is found under `custom_components.franklin_wh`. The old logger name `franklinwh` is gone.
- Changing the operating mode through the cloud sends nothing when the gateway's profile or Storm Hedge setting cannot be read. It used to send a fixed profile ID and turn Storm Hedge on. A change the server rejects or only queues is now an error, not shown as done.
- Smart circuits: the switch waits until the gateway shows the new state, up to about 30 seconds, and raises an error if it does not. A refused or ignored command used to look like nothing had happened. If a time schedule is active on the circuit, the error says so. #6.
- Smart circuits: only the circuit you switch is marked as changed, several changes are sent one after the other, and the state comes from the field the app follows.
- Smart circuits that cannot be read at startup are added once the gateway answers. They used to be added as three separate circuits, which is wrong when 1 and 2 are merged.
- An export mode this integration does not know is shown as unknown. It was taken for `solar_only`, which the next export-limit change then wrote to the gateway.
- Local solar power up to 50 kW is reported. Everything above 25 kW was shown as 0.
- The setup dialog shows its texts and error messages. It showed field names such as `gateway_id`, because Home Assistant reads them from a file this integration did not have. The text for the aGate address says that no SPAN panel is needed. #5.
- One missed local read no longer makes all local sensors unavailable for 30 seconds: it is tried again, up to three times in all. If it still fails, the log says at which step.
- A refused smart-circuit read (code 181) no longer discards the other cloud sensors' new values. The circuit and V2L sensors keep their last value, or are unknown.
- Removed a rate-limit back-off that was described in the README but never ran.

## 2026.12.1
- `Operating Mode` only offers the modes your gateway has a programme for (known when the mode is read locally).
- Choosing a mode the gateway lacks is a validation error with a plain message, not a server error.

## 2026.12.0
- Local + Cloud: the operating mode is now read and changed on the aGate itself (TCP 9000), with the cloud as fallback. Mode changes no longer need the FranklinWH login, which was returning errors from 2026-10-03.
- A local change selects the gateway's own programme, so reserves are untouched, and is confirmed by a fresh read before it is reported.
- `Operating Mode` gains `mode_source` and `available_modes` attributes. Selecting a mode the gateway has no programme for is refused with an explanation.
- A cloud outage no longer takes the mode select offline when the local read works.

## 2026.11.0
- Two gateways on one account no longer log each other out: one login is shared per account, and a client adopts the newer token instead of re-logging in. Fixes the 401 loop behind richo/homeassistant-franklinwh#87 and the two-battery instability in #78.
- Circuit 3 gets `Switch 3 Load` and `Switch 3 Lifetime Use`. The gateway reports it as the car/V2L switch, so these carry the same values as `V2L Use` and `V2L Export`. richo/homeassistant-franklinwh#83.
- Cloud setup has an optional entity name prefix (default `FranklinWH`), so a second gateway can be told apart.

## 2026.10.1
- Cloud retries log at debug; a warning only when every attempt fails. Fixes the empty "Timeout fetching data:" message.
- README: HACS "Update information" note for installs coming from 2026.8.0 or earlier.

## 2026.10.0
- Smart-circuit switches for UI setups: one per circuit, named from the gateway; merged circuits 1+2 become one entity. Closes #4.

## 2026.9.0
- Standard HACS layout (`custom_components/franklin_wh/`). Fixes the top-level `select.py` shadowing Python's `select` module.
- The cloud client is now vendored (`franklin_wh/api/`) from richo/franklinwh-python main, so no package is installed at startup and fixes ship with the integration.
- Mode changes preserve Storm Hedge, and use the gateway's own profile ids. Closes #1.
- Mode detection reads the TOU profile list; `runingMode` guessing is only a fallback. Closes #2.
- `get_stats()` raises `InvalidDataException` instead of `TypeError` on a null API result. Closes #3.
- Manifest and README point at this repository.

## 2026.8.0
- Mode changes read the target mode's own reserve SOC instead of writing a library default. Reported in richo/homeassistant-franklinwh#82.
- Export mode changes read the current limit from the device instead of cached data.
- Errors name the exception type.
- 42 tests, covering every path that writes to the device.

## 2026.7.3
- Transient cloud failures are retried and fall back to the last good value.
- Unknown `runingMode` warns once, with the reserve values alongside.
- Test suite added.

## 2026.7.2
- Cloud-only entities get unique IDs.
- A modbus entry without a host reports a clear error instead of `KeyError: 'host'`.

## 2026.7.0
- Battery power int16 overflow resolved jointly with grid power.

## 2026.6.1
- Grid power int16 overflow corrected against the energy balance.

## 2026.6.0
- Cloud sensors load in cloud-only and hybrid mode; the config entry previously loaded Modbus only.

## 2026.5.0
- Hybrid mode: config entries for select and number platforms.

## 2026.4.1
- Modbus entity names match the cloud sensors.
