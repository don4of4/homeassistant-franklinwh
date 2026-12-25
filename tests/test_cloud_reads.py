"""One slow reply must not take a control offline or stop an automation (issue #7)."""

import asyncio
from datetime import timedelta
import logging

import httpx
import pytest
from conftest import FakeCoordinator, run
from fake_cloud import reply

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from custom_components.franklin_wh import api
from custom_components.franklin_wh import cloud
from custom_components.franklin_wh import number as number_mod
from custom_components.franklin_wh import select as select_mod
from custom_components.franklin_wh import switch as switch_mod


def times_out(times=None, path=""):
    """Override that times out: for the first `times` matching requests, or always."""
    left = [times]

    def override(request):
        if path not in request.url.path or left[0] == 0:
            return None
        if left[0] is not None:
            left[0] -= 1
        raise httpx.ReadTimeout("")

    return override


def coordinator(hass, read):
    return cloud.CloudCoordinator(
        hass, logging.getLogger("test"), config_entry=None, name="t", label="thing",
        read=read, update_interval=timedelta(seconds=300),
    )


def test_the_default_client_waits_longer_than_httpx_does(monkeypatch):
    seen = {}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: seen.update(kwargs))
    api.HttpClientFactory.default_get_client()
    assert seen["timeout"] == api.DEFAULT_TIMEOUT
    assert api.DEFAULT_TIMEOUT.read == 20 and api.DEFAULT_TIMEOUT.connect == 10


def test_home_assistants_client_gets_the_same_timeout(cloud_server, ha_client_options):
    from custom_components.franklin_wh import get_shared_client

    cloud_server()  # restores the client factory afterwards

    async def scenario():
        hass = HomeAssistant("/tmp")
        client = await get_shared_client(hass, "user@example.com", "pw", "GW123")
        client.fetcher.get_client()  # what a login uses

    run(scenario())
    assert [o["timeout"] for o in ha_client_options] == [api.DEFAULT_TIMEOUT] * 2


def test_controls_survive_two_timeouts_in_one_poll(cloud_server):
    """Each platform's own setup, against a server that times out twice."""

    async def scenario(setup):
        server = cloud_server()
        added = []
        hass = HomeAssistant("/tmp")
        from custom_components.franklin_wh import DOMAIN

        hass.data[DOMAIN] = {"client_GW123": server.client()}
        await hass.data[DOMAIN]["client_GW123"].get_export_settings()  # logged in
        server.override = times_out(2)
        await setup(hass, added.extend)
        assert added and all(e.available for e in added), added

    every = timedelta(seconds=300)
    who = ("user@example.com", "pw", "GW123")
    run(scenario(lambda h, add: number_mod._async_add_numbers(h, add, *who, "F", "u", every, 10.0)))
    run(scenario(lambda h, add: select_mod._async_add_selects(h, add, *who, "F", "u", every)))

    async def switches(hass, add):
        client, coord = await switch_mod._async_build(hass, *who, every)
        await coord.async_refresh()
        add([switch_mod.SmartCircuitSwitch(coord, client, "F", "u", "c", [0])])

    run(scenario(switches))


def test_a_hung_request_ends_at_the_time_limit():
    async def hang():
        await asyncio.sleep(60)

    with pytest.raises(TimeoutError) as err:
        run(cloud.read_cloud(hang, limit=0.02))
    assert "no answer" in str(err.value)


def test_the_time_limit_reports_the_failure_before_it():
    calls = []

    async def fail_then_hang():
        calls.append(1)
        if len(calls) == 1:
            raise api.InvalidDataException("null result")
        await asyncio.sleep(60)

    with pytest.raises(api.InvalidDataException):
        run(cloud.read_cloud(fail_then_hang, limit=0.05))


def test_the_time_limit_leaves_room_before_home_assistant_gives_up():
    from homeassistant.helpers import entity_platform

    assert cloud.TIME_LIMIT <= entity_platform.SLOW_SETUP_MAX_WAIT - 10


def test_a_control_keeps_its_value_for_three_failed_polls_then_goes_unavailable():
    async def scenario():
        answers = ["on"]

        async def read():
            if not answers:
                raise httpx.ReadTimeout("")
            return answers.pop()

        c = coordinator(HomeAssistant("/tmp"), read)
        await c.async_refresh()
        seen = []
        for _ in range(4):
            await c.async_refresh()
            seen.append((c.data, c.last_update_success))
        assert seen == [("on", True)] * 3 + [("on", False)]
        answers += ["off"]
        await c.async_refresh()
        assert (c.data, c.last_update_success) == ("off", True)
        await c.async_refresh()
        assert c.last_update_success, "a good poll starts the count again"

    run(scenario())


