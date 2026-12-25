"""Sensor platform for FranklinWH."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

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

from . import describe_exception, entry_prefix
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
# 30s: the cloud API is rate limited, and in hybrid mode the only thing it
# still serves is cumulative energy totals, which do not move fast enough
# to justify the quota. Matches select.py/number.py.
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

    def store(self, data: franklinwh.Stats) -> None:
        """Cache data fetch."""
        self.last_data = data

    def is_populated(self) -> bool:
        """Is cache populated?"""
        return self.last_data is not None

    def data(self) -> franklinwh.Stats:
        """Retrieve cached data."""
        assert self.last_data is not None, "Cache is not populated"
        return self.last_data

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
      modbus - local Modbus sensors only (no cloud dependency)
      cloud  - cloud API sensors only
      both   - Modbus for live telemetry, plus the cloud-only sensors that
               Modbus physically cannot provide. The Modbus register map
               exposes instantaneous power/voltage/temperature/SOC only, so
               every cumulative-energy series (the ones the Energy dashboard
               is built on) has to come from the cloud API.
    """
    conn_type = entry.data.get("connection_type", "cloud")

    if conn_type in ("modbus", "both"):
        from .modbus import async_setup_entry as modbus_setup_entry  # noqa: PLC0415

        await modbus_setup_entry(hass, entry, async_add_entities)

    if conn_type in ("cloud", "both"):
        await _async_add_cloud_sensors(
            hass,
            async_add_entities,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            entry.data.get("gateway_id") or entry.data.get("serial", ""),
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


# Sensors backed by values Modbus does not expose. Every cumulative-energy
# series lives here, which is why hybrid mode still needs the cloud.
_CLOUD_ONLY_SENSOR_CLASSES = (
    "HomeUseSensor",
    "GridImportSensor",
    "GridExportSensor",
    "SolarEnergySensor",
    "BatteryChargeSensor",
    "BatteryDischargeSensor",
    "GeneratorUseSensor",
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


# Retry budget for one coordinator refresh.
_FETCH_RETRIES = 3
_FETCH_RETRY_DELAY = 2  # seconds


async def _fetch_stats(
    client,
    cache: "StaleDataCache",
    *,
    tolerate_stale_data: bool,
    retries: int = _FETCH_RETRIES,
    delay: float = _FETCH_RETRY_DELAY,
) -> franklinwh.Stats:
    """Fetch stats from the cloud API, retrying transient failures.

    Extracted from the coordinator closure so it can be tested directly.

    The final `except Exception` is deliberate. franklinwh raises a documented
    set of exceptions, but it also has bugs: get_stats() does
    `data = info["runtimeData"]` and only then checks `if data is None`, so an
    API reply of `result: null` raises TypeError one line before the guard
    (reported on richo/homeassistant-franklinwh#82). Without a catch-all that
    surfaces as "Unexpected error fetching franklinwh data", skips the retries,
    and ignores a usable cached value. A bad reply from a remote API is a
    transient condition whatever the library does with it.
    """
    _LOGGER.debug("Fetching latest data from FranklinWH")
    last_error = None
    for attempt in range(retries):
        if attempt > 0:
            await asyncio.sleep(delay)
        try:
            data = await client.get_stats()
        except Exception as e:  # noqa: BLE001 - see docstring
            # Per-attempt failures are routine (null replies, timeouts) and
            # were logging 4 warnings per blip. Keep them at debug; only the
            # final outcome is worth a warning.
            last_error = describe_exception(e)
            _LOGGER.debug("Attempt %d/%d failed: %s", attempt + 1, retries, last_error)
        else:
            if attempt > 0:
                _LOGGER.debug("Fetched data on attempt %d/%d", attempt + 1, retries)
            cache.store(data)
            return data

    if tolerate_stale_data and cache.is_populated():
        _LOGGER.warning(
            "Could not fetch data from FranklinWH after %d attempts (%s); "
            "serving the last good value",
            retries, last_error,
        )
        return cache.data()

    _LOGGER.warning("Failed to fetch data from FranklinWH after %d attempts (%s)", retries, last_error)
    raise UpdateFailed(f"Failed to fetch data from FranklinWH after {retries} attempts.")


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
) -> None:
    """Build the cloud client, coordinator and sensor entities.

    Shared by the YAML platform and the config entry so the two cannot drift.
    (They did drift once already: the config entry ignored connection_type and
    only ever loaded Modbus, which silently killed the Energy dashboard.)
    """
    from . import get_shared_client  # noqa: PLC0415

    client = await get_shared_client(hass, username, password, gateway)

    cache = StaleDataCache()

    async def _update_data() -> franklinwh.Stats:
        return await _fetch_stats(
            client, cache, tolerate_stale_data=tolerate_stale_data
        )

    coordinator = DataUpdateCoordinator[franklinwh.Stats](
        hass,
        _LOGGER,
        name="franklinwh",
        update_method=_update_data,
        update_interval=update_interval,
        always_update=False,
    )

    # Initial fetch (If we don't kick this off manually, we'll get unavailable
    # sensors until the first scheduled update).
    await coordinator.async_refresh()

    class_names = list(_CLOUD_ONLY_SENSOR_CLASSES)
    if not skip_modbus_duplicates:
        class_names += list(_MODBUS_DUPLICATE_SENSOR_CLASSES)

    globals_ = globals()
    async_add_entities(
        [globals_[name](coordinator, prefix, unique_id) for name in class_names]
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
