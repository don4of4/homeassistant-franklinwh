"""Sensor platform for FranklinWH."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import logging
import time

from . import api as franklinwh
import voluptuous as vol

from homeassistant.components.sensor import (
    PLATFORM_SCHEMA as SENSOR_PLATFORM_SCHEMA,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_ID,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    MAJOR_VERSION as HASS_MAJOR_VERSION,
    MINOR_VERSION as HASS_MINOR_VERSION,
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from . import describe_exception, entry_gateway, entry_prefix, on_device
from .cloud import READ_ATTEMPTS, read_cloud
from .local_energy import SENSOR_CLASSES as LOCAL_ENERGY_CLASSES, add_local_energy
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

_LOGGER = logging.getLogger(__name__)
DEFAULT_UPDATE_INTERVAL = 30
# Config-entry cloud polling. Deliberately slower than the YAML default of
# 30s: the cloud API is rate limited, and in hybrid mode it only serves the
# circuits and stands in for the aGate. Matches select.py/number.py.
CLOUD_ENTRY_UPDATE_INTERVAL = 300

PLATFORM_SCHEMA = SENSOR_PLATFORM_SCHEMA.extend(
    {
        # Cloud API config (original)
        vol.Optional(CONF_USERNAME): cv.string,
        vol.Optional(CONF_PASSWORD): cv.string,
        vol.Optional(CONF_ID, default=""): cv.string,
        vol.Optional("use_sn", default=False): cv.boolean,
        vol.Optional("prefix", default=False): cv.string,
        vol.Optional(
            "update_interval", default=DEFAULT_UPDATE_INTERVAL
        ): cv.time_period,
        vol.Optional("tolerate_stale_data", default=False): cv.boolean,
        # Modbus config (new — presence of 'host' triggers Modbus mode)
        vol.Optional(CONF_HOST): cv.string,
        vol.Optional(CONF_PORT, default=502): cv.port,
    }
)


class StaleDataCache:
    """Cache data fetch."""

    def __init__(self) -> None:
        """Empty cache."""
        self.last_data: franklinwh.Stats | None = None
        self._stored_at = 0.0

    def store(self, data: franklinwh.Stats) -> None:
        """Cache data fetch."""
        self.last_data = data
        self._stored_at = time.monotonic()

    def current(self, max_age: float) -> franklinwh.Stats | None:
        """Return the data unless it is older than max_age seconds.

        Yesterday's totals after midnight would be counted as today's energy.
        """
        return self.last_data if time.monotonic() - self._stored_at <= max_age else None

    def is_populated(self) -> bool:
        """Is cache populated?"""
        return self.last_data is not None

    def data(self) -> franklinwh.Stats:
        """Retrieve cached data."""
        assert self.last_data is not None, "Cache is not populated"
        return self.last_data


# FranklinWH's counters for today. All of them start again at 0 around midnight.
_DAILY_TOTALS = (
    "battery_charge",
    "battery_discharge",
    "grid_import",
    "grid_export",
    "solar",
    "generator",
    "home_use",
)
# How long a lower total is held back. The cloud nearly always corrects itself on
# the next poll; a total that stays lower for this long is taken as real.
DIP_HOLD_SECONDS = 3600


class SteadyTotals:
    """Hold back brief drops in the daily energy totals.

    For a poll or two the cloud reports a total slightly lower than before, or as
    0. Home Assistant takes a drop of more than 10% for a new day and counts the
    whole total again when it comes back.

    The home's own use only falls when the day restarts, so that lets every total
    through. The time limit covers a home that reports no use, totals that do not
    all restart in the same reply, and a midnight missed during an outage.
    """

    def __init__(self, confirm_new_day: float = 0) -> None:
        """Start without a previous reading.

        `confirm_new_day` is for a source whose home use can drop by mistake: a
        new day counts only after the lower use has lasted that many seconds.
        """
        self._held: dict[str, tuple[float, float]] = {}
        self._confirm_new_day = confirm_new_day
        self._lower_since: float | None = None

    def apply(self, stats: franklinwh.Stats) -> franklinwh.Stats:
        """Return stats with brief drops replaced by the previous total."""
        now = time.monotonic()
        totals = stats.totals
        previous_use = self._held.get("home_use")
        new_day = (
            previous_use is not None
            and totals.home_use is not None
            and totals.home_use < 0.9 * previous_use[0]
        )
        if not new_day:
            self._lower_since = None
        elif self._lower_since is None:
            self._lower_since = now
        new_day = new_day and now - self._lower_since >= self._confirm_new_day
        steady = {}
        for name in _DAILY_TOTALS:
            value = getattr(totals, name)
            if value is None:
                continue
            held = self._held.get(name)
            if (
                held is not None
                and not new_day
                and value < held[0]
                and now - held[1] <= DIP_HOLD_SECONDS
            ):
                steady[name] = held[0]
            else:
                self._held[name] = (value, now)
        return replace(stats, totals=replace(totals, **steady))


def supports_http2() -> bool:
    if HASS_MAJOR_VERSION > 2026:
        return True
    elif HASS_MAJOR_VERSION == 2026 and HASS_MINOR_VERSION >= 2:
        return True
    return False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors from a config entry (UI flow).

    connection_type decides which sources contribute:
      modbus - Modbus for live telemetry, and today's energy totals over the
               aGate's other local protocol (local_energy.py)
      cloud  - cloud API sensors only
      both   - as modbus, with the cloud's energy totals as the fallback, plus
               the circuit and V2L sensors, which only the cloud has
    """
    conn_type = entry.data.get("connection_type", "cloud")

    if conn_type in ("modbus", "both"):
        from .modbus import async_setup_entry as modbus_setup_entry  # noqa: PLC0415

        await modbus_setup_entry(hass, entry, async_add_entities)
        if conn_type == "modbus":
            await add_local_energy(hass, entry, async_add_entities)

    if conn_type in ("cloud", "both"):
        await _async_add_cloud_sensors(
            hass,
            async_add_entities,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            entry_gateway(entry),
            entry_prefix(entry),
            # Cloud-only entries carry gateway_id but no serial, so falling
            # back keeps entities registry-tracked (renameable, assignable to
            # an area) instead of silently unique_id-less.
            entry.data.get("serial") or entry.data.get("gateway_id") or None,
            timedelta(seconds=CLOUD_ENTRY_UPDATE_INTERVAL),
            tolerate_stale_data=True,
            # In hybrid mode Modbus already serves the live power sensors at
            # 30s; adding the cloud duplicates would create a second set of
            # entities (_2 suffixes) polling a rate-limited API for data we
            # already have locally.
            skip_modbus_duplicates=(conn_type == "both"),
            config_entry=entry,
            local_energy=(conn_type == "both"),
        )


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the sensor platform (YAML).

    Dispatches to Modbus or cloud API based on config:
      - If 'host' is set: use local Modbus TCP (no cloud dependency)
      - If 'username' is set: use cloud API (original behavior)
    """
    if CONF_HOST in config and config[CONF_HOST]:
        from .modbus import async_setup_platform as modbus_setup  # noqa: PLC0415

        return await modbus_setup(hass, config, async_add_entities, discovery_info)

    # TODO(richo) why does it string the default value
    if config["use_sn"] and config["use_sn"] != "False":
        unique_id = config[CONF_ID]
    else:
        unique_id = None

    # TODO(richo) why does it string the default value
    if config["prefix"] and config["prefix"] != "False":
        prefix = config["prefix"]
    else:
        prefix = "FranklinWH"

    return await _async_add_cloud_sensors(
        hass,
        async_add_entities,
        config[CONF_USERNAME],
        config[CONF_PASSWORD],
        config[CONF_ID],
        prefix,
        unique_id,
        config["update_interval"],
        tolerate_stale_data=config["tolerate_stale_data"],
        skip_modbus_duplicates=False,
    )


# Sensors backed by values Modbus does not expose.
_CLOUD_ONLY_SENSOR_CLASSES = (
    "HomeUseSensor",
    "GridImportSensor",
    "GridExportSensor",
    "SolarEnergySensor",
    "BatteryChargeSensor",
    "BatteryDischargeSensor",
    "GeneratorUseSensor",
    "GeneratorEnergySensor",
    "Sw1LoadSensor",
    "Sw1UseSensor",
    "Sw2LoadSensor",
    "Sw2UseSensor",
    "Sw3LoadSensor",
    "Sw3UseSensor",
    "V2LUseSensor",
    "V2LExportSensor",
    "V2LImportSensor",
)

# Sensors the Modbus register map also provides, at 30s instead of 300s and
# with no API quota cost. Cloud-only installs need them; hybrid installs do not.
_MODBUS_DUPLICATE_SENSOR_CLASSES = (
    "FranklinBatterySensor",
    "HomeLoadSensor",
    "BatteryUseSensor",
    "GridUseSensor",
    "GridStatusSensor",
    "SolarProductionSensor",
)


async def _fetch_stats(
    client,
    cache: "StaleDataCache",
    *,
    tolerate_stale_data: bool,
    retries: int = READ_ATTEMPTS,
    delay: float | None = None,
) -> franklinwh.Stats:
    """Fetch stats from the cloud API, retrying transient failures.

    Extracted from the coordinator closure so it can be tested directly. A
    refused login is not transient: it raises ConfigEntryAuthFailed at once and
    is never papered over with cached values.
    """
    try:
        data = await read_cloud(client.get_stats, attempts=retries, delay=delay)
    except franklinwh.CREDENTIAL_ERRORS as err:
        raise ConfigEntryAuthFailed(describe_exception(err)) from err
    except Exception as err:  # noqa: BLE001 - any bad reply is a failed poll
        last_error = describe_exception(err)
    else:
        cache.store(data)
        return data

    if tolerate_stale_data and cache.is_populated():
        _LOGGER.warning(
            "Could not fetch data from FranklinWH (%s); serving the last good value",
            last_error,
        )
        return cache.data()

    raise UpdateFailed(f"Failed to fetch data from FranklinWH ({last_error})")


async def _async_add_cloud_sensors(
    hass: HomeAssistant,
    async_add_entities: AddEntitiesCallback,
    username: str,
    password: str,
    gateway: str,
    prefix: str,
    unique_id: str | None,
    update_interval: timedelta,
    *,
    tolerate_stale_data: bool,
    skip_modbus_duplicates: bool,
    config_entry: ConfigEntry | None = None,
    local_energy: bool = False,
) -> None:
    """Build the cloud client, coordinator and sensor entities.

    Shared by the YAML platform and the config entry so the two cannot drift.
    (They did drift once already: the config entry ignored connection_type and
    only ever loaded Modbus, which silently killed the Energy dashboard.)
    """
    from . import get_shared_client  # noqa: PLC0415

    client = await get_shared_client(hass, username, password, gateway)

    cache = StaleDataCache()
    steady_totals = SteadyTotals()

    async def _update_data() -> franklinwh.Stats:
        stats = await _fetch_stats(
            client, cache, tolerate_stale_data=tolerate_stale_data
        )
        return steady_totals.apply(stats)

    coordinator = DataUpdateCoordinator[franklinwh.Stats](
        hass,
        _LOGGER,
        config_entry=config_entry,
        name="franklinwh",
        update_method=_update_data,
        update_interval=update_interval,
        always_update=False,
    )

    # Initial fetch (If we don't kick this off manually, we'll get unavailable
    # sensors until the first scheduled update).
    first_read = asyncio.ensure_future(coordinator.async_refresh())

    class_names = list(_CLOUD_ONLY_SENSOR_CLASSES)
    if local_energy:
        class_names = [name for name in class_names if name not in LOCAL_ENERGY_CLASSES]

        async def cloud_stats() -> franklinwh.Stats | None:
            await first_read
            return cache.current(update_interval.total_seconds() + 60)

        # Keeps the polling going, whichever sensors the user has disabled.
        config_entry.async_on_unload(coordinator.async_add_listener(lambda: None))
        await add_local_energy(hass, config_entry, async_add_entities, cloud_stats)
    await first_read

    if not skip_modbus_duplicates:
        class_names += list(_MODBUS_DUPLICATE_SENSOR_CLASSES)

    globals_ = globals()
    async_add_entities(
        on_device(
            config_entry,
            [globals_[name](coordinator, prefix, unique_id) for name in class_names],
        )
    )


class FranklinSensor(
    CoordinatorEntity[DataUpdateCoordinator[franklinwh.Stats]], SensorEntity
):
    """Base class for FranklinWH sensors."""

    def __init__(self, coordinator, prefix, unique_id, unique_id_suffix) -> None:
        """Initializer."""
        super().__init__(coordinator)
        self._attr_name = prefix + " " + unique_id_suffix.replace("_", " ").title()
        if unique_id_suffix and unique_id:
            self._attr_has_entity_name = True
            self._attr_unique_id = unique_id + unique_id_suffix

    @property
    def available(self) -> bool:
        """Is the sensor available?"""
        return (
            self.coordinator.last_update_success and self.coordinator.data is not None
        )


class FranklinBatterySensor(FranklinSensor):
    """Shows the current state of charge of the battery."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_state_of_charge")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.battery_soc


