"""Energy totals from the aGate itself, with the cloud as the fallback.

They feed the Energy dashboard, where a wrong drop counts a whole day twice and
stays in the history. So most of this is about replies that must not get there.
"""

import asyncio

import pytest
from conftest import run
from fake_cloud import STATS, reply
from fake_home import FLOW, Agate, Site, pass_time, running, state

from custom_components.franklin_wh import local_energy, sensor as sensor_mod

ENERGY = {
    "home_use": "58.1", "grid_import": "59.3", "grid_export": "0.025", "solar_energy": "12.5",
    "battery_charge": "36.6", "battery_discharge": "22.6", "generator_energy": "1.25",
    "generator_use": "1.5",
}
ZEROS = {k: 0 if isinstance(v, (int, float)) else v for k, v in FLOW.items()}
MINUTE = 61


def shown(hass):
    return {name: state(hass, f"sensor.franklinwh_{name}") for name in ENERGY}


def home_use(hass):
    return state(hass, "sensor.franklinwh_home_use")


class Meter(Site):
    """A cloud with totals of its own."""

    use = 50.0

    def __call__(self, request):
        if request.url.path.endswith("getDeviceCompositeInfo") and not self.down:
            if request.headers["loginToken"] != self.server.token:
                return None
            return reply({"runtimeData": dict.fromkeys(STATS, 0) | {"kwh_load": self.use}})
        return super().__call__(request)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0

    class Time:
        monotonic = staticmethod(lambda: Clock.now)

    monkeypatch.setattr(sensor_mod, "time", Time)
    return Clock


async def minutes(hass, clock, count):
    """Let `count` local polls happen; return the home use after each."""
    out = []
    for _ in range(count):
        clock.now += 60
        await pass_time(hass, MINUTE)
        out.append(home_use(hass))
    return out


@pytest.mark.parametrize("kind", ["modbus", "both"])
def test_the_totals_come_from_the_agate(monkeypatch, kind):
    async def scenario():
        agate = Agate()
        async with running(monkeypatch, kind, site=Meter(), agate=agate) as (hass, _):
            assert shown(hass) == ENERGY
            agate.power["kwh_load"] = 58.20000076293945
            await pass_time(hass, MINUTE)
            assert home_use(hass) == "58.2", "after a minute, not five"

    run(scenario())


def test_the_cloud_fills_in_and_hands_back(monkeypatch, clock):
    async def scenario():
        agate, site = Agate(), Meter()
        site.use = 58.3
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            monkeypatch.setattr(local_energy, "TIME_LIMIT", 0.05)
            agate.power = None
            assert await minutes(hass, clock, 1) == ["58.3"]
            # Back, and a little behind what the cloud said last.
            agate.power = FLOW | {"kwh_load": 58.2}
            assert await minutes(hass, clock, 1) == ["58.3"]
            agate.power = FLOW | {"kwh_load": 58.4}
            assert await minutes(hass, clock, 1) == ["58.4"]

    run(scenario())


def test_an_agate_that_is_silent_at_startup_does_not_delay_the_cloud_values(monkeypatch):
    async def scenario():
        monkeypatch.setattr(local_energy, "TIME_LIMIT", 0.05)
        agate = Agate()
        agate.power = None
        async with running(monkeypatch, "both", site=Meter(), agate=agate) as (hass, _):
            assert home_use(hass) == "50.0"

    run(scenario())


def test_yesterdays_cloud_values_are_not_used_after_midnight(monkeypatch, clock):
    """The cloud fails in the evening, the aGate in the morning."""

    async def scenario():
        agate, site = Agate(), Meter()
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            monkeypatch.setattr(local_energy, "TIME_LIMIT", 0.05)
            monkeypatch.setattr("custom_components.franklin_wh.cloud.READ_RETRY_DELAY", 0)
            site.down = True
            agate.power = FLOW | {"kwh_load": 0.4}
            assert (await minutes(hass, clock, 12))[-1] == "0.4"
            agate.power = None
            assert await minutes(hass, clock, 1) == ["unavailable"]

    run(scenario())


def test_zeros_after_a_mode_change_do_not_reach_the_totals(monkeypatch, clock):
    async def scenario():
        agate = Agate()
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            agate.power = ZEROS
            assert set(await minutes(hass, clock, 3)) == {"unavailable"}
            agate.power = FLOW | {"kwh_load": 58.2}
            assert await minutes(hass, clock, 1) == ["58.2"]

    run(scenario())


def test_totals_that_are_zero_for_minutes_are_held(monkeypatch, clock):
    """Zeros in the totals, while power and battery level are there."""

    async def scenario():
        agate = Agate()
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            agate.power = FLOW | {k: 0 for k in FLOW if k.startswith("kwh_")}
            await minutes(hass, clock, 5)
            assert shown(hass) == ENERGY
            agate.power = FLOW | {"kwh_load": 58.2}
            assert await minutes(hass, clock, 1) == ["58.2"]

    run(scenario())


def test_a_new_day_starts_after_ten_minutes_with_nothing_lost(monkeypatch, clock):
    async def scenario():
        agate = Agate()
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            seen = []
            for minute in range(13):
                agate.power = FLOW | {k: 0 for k in FLOW if k.startswith("kwh_")}
                agate.power["kwh_load"] = agate.power["kwh_uti_in"] = round(minute * 0.1, 1)
                seen += await minutes(hass, clock, 1)
            assert seen == ["58.1"] * 10 + ["1.0", "1.1", "1.2"]
            assert state(hass, "sensor.franklinwh_grid_import") == "1.2"
            assert state(hass, "sensor.franklinwh_solar_energy") == "0"

    run(scenario())


def test_an_agate_without_this_protocol_gets_no_empty_entities(monkeypatch, caplog):
    async def scenario():
        monkeypatch.setattr(local_energy, "TIME_LIMIT", 0.05)
        agate = Agate()
        agate.power = None
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            assert hass.states.get("sensor.franklinwh_home_use") is None
            assert state(hass, "sensor.franklinwh_battery_soc") == "50.5"
            assert not [r for r in caplog.records if r.levelname == "ERROR"]
            asked = len(agate.requests)
            await pass_time(hass, MINUTE)
            assert len(agate.requests) == asked, "asked again only after half an hour"
            agate.power = FLOW
            await pass_time(hass, 1900)
            assert shown(hass) == ENERGY

    run(scenario())


def test_requests_to_the_agate_do_not_overlap(monkeypatch):
    class Busy(Agate):
        open = most = 0

        async def _serve(self, reader, writer):
            self.open += 1
            self.most = max(self.most, self.open)
            await asyncio.sleep(0.01)
            try:
                await super()._serve(reader, writer)
            finally:
                self.open -= 1

    async def scenario():
        agate = Busy()
        async with running(monkeypatch, "both", agate=agate) as (hass, _):
            await pass_time(hass)
            assert {cmd for cmd, _ in agate.requests} >= {1301, 1725}
            assert agate.most == 1

    run(scenario())
