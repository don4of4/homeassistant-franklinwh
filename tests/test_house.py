"""The integration in a simulated house (house.py) that remembers its settings.

Each test follows one change, fault or day through every way the integration
reads the gateway. Tests of single functions are in the other files.
"""

import asyncio
import random

from conftest import run
from fake_home import call, living, pass_time, state
from house import House
import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.franklin_wh import cloud, local_energy, sensor as sensor_mod

MODE = "select.franklinwh_operating_mode"
EXPORT = "select.franklinwh_export_mode"
LIMIT = "number.franklinwh_export_limit"
RESERVE = "number.franklinwh_time_of_use_reserve"


def test_a_house_as_it_is_recorded(monkeypatch):
    async def scenario():
        async with living(monkeypatch, "both", House()) as (hass, _):
            expected = {
                MODE: "time_of_use", EXPORT: "no_export", RESERVE: "35.0",
                "sensor.franklinwh_battery_soc": "71.5",
                "sensor.franklinwh_grid_use": "0.7",
                "sensor.franklinwh_battery_use": "1.1",
                "sensor.franklinwh_solar_power": "3.2",
                "sensor.franklinwh_home_power": "5.0",
                "sensor.franklinwh_operating_mode_local": "Time of Use",
                "sensor.franklinwh_reserve_soc_local": "35",
                "sensor.franklinwh_grid_import": "12.345",
                "sensor.franklinwh_home_use": "27.97",
                "sensor.franklinwh_v2l_export": "7087",
                "switch.franklinwh_pump": "off",
            }
            assert {name: state(hass, name) for name in expected} == expected

    run(scenario())


@pytest.mark.parametrize("kind", ["both", "cloud"])
def test_backup_and_back_leaves_the_reserve_alone(monkeypatch, kind):
    async def scenario():
        house = House()
        async with living(monkeypatch, kind, house) as (hass, _):
            await call(hass, "select.select_option", MODE, option="emergency_backup")
            assert house.profile()["workMode"] == 3
            await pass_time(hass)
            assert (state(hass, MODE), state(hass, RESERVE)) == ("emergency_backup", "35.0")
            if kind == "both":
                assert state(hass, "sensor.franklinwh_reserve_soc_local") == "100"
            await call(hass, "select.select_option", MODE, option="time_of_use")
            await pass_time(hass)
            assert state(hass, MODE) == "time_of_use"
            assert (house.profile()["workMode"], house.profile()["soc"]) == (1, 35.0)

    run(scenario())


def test_changes_in_the_app_arrive(monkeypatch):
    async def scenario():
        house = House()
        async with living(monkeypatch, "both", house) as (hass, _):
            house.profile(1)["soc"] = 60.0
            house.settings["export"] |= {"gridFeedMaxFlag": 1, "gridFeedMax": 4.0}
            house.settings["circuits"]["smartSwitch"][1]["openAction"] = 2
            await pass_time(hass)
            assert [state(hass, e) for e in (RESERVE, EXPORT, LIMIT, "switch.franklinwh_oven")] == [
                "60.0", "solar_only", "4.0", "on",
            ]
            assert state(hass, "sensor.franklinwh_reserve_soc_local") == "60"

    run(scenario())


def test_changes_at_the_same_moment_all_take_effect_with_slow_replies(monkeypatch):
    async def scenario():
        house = House()
        house.settings["export"] |= {"gridFeedMaxFlag": 1, "gridFeedMax": 4.0}
        async with living(monkeypatch, "both", house) as (hass, _):
            house.delay = dict.fromkeys(
                ("getPowerControlSetting", "setPowerControlV2", "387", "updateSocV2",
                 "getGatewayTouListV2", "local 1727"), 0.03,
            )
            await asyncio.gather(
                call(hass, "select.select_option", EXPORT, option="solar_and_apower"),
                call(hass, "number.set_value", LIMIT, value=2),
                call(hass, "switch.turn_on", "switch.franklinwh_pump"),
                call(hass, "switch.turn_on", "switch.franklinwh_car"),
                call(hass, "number.set_value", RESERVE, value=50),
                call(hass, "select.select_option", MODE, option="self_consumption"),
            )
            export = house.settings["export"]
            assert (export["gridFeedMaxFlag"], export["gridFeedMax"]) == (2, 2.0)
            assert [house.circuit(n) for n in (1, 2, 3)] == [True, False, True]
            assert (house.profile(1)["soc"], house.profile()["workMode"]) == (50.0, 2)
            house.delay = {}
            await pass_time(hass)
            assert [state(hass, e) for e in (EXPORT, LIMIT, RESERVE, MODE)] == [
                "solar_and_apower", "2.0", "50.0", "self_consumption",
            ]

    run(scenario())