class HomeLoadSensor(FranklinSensor):
    """Shows the current power use by the home load."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_home_load")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.home_load


class HomeUseSensor(FranklinSensor):
    """Shows the total energy used by the home."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_home_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.home_use


class GridUseSensor(FranklinSensor):
    """Shows the current import or export from the grid."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_grid_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.grid_use


class GridStatusSensor(FranklinSensor):
    """Shows the current status of the grid."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [status.name for status in franklinwh.GridStatus]

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_grid_status")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.grid_status.name


class GridImportSensor(FranklinSensor):
    """Shows the amount of energy imported from the grid."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_grid_import")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.grid_import


class GridExportSensor(FranklinSensor):
    """Shows the amount of energy exported to the grid."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_grid_export")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.grid_export


class SolarProductionSensor(FranklinSensor):
    """Shows the current solar production."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_solar_production")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.solar_production


class SolarEnergySensor(FranklinSensor):
    """Shows the energy generated by solar."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_solar_energy")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.solar


class BatteryUseSensor(FranklinSensor):
    """Shows the current charge or discharge from the battery."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_battery_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.battery_use


class BatteryChargeSensor(FranklinSensor):
    """Shows the charging stats of the battery."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_battery_charge")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.battery_charge


class BatteryDischargeSensor(FranklinSensor):
    """Shows the charging stats of the battery."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_battery_discharge")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.battery_discharge


class GeneratorUseSensor(FranklinSensor):
    """Shows the current power output of the generator."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_generator_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.generator_production


