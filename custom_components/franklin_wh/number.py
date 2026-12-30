"""Number platform for the FranklinWH grid export limit and the battery reserves."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import NamedTuple

import voluptuous as vol

from homeassistant.components.number import (
    PLATFORM_SCHEMA as NUMBER_PLATFORM_SCHEMA,
    NumberEntity,
    NumberMode,
)
from homeassistant.const import (
    CONF_ID,
    CONF_PASSWORD,
    CONF_USERNAME,
    PERCENTAGE,
    UnitOfPower,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from . import (
    api as franklinwh,
    cloud,
    describe_exception,
    entry_gateway,
    entry_prefix,
    on_device,
)
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_UPDATE_INTERVAL = 300
DEFAULT_MAX_EXPORT_KW = 10.0
# Pauses before each look at whether a new reserve has been taken over.
CONFIRM_DELAYS = (1, 2, 4, 8)  # seconds


PLATFORM_SCHEMA = NUMBER_PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_ID): cv.string,
        vol.Optional("use_sn", default=False): cv.boolean,
        vol.Optional("prefix", default=False): cv.string,
        vol.Optional(
            "update_interval", default=DEFAULT_UPDATE_INTERVAL
        ): cv.time_period,
        vol.Optional("max_export_kw", default=DEFAULT_MAX_EXPORT_KW): vol.Coerce(float),
    }
)


async def _read_export_settings(client) -> tuple[str | None, float | None]:
    """Read the current grid export mode and limit from the API.

    Returns (export_mode, limit_kw) where export_mode is None if the gateway
    reports one we do not know, and limit_kw is None for unlimited.
    """
    settings = await client.get_export_settings()
    mode = settings.mode.name.lower() if settings.mode else None
    return mode, settings.limit_kw


async def _write_export_limit(client, coordinator, limit_kw: float | None) -> None:
    """Write the grid export power limit, preserving the current export mode."""
    async with cloud.one_at_a_time(client, "export"):
        try:
            settings = await cloud.read_cloud(client.get_export_settings)
        except Exception as err:
            raise HomeAssistantError(
                "Cannot set the export limit: the current export mode could not be "
                f"read ({describe_exception(err)}), and it has to be sent along."
            ) from err
        if settings.mode is None:
            raise HomeAssistantError(
                "Cannot set the export limit: the gateway reports an export mode this "
                "integration does not know, and it has to be sent along. Choose an "
                "export mode first."
            )
        if settings.mode.name == "NO_EXPORT":
            if limit_kw == 0:
                return  # what this mode already does
            # The gateway keeps no limit in this mode, so it would be lost.
            raise HomeAssistantError(
                "Cannot set the export limit while the export mode is no_export. "
                "Choose another export mode first, then set the limit."
            )
        async with coordinator.write("set the export limit"):
            await client.set_export_settings(settings.mode, limit_kw)


class Reserve(NamedTuple):
    """A mode's reserve SOC and the range the gateway allows for it, in percent."""

    soc: float
    lowest: float = 0.0
    highest: float = 100.0


def _reserve(profile: dict) -> Reserve:
    """Read one mode's reserve; without a usable range it is 0 to 100%."""
    soc = float(profile["soc"])
    try:
        lowest, highest = float(profile["minSoc"]), float(profile["maxSoc"])
    except (KeyError, TypeError, ValueError):
        return Reserve(soc)
    return Reserve(soc, lowest, highest) if 0 <= lowest < highest <= 100 else Reserve(soc)


