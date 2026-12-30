# Contributing

Thank you for helping. Bug reports, readings from other gateways and pull requests are all useful.

## Reporting a problem

[Open an issue](https://github.com/don4of4/homeassistant-franklinwh/issues/new/choose) or let the integration prepare one: see [Reporting a problem](README.md#reporting-a-problem) in the README. The diagnostics file leaves out the login, gateway ID, serial numbers and names, but please look through it once before you post it.

## Running the tests

The tests run in a throwaway container built from the Home Assistant image plus pytest. A running Home Assistant is never touched, and no FranklinWH account or gateway is needed.

```sh
tools/run-tests.sh                        # everything
tools/run-tests.sh -k reserve             # arguments go to pytest
DOCKER="sudo docker" tools/run-tests.sh   # if Docker needs sudo
FWH_IMAGE=ghcr.io/home-assistant/home-assistant:2026.2.2 tools/run-tests.sh
```

By default it uses the image your Home Assistant container runs, or the current stable release if there is none. CI runs the same tests on the current release and on the oldest supported one.

`tests/house.py` is a simulated house: one gateway that keeps its settings and answers as the cloud, over the local protocol and over Modbus, in the format of [recorded replies](tests/recorded/README.md). It can also answer late, ignore changes, report zeros or go silent. New tests of a whole change or fault belong in `tests/test_house.py`.

## Trying a change by hand

```sh
tools/demo.sh
```

starts a Home Assistant with your checkout on the simulated house. Open http://localhost:8123 and sign in as `demo` / `demo`. Nothing reaches FranklinWH, and everything is gone when you stop it.

## Rules for changes

- **Never call a `/manage/` endpoint.** They are for installers. Probing them got an account disconnected from its device.
- **Never guess a value that is written to a gateway.** If a setting cannot be read, fail with an error.
- **Report a change as done only after reading it back**, where the gateway or the cloud allows that.
- **Keep unique IDs, entity names, units and state classes.** People's history and dashboards depend on them.
- Add a test that fails without your change, and a line under `Unreleased` in the [changelog](CHANGELOG.md).

The cloud client in `custom_components/franklin_wh/api/` comes from [richo/franklinwh-python](https://github.com/richo/franklinwh-python). To sync it, compare with the upstream commit named in its `__init__.py`.
