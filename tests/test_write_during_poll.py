"""A control changed while a poll is waiting for the cloud (issue #7).

With retries a poll can take 45 seconds, so a change in the middle of one is
ordinary. Real entities on the real coordinator; only the two ends are fakes.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from conftest import run

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.franklin_wh import DOMAIN, api
from custom_components.franklin_wh import local as local_mod
from custom_components.franklin_wh import number as number_mod
from custom_components.franklin_wh import select as select_mod
from custom_components.franklin_wh import switch as switch_mod

EVERY = timedelta(seconds=300)
WHO = ("user@example.com", "pw", "GW123")


class Gateway:
    """Cloud and local connection to one gateway. A read answers what was true
    when it was asked, but only once `answer` is set."""

    def __init__(self):
        self.answer = asyncio.Event()
        self.answer.set()
        self.finish_write = asyncio.Event()
        self.finish_write.set()
        self.cloud_down = False
        self.write_error = None
        self.reads = self.held = 0
        self.mode = "time_of_use"
        self.export = (api.ExportMode.SOLAR_ONLY, 5.0)
        self.circuits = [False, False, False]

    async def _read(self, value):
        self.reads += 1
        if not self.answer.is_set():
            self.held += 1
            await self.answer.wait()
        if self.cloud_down:
            raise httpx.ReadTimeout("")
        return value

    async def _write(self, name, value):
        setattr(self, name, value)
        await self.finish_write.wait()
        if self.write_error:
            raise self.write_error

    # cloud
    async def get_mode(self):
        return await self._read((self.mode, 35))

    async def get_export_settings(self):
        return await self._read(SimpleNamespace(mode=self.export[0], limit_kw=self.export[1]))

    async def _switch_status(self):
        return await self._read({f"Sw{n}Mode": int(on) for n, on in enumerate(self.circuits, 1)})

    async def get_circuit_settings(self, probe=True):
        return await self._switch_status()

    async def get_smart_switch_state(self, status=None):
        status = status or await self._switch_status()
        return api.SwitchState([status[f"Sw{n}Mode"] == 1 for n in (1, 2, 3)])

    async def get_tou_settings(self):
        return {"profiles": {w: {"soc": 35} for w in (1, 2, 3)}}

    async def set_mode(self, mode):
        await self._write("mode", api.WORK_MODE_TO_NAME[mode.workMode])

    async def set_export_settings(self, mode, limit_kw=None):
        await self._write("export", (mode, limit_kw))

    async def set_smart_switch_state(self, state):
        await self._write("circuits", [o if n is None else n for o, n in zip(self.circuits, state)])


class Local:
    """The same gateway over the local connection, which always answers."""

    TYPES = {"time_of_use": 1, "emergency_backup": 3}

    def __init__(self, gateway):
        self.gateway = gateway

    async def mode_list(self):
        return {
            "current_id": self.TYPES[self.gateway.mode],
            "list": [{"id": t, "scheduling_type": t, "reserved_soc": 35} for t in self.TYPES.values()],
        }

    async def set_mode(self, mode):
        self.gateway.mode = mode


async def build(monkeypatch, kind):
    """(hass, gateway, entity), set up by the platform and polled once."""
    hass = HomeAssistant("/tmp")
    gateway = Gateway()
    hass.data[DOMAIN] = {"client_GW123": gateway}
    added = []
    if kind in ("local mode", "mode", "export"):
        monkeypatch.setattr(local_mod, "LocalGateway", lambda host, journal=None: Local(gateway))
        await select_mod._async_add_selects(
            hass, added.extend, *WHO, "F", "u", EVERY,
            # With a local mode, export settings are the only cloud read.
            local_host=None if kind == "mode" else "10.0.0.5",
        )
        entity = added[1 if kind == "export" else 0]
    elif kind == "limit":
        await number_mod._async_add_numbers(hass, added.extend, *WHO, "F", "u", EVERY, 10.0)
        entity = added[0]
    else:
        client, coordinator = await switch_mod._async_build(hass, *WHO, EVERY)
        await coordinator.async_refresh()
        entity = switch_mod.SmartCircuitSwitch(coordinator, client, "F", "u", "c", [0])
    entity.async_write_ha_state = lambda: None
    assert entity.available
    return hass, gateway, entity


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def poll_waiting(gateway, entity):
    """Start a scheduled poll and return it once its request is out."""
    gateway.answer.clear()
    held = gateway.held
    poll = asyncio.create_task(entity.coordinator._handle_refresh_interval())
    await settle()
    assert gateway.held == held + 1
    return poll


@pytest.mark.parametrize("cloud_down", [False, True])
def test_a_local_mode_change_during_a_poll_is_not_overwritten(monkeypatch, cloud_down):
    async def scenario():
        hass, gateway, entity = await build(monkeypatch, "local mode")
        poll = await poll_waiting(gateway, entity)
        await entity.async_select_option("emergency_backup")
        assert entity.current_option == "emergency_backup"
        gateway.cloud_down = cloud_down
        reads = gateway.reads
        gateway.answer.set()
        await poll
        assert entity.current_option == "emergency_backup", "the poll read the mode before the change"
        await hass.async_block_till_done()
        assert gateway.reads > reads, "the refresh asked for by the change was dropped"
        assert (entity.current_option, entity.available) == ("emergency_backup", True)
        await entity.coordinator.async_shutdown()

    run(scenario())


def test_mode_changes_in_a_row_share_one_refresh(monkeypatch):
    async def scenario():
        hass, gateway, entity = await build(monkeypatch, "local mode")
        poll = await poll_waiting(gateway, entity)
        for option in ("emergency_backup", "time_of_use", "emergency_backup"):
            await entity.async_select_option(option)
        reads = gateway.reads
        gateway.answer.set()
        await poll
        await hass.async_block_till_done()
        assert (entity.current_option, gateway.reads) == ("emergency_backup", reads + 1)
        await entity.async_select_option("time_of_use")
        await hass.async_block_till_done()
        assert gateway.reads == reads + 2, "a later change still gets its own"
        await entity.coordinator.async_shutdown()

    run(scenario())


@pytest.mark.parametrize(("kind", "option"), [("mode", "emergency_backup"), ("export", "no_export")])
def test_a_cloud_change_during_a_poll_is_not_overwritten(monkeypatch, kind, option):
    async def scenario():
        hass, gateway, entity = await build(monkeypatch, kind)
        entity.coordinator.async_add_listener(lambda: None)
        poll = await poll_waiting(gateway, entity)
        # Hold only the poll, not the read before the write.
        waiting, gateway.answer = gateway.answer, asyncio.Event()
        gateway.answer.set()
        await entity.async_select_option(option)
        waiting.set()
        await poll
        assert entity.current_option == option
        await hass.async_block_till_done()
        assert entity.current_option == option
        assert entity.coordinator._unsub_refresh, "the next poll is scheduled"
        await entity.coordinator.async_shutdown()

    run(scenario())


WRITES = {
    "circuit": lambda e: e.async_turn_on(),
    "limit": lambda e: e.async_set_native_value(3.0),
}


def shown(entity):
    return entity.is_on if hasattr(entity, "is_on") else entity.native_value


@pytest.mark.parametrize("kind", WRITES)
@pytest.mark.parametrize("poll_first", [True, False], ids=["poll first", "write first"])
def test_a_write_during_a_poll_then_a_failed_read_is_unavailable(monkeypatch, kind, poll_first):
    """Whichever of the two started first, the poll may have the old state."""

    async def scenario():
        hass, gateway, entity = await build(monkeypatch, kind)
        coordinator = entity.coordinator

        before, read = coordinator.data, coordinator._read
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_old_state():
            started.set()
            await release.wait()
            return before

        coordinator._read = slow_old_state
        gateway.finish_write.clear()
        if poll_first:
            poll = asyncio.create_task(coordinator._handle_refresh_interval())
            await started.wait()
            write = asyncio.create_task(WRITES[kind](entity))
        else:
            write = asyncio.create_task(WRITES[kind](entity))
            await settle()
            poll = asyncio.create_task(coordinator._handle_refresh_interval())
            await started.wait()
        await settle()
        # Down before the write ends, so a circuit cannot be read back either.
        gateway.cloud_down = True
        gateway.finish_write.set()
        await settle()
        coordinator._read = read
        release.set()
        await poll
        if kind == "circuit":
            with pytest.raises(HomeAssistantError, match="may have worked"):
                await write
        else:
            await write
        await hass.async_block_till_done()
        assert not entity.available, f"shows {shown(entity)}, the state from before the write"
        await coordinator.async_shutdown()

    run(scenario())


def test_a_circuit_change_during_a_poll_is_not_overwritten(monkeypatch):
    """The state read back after the change wins over the older poll."""

    async def scenario():
        hass, gateway, entity = await build(monkeypatch, "circuit")
        entity.coordinator.async_add_listener(lambda: None)
        poll = await poll_waiting(gateway, entity)
        waiting, gateway.answer = gateway.answer, asyncio.Event()
        gateway.answer.set()
        await entity.async_turn_on()
        assert entity.is_on is True
        waiting.set()
        await poll
        await hass.async_block_till_done()
        assert (entity.is_on, entity.available) == (True, True)
        assert entity.coordinator._unsub_refresh, "the next poll is scheduled"
        await entity.coordinator.async_shutdown()

    run(scenario())


@pytest.mark.parametrize("kind", WRITES)
def test_a_write_that_failed_during_a_poll_is_read_back(monkeypatch, kind):
    """It may have worked. The poll cannot tell, so another read has to."""

    async def scenario():
        hass, gateway, entity = await build(monkeypatch, kind)
        old = shown(entity)
        poll = await poll_waiting(gateway, entity)
        waiting, gateway.answer = gateway.answer, asyncio.Event()
        gateway.answer.set()
        gateway.write_error = httpx.ReadTimeout("")
        with pytest.raises(HomeAssistantError):
            await WRITES[kind](entity)
        waiting.set()
        await poll
        await hass.async_block_till_done()
        assert entity.available and shown(entity) != old
        await entity.coordinator.async_shutdown()

    run(scenario())