async def _read_reserves(client) -> dict[str, Reserve]:
    """Return {operating mode: reserve} for the reserves that can be changed.

    The gateway marks those with editSocFlag; the one for Emergency Backup is
    always 100%. A reserve without the flag is left out rather than guessed at.
    """
    profiles = (await client.get_tou_settings())["profiles"]
    return {
        name: _reserve(profile)
        for work_mode, name in franklinwh.WORK_MODE_TO_NAME.items()
        if (profile := profiles.get(work_mode))
        and profile.get("editSocFlag")
        and profile.get("soc") is not None
    }


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the number platform."""
    username: str = config[CONF_USERNAME]
    password: str = config[CONF_PASSWORD]
    gateway: str = config[CONF_ID]
    update_interval: timedelta = config["update_interval"]
    max_export_kw: float = config["max_export_kw"]

    # TODO(richo) why does it string the default value
    if config["use_sn"] and config["use_sn"] != "False":
        unique_id = gateway
    else:
        unique_id = None

    # TODO(richo) why does it string the default value
    if config["prefix"] and config["prefix"] != "False":
        prefix = config["prefix"]
    else:
        prefix = "FranklinWH"

    await _async_add_numbers(
        hass, async_add_entities, username, password, gateway,
        prefix, unique_id, update_interval, max_export_kw,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up cloud-backed numbers from a config entry.

    __init__.py forwards NUMBER only for connection_type "cloud" and "both".
    max_export_kw is not collected by the config flow, so the platform default
    is used; it only bounds the slider, not the device.
    """
    await _async_add_numbers(
        hass,
        async_add_entities,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry_gateway(entry),
        entry_prefix(entry),
        # Cloud-only entries carry gateway_id but no serial, so falling back
        # keeps entities registry-tracked (renameable, assignable to an area)
        # instead of silently unique_id-less.
        entry.data.get("serial") or entry.data.get("gateway_id") or None,
        timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        DEFAULT_MAX_EXPORT_KW,
        config_entry=entry,
    )


async def _async_add_numbers(
    hass: HomeAssistant,
    async_add_entities: AddEntitiesCallback,
    username: str,
    password: str,
    gateway: str,
    prefix: str,
    unique_id: str | None,
    update_interval: timedelta,
    max_export_kw: float,
    config_entry: ConfigEntry | None = None,
) -> None:
    """Build the cloud client, coordinator and number entities.

    Shared by the YAML platform and the config entry so the two cannot drift.
    """
    from . import get_shared_client  # noqa: PLC0415

    client = await get_shared_client(hass, username, password, gateway)

    async def _read() -> dict:
        export_mode, export_limit_kw = await cloud.read_cloud(
            lambda: _read_export_settings(client)
        )
        return {"export_mode": export_mode, "export_limit_kw": export_limit_kw}

    coordinator = cloud.CloudCoordinator[dict](
        hass,
        _LOGGER,
        config_entry=config_entry,
        name="franklinwh_export_limit",
        label="FranklinWH export settings",
        read=_read,
        update_interval=update_interval,
    )

    reserves = cloud.CloudCoordinator[dict[str, Reserve]](
        hass,
        _LOGGER,
        config_entry=config_entry,
        name="franklinwh_reserves",
        label="FranklinWH reserve settings",
        read=lambda: cloud.read_cloud(lambda: _read_reserves(client)),
        update_interval=update_interval,
    )

    # Side by side: one after the other could exceed the 60 seconds Home
    # Assistant waits for a platform.
    await asyncio.gather(coordinator.async_refresh(), reserves.async_refresh())

    async_add_entities(
        on_device(
            config_entry,
            [ExportLimitNumber(coordinator, prefix, unique_id, client, max_export_kw)],
        )
    )

    added: set[str] = set()

    @callback
    def add_new_reserves() -> None:
        new = [mode for mode in reserves.data or {} if mode not in added]
        added.update(new)
        if new:
            async_add_entities(
                on_device(
                    config_entry,
                    [ModeReserveNumber(reserves, prefix, unique_id, client, mode) for mode in new],
                )
            )

    # Also after later reads: the first one may fail, and a mode can be added
    # in the FranklinWH app. The listener is what keeps the polling going until
    # there is an entity.
    stop = reserves.async_add_listener(add_new_reserves)
    if config_entry is not None:
        config_entry.async_on_unload(stop)
    add_new_reserves()


