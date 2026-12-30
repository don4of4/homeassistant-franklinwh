"""A Home Assistant to click around in, on a simulated house. See demo.sh."""

import asyncio
import math
import pathlib
import sys

from homeassistant import bootstrap, runner

ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import house as simulated  # noqa: E402

CONFIG = pathlib.Path("/config")


async def live(house):
    """Let the sun shine and the battery follow; a day lasts 24 minutes."""
    minute = 10 * 60
    while True:
        await asyncio.sleep(1)
        minute += 1
        if minute % 1440 == 0:
            house.new_day()
        sun = max(0.0, math.sin((minute % 1440 / 1440 - 0.25) * 2 * math.pi))
        house.solar = round(7 * sun, 3)
        house.load = round(1.8 + math.sin(minute / 37) + 0.6 * math.sin(minute / 7), 3)
        spare = house.load - house.solar
        full, empty = house.soc >= 100, house.soc <= house.profile()["soc"]
        if (spare < 0 and full) or (spare > 0 and empty):
            spare = 0.0
        house.battery = round(max(-10.0, min(10.0, spare)), 3)
        house.soc = round(max(0.0, min(100.0, house.soc - house.battery / 60 / 27.2 * 100)), 3)
        for name, power in {
            "kwh_sun": house.solar, "kwh_load": house.load,
            "kwh_uti_in": max(house.grid, 0), "kwh_uti_out": max(-house.grid, 0),
            "kwh_fhp_di": max(house.battery, 0), "kwh_fhp_chg": max(-house.battery, 0),
        }.items():
            house.totals[name] = round(house.totals[name] + power / 60, 6)


async def main():
    house = simulated.House()
    from homeassistant.helpers import httpx_client

    from custom_components.franklin_wh import api, modbus

    httpx_client.create_async_httpx_client = house.connect
    api.HttpClientFactory.set_client_factory(house.connect)
    async with house.listen(modbus.DEFAULT_PORT, 9000):
        hass = await bootstrap.async_setup_hass(
            runner.RuntimeConfig(config_dir=str(CONFIG), skip_pip=True)
        )
        if hass is None:
            sys.exit("Home Assistant did not start")
        if not hass.config_entries.async_entries("franklin_wh"):
            flows = hass.config_entries.flow
            flow = await flows.async_init("franklin_wh", context={"source": "user"})
            for answer in (
                {"connection_type": "both"},
                {"host": "127.0.0.1"},
                {"username": simulated.USER, "password": simulated.PASSWORD},
            ):
                flow = await flows.async_configure(flow["flow_id"], answer)
            if flow["type"] != "create_entry":
                sys.exit(f"The set-up dialog stopped: {flow}")
        life = asyncio.create_task(live(house))
        print("\nOpen http://localhost:8123 and sign in as demo / demo.\n", flush=True)
        try:
            await hass.async_run()
        finally:
            life.cancel()


asyncio.run(main())