def test_a_failed_read_after_a_write_does_not_show_the_old_state():
    async def scenario():
        answers = ["before"]

        async def read():
            if not answers:
                raise httpx.ReadTimeout("")
            return answers.pop()

        c = coordinator(HomeAssistant("/tmp"), read)
        await c.async_refresh()
        async with c.write("change it"):
            pass
        await c.async_refresh()
        assert not c.last_update_success

    run(scenario())


def test_a_refused_login_starts_reauthentication_instead_of_keeping_values():
    async def scenario():
        async def read():
            raise api.AccountLockedException("Incorrect password")

        c = coordinator(HomeAssistant("/tmp"), read)
        c.data = "on"
        with pytest.raises(ConfigEntryAuthFailed):
            await c._async_update_data()

    run(scenario())


def test_a_refused_login_leaves_a_locally_read_mode_alone(cloud_server):
    """The mode needs no login, so a wrong password must not stop its polling."""
    server = cloud_server(password="wrong")

    class Local:
        async def mode_list(self):
            return {"current_id": 7, "list": [{"id": 7, "scheduling_type": 1, "reserved_soc": 35}]}

    data = run(select_mod._read_mode_and_export(server.client(), Local(), {"export_mode": "no_export"}))
    assert (data["operating_mode"], data["export_mode"]) == ("time_of_use", "no_export")


def test_refresh_soon_does_not_make_the_caller_wait():
    async def scenario():
        release = asyncio.Event()
        reads = []

        async def read():
            reads.append(1)
            await release.wait()
            return "x"

        hass = HomeAssistant("/tmp")
        c = coordinator(hass, read)
        c.refresh_soon()
        assert reads == []
        release.set()
        await hass.async_block_till_done()
        assert reads == [1] and c.data == "x"
        await c.async_shutdown()

    run(scenario())


# -- writes ------------------------------------------------------------------


def bare(cls, client, data):
    entity = cls.__new__(cls)
    entity._client = client
    entity.async_write_ha_state = lambda: None
    entity.coordinator = FakeCoordinator(data)
    return entity


def every_write(client):
    mode = bare(select_mod.OperatingModeSelect, client, {"operating_mode": "time_of_use"})
    export = bare(select_mod.ExportModeSelect, client, {"export_mode": "solar_only"})
    limit = bare(number_mod.ExportLimitNumber, client, {})
    limit._attr_native_max_value = 10.0
    circuit = bare(switch_mod.SmartCircuitSwitch, client, None)
    circuit._indices = [0]
    return {
        "mode": lambda: mode.async_select_option("emergency_backup"),
        "export": lambda: export.async_select_option("no_export"),
        "limit": lambda: limit.async_set_native_value(5.0),
        "circuit": lambda: circuit.async_turn_on(),
    }


@pytest.mark.parametrize("name", ["mode", "export", "limit", "circuit"])
def test_a_permanent_timeout_is_a_readable_error(cloud_server, name):
    """A raw httpx.ReadTimeout has no text at all."""
    server = cloud_server(override=times_out())
    with pytest.raises(HomeAssistantError) as err:
        run(every_write(server.client())[name]())
    assert "ReadTimeout" in str(err.value)


@pytest.mark.parametrize(
    ("name", "path"),
    [("mode", "updateTouMode"), ("export", "setPowerControlV2"), ("limit", "setPowerControlV2")],
)
def test_a_write_that_times_out_is_not_repeated(cloud_server, name, path):
    server = cloud_server(override=times_out(path=path))
    with pytest.raises(HomeAssistantError) as err:
        run(every_write(server.client())[name]())
    assert "may still have been applied" in str(err.value)
    assert server.requests.count(path) == 1


def test_a_mode_change_survives_slow_reads_before_it(cloud_server):
    server = cloud_server()

    async def scenario():
        client = server.client()
        await client.get_export_settings()
        server.override = times_out(2)
        await every_write(client)["mode"]()

    run(scenario())
    assert server.requests.count("updateTouMode") == 1


def test_a_rejected_export_write_is_a_readable_error(cloud_server):
    server = cloud_server(
        override=lambda r: reply(code=500, message="busy") if "setPowerControlV2" in r.url.path else None
    )
    with pytest.raises(HomeAssistantError) as err:
        run(every_write(server.client())["export"]())
    assert "busy" in str(err.value)