class ExportLimitNumber(
    CoordinatorEntity[DataUpdateCoordinator[dict]], NumberEntity
):
    """Number entity for the FranklinWH grid export power limit.

    Sets the maximum power (kW) that can be exported to the grid. The top of
    the range means "no limit", in both directions, so it cannot be set as a
    real cap. Do not raise the default maximum: automations that send 10 to
    remove the limit would then set a 10 kW cap. The export mode
    (solar_only / solar_and_apower / no_export) is preserved when only
    the limit is changed.
    """

    _attr_native_min_value = 0.0
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict],
        prefix: str,
        unique_id: str | None,
        client,
        max_export_kw: float,
    ) -> None:
        """Initializer."""
        super().__init__(coordinator)
        self._attr_name = f"{prefix} Export Limit"
        self._attr_native_max_value = max_export_kw
        self._client = client
        if unique_id:
            self._attr_has_entity_name = True
            self._attr_unique_id = unique_id + "_export_limit"

    @property
    def available(self) -> bool:
        """Entity is available when the coordinator has data."""
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
        )

    @property
    def native_value(self) -> float | None:
        """Return the current export limit in kW.

        Returns None (unknown) when the coordinator has no data, and
        native_max_value when the device reports unlimited (-1 / None)
        so the slider sits at the top of its range.
        """
        if not self.coordinator.data:
            return None
        limit = self.coordinator.data.get("export_limit_kw")
        if limit is None:
            # Unlimited — represent as the maximum slider value
            return self._attr_native_max_value
        return limit

    async def async_set_native_value(self, value: float) -> None:
        """Set the export power limit.

        A value at or above native_max_value is treated as unlimited
        (passes None to the API, which stores -1 / no cap).
        """
        if value >= self._attr_native_max_value:
            limit_kw = None  # unlimited
        else:
            limit_kw = value

        await _write_export_limit(self._client, self.coordinator, limit_kw)
        await self.coordinator.async_refresh()


class ModeReserveNumber(
    CoordinatorEntity[DataUpdateCoordinator[dict[str, Reserve]]], NumberEntity
):
    """The battery reserve SOC of one operating mode.

    Each mode keeps its own reserve. Changing one does not switch modes and
    does not touch the others, whichever mode is active.
    """

    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict[str, Reserve]],
        prefix: str,
        unique_id: str | None,
        client,
        mode: str,
    ) -> None:
        """Initializer."""
        super().__init__(coordinator)
        self._operating_mode = mode
        self._work_mode = next(
            number for number, name in franklinwh.WORK_MODE_TO_NAME.items() if name == mode
        )
        self._attr_name = f"{prefix} {mode.replace('_', ' ').title()} Reserve"
        self._client = client
        if unique_id:
            self._attr_has_entity_name = True
            self._attr_unique_id = f"{unique_id}_{mode}_reserve"

    @property
    def available(self) -> bool:
        """Unavailable too when the gateway no longer offers this reserve."""
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self._operating_mode in self.coordinator.data
        )

    @property
    def _reserve(self) -> Reserve | None:
        return (self.coordinator.data or {}).get(self._operating_mode)

    @property
    def native_value(self) -> float | None:
        """Return the mode's reserve in percent."""
        return self._reserve.soc if self._reserve else None

    @property
    def native_min_value(self) -> float:
        """Return the lowest reserve the gateway allows."""
        return self._reserve.lowest if self._reserve else 0.0

    @property
    def native_max_value(self) -> float:
        """Return the highest reserve the gateway allows."""
        return self._reserve.highest if self._reserve else 100.0

    async def async_set_native_value(self, value: float) -> None:
        """Set the mode's reserve; the gateway stays in its current mode."""
        soc = round(value)
        label = self._operating_mode.replace("_", " ")
        async with self.coordinator.write(f"set the {label} reserve"):
            await self._client.set_mode_reserve(self._work_mode, soc)
            reserves = await self._async_read_back(label, soc)
        self.coordinator.confirmed(reserves)

    async def _async_read_back(self, label: str, soc: int) -> dict[str, Reserve]:
        """Return all reserves once ours is `soc`; raise if it never is."""
        problem = ""
        for delay in CONFIRM_DELAYS:
            await asyncio.sleep(delay)
            try:
                reserves = await _read_reserves(self._client)
            except Exception as err:  # noqa: BLE001 - any bad reply: ask again
                problem = f"it could not be read back ({describe_exception(err)})"
                continue
            ours = reserves.get(self._operating_mode)
            if ours and ours.soc == soc:
                return reserves
            problem = f"it still reads {ours.soc}%" if ours else "it is no longer listed"
        raise HomeAssistantError(
            f"FranklinWH accepted {soc}% as the {label} reserve, but {problem}."
        )
