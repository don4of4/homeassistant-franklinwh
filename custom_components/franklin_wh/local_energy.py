"""Today's energy totals from the aGate itself, over its local protocol.

They are the numbers the cloud reports, a few minutes sooner and without the
internet. A Local entry gets them from here only. A Local + Cloud entry falls
back to the cloud's values while the aGate does not answer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import (
    api as franklinwh,
    describe_exception,
    entry_gateway,
    entry_prefix,
    get_local_gateway,
    on_device,
)
from .local import LocalGatewayError

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=60)
# For an aGate that has never answered, which may not offer this at all.
RETRY_INTERVAL = timedelta(minutes=30)
TIME_LIMIT = 10  # seconds for one read; leaves a start-up time for the cloud
# How long lower totals are held back before they count as a new day. After a
# mode change one aGate returned zeros for two and a half minutes, and Home
# Assistant would count the whole day again when the real totals came back.
CONFIRM_NEW_DAY = 600  # seconds

SENSOR_CLASSES = (
    "HomeUseSensor",
    "GridImportSensor",
    "GridExportSensor",
    "SolarEnergySensor",
    "BatteryChargeSensor",
    "BatteryDischargeSensor",
    "GeneratorUseSensor",
    "GeneratorEnergySensor",
)


def to_stats(flow: dict[str, Any]) -> franklinwh.Stats:
    """Convert a power-flow reply to what the cloud reports.

    Power is in W here. The totals have more digits, such as 59.87109375, where
    the cloud says 59.871.
    """
    if not any(flow[key] for key in ("soc", "p_load", "kwh_load", "kwh_uti_in", "kwh_sun")):
        raise ValueError("the aGate returned only zeros")
    return franklinwh.Stats(
        franklinwh.Current(
            solar_production=flow["p_sun"] / 1000,
            generator_production=flow["p_gen"] / 1000,
            generator_enabled=flow["genStat"] > 1,
            battery_use=flow["p_fhp"] / 1000,
            grid_use=flow["p_uti"] / 1000,
            home_load=flow["p_load"] / 1000,
            battery_soc=flow["soc"],
            switch_1_load=None,
            switch_2_load=None,
            v2l_use=None,
            # Its offgridreason does not have the meaning it has in the cloud.
            grid_status=None,
        ),
        franklinwh.Totals(
            battery_charge=round(flow["kwh_fhp_chg"], 3),
            battery_discharge=round(flow["kwh_fhp_di"], 3),
            grid_import=round(flow["kwh_uti_in"], 3),
            grid_export=round(flow["kwh_uti_out"], 3),
            solar=round(flow["kwh_sun"], 3),
            generator=round(flow["kwh_gen"], 3),
            home_use=round(flow["kwh_load"], 3),
            switch_1_use=None,
            switch_2_use=None,
            v2l_export=None,
            v2l_import=None,
        ),
    )


async def add_local_energy(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    cloud: Callable[[], Awaitable[franklinwh.Stats | None]] | None = None,
) -> None:
    """Add the energy sensors. `cloud` returns its current values, if it has any."""
    from . import sensor  # noqa: PLC0415 - it imports this module

    local = get_local_gateway(hass, entry.data[CONF_HOST], entry_gateway(entry))
    steady = sensor.SteadyTotals(confirm_new_day=CONFIRM_NEW_DAY)

    async def update() -> franklinwh.Stats:
        try:
            async with asyncio.timeout(TIME_LIMIT):
                stats = to_stats(await local.power_flow())
        except (LocalGatewayError, TimeoutError, KeyError, TypeError, ValueError) as err:
            reason = describe_exception(err)
            _LOGGER.debug("Local energy read failed (%s)", reason)
            stats = await cloud() if cloud else None
            if stats is None:
                if coordinator.data is None and not cloud:
                    coordinator.update_interval = RETRY_INTERVAL
                raise UpdateFailed(f"Could not read the energy totals: {reason}") from err
        coordinator.update_interval = UPDATE_INTERVAL
        return steady.apply(stats)

    coordinator = DataUpdateCoordinator[franklinwh.Stats](
        hass,
        _LOGGER,
        config_entry=entry,
        name="franklinwh_local_energy",
        update_method=update,
        update_interval=UPDATE_INTERVAL,
        always_update=False,
    )
    if cloud is None:
        # Not an error for an aGate that does not offer this. The first failure
        # is only logged if there was a success before it.
        coordinator.last_update_success = False
    await coordinator.async_refresh()

    added = False

    @callback
    def add() -> None:
        nonlocal added
        if added or (cloud is None and coordinator.data is None):
            return
        added = True
        unique_id = entry.data.get("serial") or entry.data.get("gateway_id")
        async_add_entities(
            on_device(
                entry,
                [
                    getattr(sensor, name)(coordinator, entry_prefix(entry), unique_id)
                    for name in SENSOR_CLASSES
                ],
            )
        )

    # The listener also keeps the polling going until there are entities.
    entry.async_on_unload(coordinator.async_add_listener(add))
    add()
