"""Set up, unload and reload in a real Home Assistant, also while a side is down."""

import pytest
from conftest import run
from fake_home import (
    CLOUD, POLL, Agate, Site, add_entry, call, entities, pass_time, running, state,
)

from homeassistant.config_entries import ConfigEntryState

MODBUS_ONLY = "sensor.franklinwh_battery_soc"
CLOUD_ONLY = "sensor.franklinwh_v2l_export"
MODE = "select.franklinwh_operating_mode"


def states(hass):
    return {s.entity_id: s.state for s in hass.states.async_all()}


@pytest.mark.parametrize("kind", ["modbus", "cloud", "both"])
def test_an_unloaded_entry_asks_for_nothing_any_more(monkeypatch, kind):
    async def scenario():
        site, agate = Site(), Agate()
        async with running(monkeypatch, kind, site=site, agate=agate) as (hass, entry):
            before = len(site.server.requests), len(agate.modbus_reads), len(agate.requests)
            await pass_time(hass, POLL)
            polled = len(site.server.requests), len(agate.modbus_reads), len(agate.requests)
            assert polled != before, "it does poll while loaded"

            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.NOT_LOADED
            assert set(states(hass).values()) == {"unavailable"}
            await pass_time(hass, 10 * POLL)
            assert polled == (
                len(site.server.requests), len(agate.modbus_reads), len(agate.requests)
            )

    run(scenario())


@pytest.mark.parametrize("kind", ["modbus", "cloud", "both"])
def test_a_reload_brings_back_the_same_entities(monkeypatch, kind):
    async def scenario():
        async with running(monkeypatch, kind) as (hass, entry):
            before = entities(hass), states(hass)
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert (entities(hass), states(hass)) == before
            assert "unavailable" not in before[1].values()

    run(scenario())


def test_entities_recover_when_the_cloud_was_down_at_the_start(monkeypatch):
    async def scenario():
        site = Site()
        site.down = True
        async with running(monkeypatch, "cloud", site=site) as (hass, entry):
            assert entry.state is ConfigEntryState.LOADED
            assert set(states(hass).values()) == {"unavailable"}
            site.down = False
            # The first run sets up the platform that asked to be tried again
            # and polls the others, the second finds nothing left to add.
            for _ in range(2):
                await pass_time(hass)
                assert "unavailable" not in states(hass).values()
                assert len(states(hass)) == 31
            assert not [e for e in states(hass) if e.endswith("_2")]

    run(scenario())


def test_without_the_cloud_the_local_side_works_on(monkeypatch):
    """Local + Cloud, from the start: live data and the mode need no cloud."""

    async def scenario():
        site, agate = Site(), Agate()
        site.down = True
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            assert state(hass, MODBUS_ONLY) == "50.5"
            assert state(hass, CLOUD_ONLY) == "unavailable"
            assert state(hass, MODE) == "time_of_use"
            await call(hass, "select.select_option", MODE, option="emergency_backup")
            assert state(hass, MODE) == "emergency_backup"
            assert agate.current == 135494

    run(scenario())


def test_without_the_agate_the_cloud_side_works_on(monkeypatch):
    async def scenario():
        agate = Agate()
        agate.modbus_down = True
        async with running(monkeypatch, "both", agate=agate) as (hass, _):
            assert state(hass, MODBUS_ONLY) == "unavailable"
            assert state(hass, CLOUD_ONLY) == "0"
            agate.modbus_down = False
            await pass_time(hass, 31)
            assert state(hass, MODBUS_ONLY) == "50.5"

    run(scenario())


def test_live_data_is_read_every_30_seconds_and_the_cloud_is_spared(monkeypatch):
    async def scenario():
        site, agate = Site(), Agate()
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            asked = len(site.server.requests)
            agate.registers[1035][2] = 700
            await pass_time(hass, 31)
            assert state(hass, MODBUS_ONLY) == "70.0"
            assert len(site.server.requests) == asked, "the cloud limits how often it is asked"

    run(scenario())


def test_removing_one_gateway_leaves_the_other_on_the_account_working(monkeypatch):
    async def scenario():
        site = Site()
        async with running(monkeypatch, "cloud", site=site) as (hass, first):
            await add_entry(
                hass, {"connection_type": "cloud", **CLOUD, "gateway_id": "GW2", "prefix": "Barn"}
            )
            await hass.config_entries.async_remove(first.entry_id)
            await hass.async_block_till_done()
            assert not [e for e in states(hass) if "franklinwh" in e]
            await pass_time(hass)
            assert "unavailable" not in states(hass).values()
            await call(hass, "switch.turn_on", "switch.barn_pump")
            assert state(hass, "switch.barn_pump") == "on"
            assert site.server.logins == 1

    run(scenario())
