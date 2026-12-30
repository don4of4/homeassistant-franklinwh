"""Switch platform for FranklinWH smart circuits."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

import voluptuous as vol

from homeassistant.components.switch import (
    PLATFORM_SCHEMA as SWITCH_PLATFORM_SCHEMA,
    SwitchEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ID,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SWITCHES,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, PlatformNotReady
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import api as franklinwh
from . import cloud, describe_exception, entry_gateway, entry_prefix, on_device

_LOGGER = logging.getLogger(__name__)

# Cloud polling for switch state. Matches select/number: the API is rate
# limited, and a toggle refreshes immediately anyway.
DEFAULT_UPDATE_INTERVAL = 300
CIRCUIT_COUNT = 3

# One circuit at a time, see cloud.one_at_a_time(). Older Home Assistant versions
# do not apply this to every way of calling an action, hence the lock as well.
PARALLEL_UPDATES = 1

# Waits between the reads that check a change. The relay takes 3 to 5 seconds
# and the reported state up to 30 (richo/homeassistant-franklinwh#62).
CONFIRM_DELAYS = (1, 2, 3, 4, 5, 5, 5)  # seconds
CONFIRM_LIMIT = 28  # seconds, reads included

PLATFORM_SCHEMA = SWITCH_PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_ID): cv.string,
        vol.Required(CONF_NAME): cv.string,
        vol.Required(CONF_SWITCHES): cv.ensure_list(vol.In([1, 2, 3])),
        vol.Optional("use_sn", default=False): cv.boolean,
        vol.Optional("prefix", default=False): cv.string,
        vol.Optional(
            "update_interval", default=DEFAULT_UPDATE_INTERVAL
        ): cv.time_period,
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up one grouped switch from YAML (legacy)."""
    # TODO(richo) why does it string the default value
    unique_id = config[CONF_ID] if config["use_sn"] and config["use_sn"] != "False" else None
    prefix = config["prefix"] if config["prefix"] and config["prefix"] != "False" else "FranklinWH"
    indices = [n - 1 for n in config[CONF_SWITCHES]]

    client, coordinator = await _async_build(
        hass, config[CONF_USERNAME], config[CONF_PASSWORD], config[CONF_ID],
        config["update_interval"],
    )
    await coordinator.async_refresh()
    async_add_entities(
        [SmartCircuitSwitch(coordinator, client, prefix, unique_id, config[CONF_NAME], indices)]
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one switch per smart circuit from a config entry.

    __init__.py forwards SWITCH only for connection_type "cloud" and "both".
    Circuits are named from the gateway (Sw1Name..Sw3Name). When the gateway
    reports circuits 1 and 2 as merged they act as one, so they get one entity;
    the client refuses to set them to different values.
    """
    client, coordinator = await _async_build(
        hass,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry_gateway(entry),
        timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        config_entry=entry,
    )
    unique_id = entry.data.get("serial") or entry.data.get("gateway_id") or None
    # Side by side: one after the other could exceed the 60 seconds Home
    # Assistant waits for a platform.
    layout, _ = await asyncio.gather(
        _async_read_circuit_layout(client),
        coordinator.async_refresh(),
        return_exceptions=True,
    )
    if isinstance(layout, BaseException):
        # Do not guess: separate switches for circuits that are merged would
        # come with their own entity ids and could never be used.
        raise PlatformNotReady(
            f"Could not read the smart circuits ({describe_exception(layout)})"
        ) from layout
    prefix = entry_prefix(entry)
    async_add_entities(
        on_device(
            entry,
            [
                SmartCircuitSwitch(coordinator, client, prefix, unique_id, name, indices)
                for name, indices in layout
            ],
        )
    )


async def _async_read_circuit_layout(client) -> list[tuple[str, list[int]]]:
    """Return (name, indices) per entity, using the gateway's circuit names."""
    status = await cloud.read_cloud(client._switch_status)
    names = [
        status.get(f"Sw{n}Name") or f"Smart Circuit {n}" for n in range(1, CIRCUIT_COUNT + 1)
    ]
    if status.get("SwMerge") == 1:
        return [(f"{names[0]} + {names[1]}", [0, 1]), (names[2], [2])]
    return [(name, [i]) for i, name in enumerate(names)]


async def _async_build(hass, username, password, gateway, update_interval, config_entry=None):
    """Shared client + coordinator for both setup paths. The caller refreshes."""
    from . import get_shared_client  # noqa: PLC0415

    client = await get_shared_client(hass, username, password, gateway)

    coordinator = cloud.CloudCoordinator[franklinwh.SwitchState](
        hass,
        _LOGGER,
        config_entry=config_entry,
        name="franklinwh_switches",
        label="FranklinWH switch state",
        read=lambda: cloud.read_cloud(client.get_smart_switch_state),
        update_interval=update_interval,
    )
    return client, coordinator


def _has_schedule(status: dict, index: int) -> bool:
    """Whether a time schedule is active on the circuit."""
    slots = status.get(f"Sw{index + 1}TimeEn")
    return any(slots) if isinstance(slots, list) else bool(slots)


class SmartCircuitSwitch(
    CoordinatorEntity[DataUpdateCoordinator[franklinwh.SwitchState]], SwitchEntity
):
    """One or more smart circuits toggled together."""

    def __init__(self, coordinator, client, prefix, unique_id, name, indices) -> None:
        """Initializer."""
        super().__init__(coordinator)
        self._client = client
        self._indices = list(indices)
        self._attr_name = f"{prefix} {name}"
        if unique_id:
            self._attr_has_entity_name = True
            slug = "_".join(str(i + 1) for i in self._indices)
            self._attr_unique_id = f"{unique_id}_smart_circuit_{slug}"

    @property
    def available(self) -> bool:
        """Entity is available when the coordinator has data."""
        return self.coordinator.last_update_success and self.coordinator.data is not None

    @property
    def is_on(self) -> bool | None:
        """On when every grouped circuit is on; None when they disagree."""
        state = self.coordinator.data
        if state is None:
            return None
        values = [state[i] for i in self._indices]
        if all(values):
            return True
        if all(v is False for v in values):
            return False
        return None

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the circuit(s) on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the circuit(s) off."""
        await self._async_set(False)

    async def _async_set(self, value: bool) -> None:
        # None means "leave unchanged", so only our circuits are touched.
        desired: list[bool | None] = [None] * CIRCUIT_COUNT
        for i in self._indices:
            desired[i] = value
        async with cloud.one_at_a_time(self._client, "circuits"):
            async with self.coordinator.write(f"turn {'on' if value else 'off'} the circuit"):
                await self._client.set_smart_switch_state(franklinwh.SwitchState(desired))
                state = await self._async_read_back(value)
            self.coordinator.confirmed(state)

    async def _async_read_back(self, value: bool) -> franklinwh.SwitchState:
        """Return the circuit states once ours is `value`; raise if it never is.

        The gateway acknowledges a change before, and even without, applying it.
        """
        status: dict | None = None
        problem = ""
        try:
            async with asyncio.timeout(CONFIRM_LIMIT):
                for delay in CONFIRM_DELAYS:
                    await asyncio.sleep(delay)
                    try:
                        latest = await self._client.get_circuit_settings(probe=False)
                        state = await self._client.get_smart_switch_state(latest)
                    except Exception as err:  # noqa: BLE001 - any bad reply: ask again
                        problem = describe_exception(err)
                        continue
                    status = latest
                    if all(state[i] is value for i in self._indices):
                        return state
        except TimeoutError:
            problem = problem or "no answer in time"
        word = "on" if value else "off"
        if status is None:
            raise HomeAssistantError(
                f"The gateway accepted the command to turn {word} the circuit, but its "
                f"state could not be read back ({problem}). It may have worked."
            )
        message = (
            f"The gateway accepted the command to turn {word} the circuit, "
            "but the circuit did not change."
        )
        if any(_has_schedule(status, i) for i in self._indices):
            message += (
                " A time schedule is active on this circuit, which may be the reason."
                " You can turn the schedule off in the FranklinWH app."
            )
        raise HomeAssistantError(message)
