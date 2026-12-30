"""A circuit switched in the FranklinWH app shows up with the next poll (issue #6)."""

import asyncio
from datetime import timedelta

from conftest import run
from test_newer_circuits import NewerGateway, actions

from homeassistant.core import HomeAssistant

import custom_components.franklin_wh as integration
from custom_components.franklin_wh import switch as switch_mod


def test_a_change_made_in_the_app_is_shown_by_the_next_poll(cloud_server, monkeypatch):
    gateway = NewerGateway(merge=(1, 2), actions=(1, 1, 1))
    server = cloud_server(override=lambda r: gateway(r) if r.headers.get("loginToken") else None)

    async def scenario():
        hass = HomeAssistant("/tmp")
        client = server.client()
        await client.get_home_gateway_list()  # logs in

        async def shared(*args):
            return client

        monkeypatch.setattr(integration, "get_shared_client", shared)
        _, coordinator = await switch_mod._async_build(
            hass, "user@example.com", "pw", "GW123", timedelta(seconds=0.2)
        )
        await coordinator.async_refresh()
        entity = switch_mod.SmartCircuitSwitch(coordinator, client, "F", "SN", "Wallbox", [0, 1])
        shown = asyncio.Queue()
        entity.async_write_ha_state = lambda: shown.put_nowait(entity.is_on)
        stop = coordinator.async_add_listener(entity._handle_coordinator_update)
        try:
            await entity.async_turn_on()
            assert actions(gateway.sent_newer[0]) == [2, 2, 1]
            for in_app in (1, 2):
                for circuit in gateway.block["smartSwitch"][:2]:
                    circuit["openAction"] = in_app
                async with asyncio.timeout(20):
                    # A poll may repeat the state from before the change.
                    while await shown.get() is not (in_app == 2):
                        pass
        finally:
            stop()
            await coordinator.async_shutdown()
            await hass.async_stop(force=True)

    run(scenario())
    assert len(gateway.sent_newer) == 1, "reading never writes"