class GeneratorEnergySensor(FranklinSensor):
    """Shows the energy imported from the generator."""

    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_generator_energy")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.generator


class Sw1LoadSensor(FranklinSensor):
    """Shows the current power use by switch 1."""

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_1_load")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.switch_1_load


class Sw1UseSensor(FranklinSensor):
    """Shows the lifetime energy usage by switch 1."""

    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_1_lifetime_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.switch_1_use


class Sw2LoadSensor(FranklinSensor):
    """Shows the current power use by switch 2."""

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_2_load")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.switch_2_load


class Sw2UseSensor(FranklinSensor):
    """Shows the lifetime energy usage by switch 1."""

    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_2_lifetime_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.switch_2_use


class Sw3LoadSensor(FranklinSensor):
    """Shows the current power use by switch 3.

    The gateway reports circuit 3 as the "car switch" (CarSWPower in the 353
    reply) because that is the one wired for V2L; on a system without V2L it
    is an ordinary smart circuit. Same value as V2L Use, named so it can be
    found alongside switches 1 and 2 (richo/homeassistant-franklinwh#83).
    """

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_3_load")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.v2l_use


class Sw3UseSensor(FranklinSensor):
    """Shows the lifetime energy delivered through switch 3 (CarSWExpEnergy)."""

    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_switch_3_lifetime_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.v2l_export


class V2LUseSensor(FranklinSensor):
    """Shows the current power use by the car switch."""

    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_v2l_use")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.current.v2l_use


class V2LExportSensor(FranklinSensor):
    """Shows the lifetime energy exported to the car switch."""

    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_v2l_export")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.v2l_export


class V2LImportSensor(FranklinSensor):
    """Shows the lifetime energy exported to the car switch."""

    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator, prefix, unique_id) -> None:
        """Initializer."""
        super().__init__(coordinator, prefix, unique_id, "_v2l_import")

    @property
    def native_value(self):
        """Value."""
        return self.coordinator.data.totals.v2l_import