@pytest.mark.parametrize(
    ("ignored", "action", "entity", "data"),
    [
        ("387", "switch.turn_on", "switch.franklinwh_pump", {}),
        ("updateSocV2", "number.set_value", RESERVE, {"value": 50}),
    ],
)
def test_an_ignored_change_is_an_error_and_the_old_state_stays(
    monkeypatch, ignored, action, entity, data
):
    async def no_wait(delay, real=asyncio.sleep):
        await real(0)

    async def scenario():
        house = House()
        house.ignores = {ignored}
        async with living(monkeypatch, "both", house) as (hass, _):
            before = state(hass, entity)
            monkeypatch.setattr(asyncio, "sleep", no_wait)
            with pytest.raises(HomeAssistantError):
                await call(hass, action, entity, **data)
            await hass.async_block_till_done()  # the read that follows a failure
            await pass_time(hass)
            assert state(hass, entity) == before

    run(scenario())


def recorded_energy(states):
    """What Home Assistant's statistics make of a total_increasing sensor."""
    total, last = 0.0, None
    for value in states:
        if value in ("unavailable", "unknown"):
            continue
        value = float(value)
        if last is not None:
            total += value - last if value >= 0.9 * last else value
        last = value
    return total


@pytest.mark.parametrize("seed", range(6))
def test_a_day_and_a_half_with_faults_counts_every_kwh_once(monkeypatch, seed):
    """Outages, zeros after mode changes and midnight, minute by minute.

    The clocks of the integration follow the simulated minutes. Every fault ends
    a while before midnight and before the end, because energy used while nobody
    could read it across midnight is lost to anyone.
    """
    chance = random.Random(seed)

    class Clock:
        now = 0.0
        monotonic = classmethod(lambda cls: cls.now)

    async def scenario():
        house = House()
        house.new_day()
        states, used = [], 0.0
        async with living(monkeypatch, "both", house) as (hass, _):
            monkeypatch.setattr(sensor_mod, "time", Clock)
            monkeypatch.setattr(local_energy, "TIME_LIMIT", 0.2)
            monkeypatch.setattr(cloud, "READ_RETRY_DELAY", 0)
            coordinators = [
                e.coordinator for e in hass.data["entity_components"]["sensor"].entities
                if hasattr(e, "coordinator")
            ]
            local = next(c for c in coordinators if c.name == "franklinwh_local_energy")
            remote = next(c for c in coordinators if c.name == "franklinwh")
            faults = {"zeros": 0, "local_down": 0, "cloud_down": 0}
            midnight, end = 400, 600
            for minute in range(end):
                Clock.now += 60
                calm = min(abs(midnight - minute), end - minute) < 40
                for fault in faults:
                    if faults[fault]:
                        faults[fault] -= 1
                    elif not calm and chance.random() < 0.02:
                        faults[fault] = 3 if fault == "zeros" else chance.randint(1, 25)
                    if calm:
                        faults[fault] = 0
                    setattr(house, fault, bool(faults[fault]))
                if minute == midnight:
                    house.new_day()
                kwh = chance.uniform(0.01, 0.15)
                used += kwh
                house.totals["kwh_load"] = round(house.totals["kwh_load"] + kwh, 3)
                if minute % 5 == 0:
                    await remote.async_refresh()
                await local.async_refresh()
                states.append(state(hass, "sensor.franklinwh_home_use"))
            first = float(states[0])
            assert recorded_energy(states) + first == pytest.approx(used, abs=0.6)

    run(scenario())
