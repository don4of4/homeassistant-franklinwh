"""Modbus TCP sensor platform for FranklinWH aGate.

Reads real-time system data locally via Modbus TCP (26-60ms) instead of
the cloud API (2-7s). Provides the same core sensors as the cloud-based
sensor platform plus additional data only available via Modbus (voltage,
frequency, temperatures, grid connection state).

Register mappings based on SunSpec 700-series DER models and FranklinWH
vendor extension registers (15500+), validated by the mtnears/FranklinWH-
Automation project against ~300k readings.

Configure alongside the cloud-based select/number platforms:
  - Modbus handles all READ operations (sensors)
  - Cloud API handles all WRITE operations (mode switching, export settings)
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
import socket
import struct
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.components.sensor import (
    PLATFORM_SCHEMA as SENSOR_PLATFORM_SCHEMA,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_ID,
    CONF_PORT,
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from . import DOMAIN

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 502
DEFAULT_UPDATE_INTERVAL = 30  # seconds
MODBUS_TIMEOUT = 5.0
# One missed read used to blank every local sensor until the next poll.
MODBUS_ATTEMPTS = 3
MODBUS_RETRY_DELAY = 0.5  # seconds
# No new retry this long after a poll began. A gateway that is really gone is
# then reported in about 10 seconds, which leaves a Local + Cloud start-up time
# for the cloud (45 s) before Home Assistant stops waiting at 60.
MODBUS_RETRY_WINDOW = 10  # seconds

# Sanity bounds: what a 200 A service can carry (48 kW), rounded up.
MAX_PLAUSIBLE_SOLAR_W = 50000
MAX_PLAUSIBLE_LOAD_W = 50000
# From here up the solar register is read as zero production. 0xFFFF and values
# just below it are common there (43% of the readings mtnears/FranklinWH-Automation
# collected were 0xFFFF): "not available", or a few watts below zero.
SOLAR_ZERO_FROM = 0xFF00

# What a register holds when the aGate has no value for it.
NOT_AVAILABLE = 0xFFFF

# Operating mode map from extended register 15507.
_MODE_MAP = {
    0: "Standby",
    1: "Emergency Backup",
    2: "Self Consumption",
    3: "Time of Use",
}
_UNKNOWN_MODES: set[int] = set()  # already logged

PLATFORM_SCHEMA = SENSOR_PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Optional(CONF_ID, default=""): cv.string,
        vol.Optional("prefix", default="FranklinWH"): cv.string,
        vol.Optional(
            "update_interval", default=DEFAULT_UPDATE_INTERVAL
        ): cv.time_period,
    }
)


# ── Modbus TCP reader ────────────────────────────────────────────────


class ModbusReadError(Exception):
    """A register block could not be read. The text says at which step."""

    def __init__(self, reason: str, *, retry: bool = True) -> None:
        """`retry` is False when asking again cannot help."""
        super().__init__(reason)
        self.retry = retry


def _os_reason(err: OSError) -> str:
    if isinstance(err, socket.gaierror):  # has its own error numbers
        return err.strerror
    # Not str(err): asyncio puts the gateway's address in it.
    return os.strerror(err.errno) if err.errno else type(err).__name__


async def _modbus_read(
    host: str, port: int, addr: int, count: int, unit: int = 1
) -> bytes:
    """Read holding registers once, via raw Modbus TCP socket.

    Uses asyncio streams instead of pymodbus to avoid adding a heavy
    dependency to the HA integration. Each read opens a fresh TCP
    connection (the aGate handles this fine at 30s intervals).
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=MODBUS_TIMEOUT
        )
    except TimeoutError as err:  # an OSError too, so it has to come first
        raise ModbusReadError(f"no connection within {MODBUS_TIMEOUT:g} s") from err
    except OSError as err:
        raise ModbusReadError(f"could not connect: {_os_reason(err)}") from err

    try:
        # Modbus TCP: MBAP header + Read Holding Registers (func 0x03)
        request = struct.pack(
            ">HHHBBHH", 1, 0, 6, unit, 3, addr, count
        )
        writer.write(request)
        async with asyncio.timeout(MODBUS_TIMEOUT):
            await writer.drain()
            # Up to the byte count, which in a refusal is the error code. Exact
            # reads, because an answer may arrive in more than one piece.
            header = await reader.readexactly(9)
            func, last = header[7], header[8]
            if func == 3:
                return await reader.readexactly(last)
    except TimeoutError as err:
        raise ModbusReadError(
            f"connected, but no complete answer within {MODBUS_TIMEOUT:g} s"
        ) from err
    except asyncio.IncompleteReadError as err:
        raise ModbusReadError("connection closed before the answer was complete") from err
    except OSError as err:
        raise ModbusReadError(f"connection lost: {_os_reason(err)}") from err
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    if func == 0x83:
        # 1 to 3: the gateway does not have this function, address or length.
        raise ModbusReadError(f"refused with code {last}", retry=last not in (1, 2, 3))
    raise ModbusReadError(f"unexpected answer (function {func})")


async def _read_block(
    host: str, port: int, addr: int, count: int, retry_until: float, journal: Any = None
) -> bytes:
    """_modbus_read(), repeated after a failure until `retry_until` (loop time)."""
    attempt = 1
    while True:
        try:
            if journal is None:
                return await _modbus_read(host, port, addr, count)
            with journal.exchange("modbus", f"{addr}, {count}") as result:
                data = await _modbus_read(host, port, addr, count)
                result["got"] = list(struct.unpack(f">{len(data) // 2}H", data[: len(data) // 2 * 2]))
            return data
        except ModbusReadError as err:
            _LOGGER.debug(
                "Modbus read at addr %d failed (attempt %d): %s", addr, attempt, err
            )
            if (
                not err.retry
                or attempt >= MODBUS_ATTEMPTS
                or asyncio.get_running_loop().time() >= retry_until
            ):
                raise
        attempt += 1
        await asyncio.sleep(MODBUS_RETRY_DELAY)


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack(">H", data[offset * 2 : (offset + 1) * 2])[0]


def _s16(data: bytes, offset: int) -> int:
    return struct.unpack(">h", data[offset * 2 : (offset + 1) * 2])[0]


async def _read_all_registers(host: str, port: int, journal: Any = None) -> dict[str, Any]:
    """Read all register blocks and parse into a data dict."""
    data: dict[str, Any] = {}
    retry_until = asyncio.get_running_loop().time() + MODBUS_RETRY_WINDOW

    async def optional(addr: int, count: int) -> bytes | None:
        """Read a block the other sensors can do without."""
        try:
            return await _read_block(host, port, addr, count, retry_until, journal)
        except ModbusReadError:
            return None

    # Model 713: SOC & battery DC voltage (addr 1035, len 7)
    try:
        m713 = await _read_block(host, port, 1035, 7, retry_until, journal)
        if len(m713) < 8:
            raise ModbusReadError(f"answer too short ({len(m713)} bytes)")
    except ModbusReadError as err:
        raise UpdateFailed(f"Modbus: failed to read SOC (model 713): {err}") from err
    for key, offset in (("soc", 2), ("battery_dc_voltage", 3)):
        if (raw := _u16(m713, offset)) != NOT_AVAILABLE:
            data[key] = raw / 10.0

    # Model 714: Battery DC power (addr 1048, len 1)
    m714 = await optional(1048, 1)
    if m714 and len(m714) >= 2:
        # Raw int16 watts, resolved jointly with grid power below - this
        # register has the same overflow ceiling.
        data["_battery_raw_w"] = _s16(m714, 0)

    # Model 701: AC measurements (addr 72, len 50)
    m701 = await optional(72, 50)
    if m701 and len(m701) >= 70:
        if (connected := _u16(m701, 3)) != NOT_AVAILABLE:
            data["grid_connected"] = connected == 1
        data["der_connect_status"] = _u16(m701, 7)

        # Raw int16 watts. Resolved after the extended block is read, because
        # this register overflows -- see _resolve_grid_wraparound below.
        data["_grid_raw_w"] = _s16(m701, 8)

        freq = _u16(m701, 16)
        if 0 < freq < NOT_AVAILABLE:
            data["grid_frequency"] = freq / 1000.0

        v_ll = _u16(m701, 13)
        if 0 < v_ll < NOT_AVAILABLE:
            data["grid_voltage"] = v_ll / 10.0

        v_ln = _u16(m701, 14)
        if 0 < v_ln < NOT_AVAILABLE:
            data["grid_voltage_ln"] = v_ln / 10.0

        ambient = _s16(m701, 33)
        if ambient not in (0, -32768, 32767):
            data["ambient_temp"] = ambient / 10.0

        cabinet = _s16(m701, 34)
        if cabinet not in (0, -32768, 32767):
            data["cabinet_temp"] = cabinet / 10.0

    # Extended registers (addr 15500, len 15)
    ext = await optional(15500, 15)
    if ext and len(ext) >= 20:
        solar_w = _u16(ext, 2)
        if solar_w >= SOLAR_ZERO_FROM:
            data["solar_power"] = 0.0
        elif solar_w < MAX_PLAUSIBLE_SOLAR_W:
            data["solar_power"] = solar_w / 1000.0

        home_w = _u16(ext, 6)
        if home_w < MAX_PLAUSIBLE_LOAD_W:
            data["home_load"] = home_w / 1000.0

        mode_raw = _u16(ext, 7)
        if (mode := _MODE_MAP.get(mode_raw)) is not None:
            data["operating_mode"] = mode
        elif mode_raw != NOT_AVAILABLE and mode_raw not in _UNKNOWN_MODES:
            _UNKNOWN_MODES.add(mode_raw)
            _LOGGER.warning(
                "The aGate reports operating mode %d, which this integration does "
                "not know. Please open an issue and say which mode the FranklinWH "
                "app shows.",
                mode_raw,
            )
        data["operating_mode_raw"] = mode_raw

        for key, offset in (("reserve_soc", 8), ("reserve_soc_2", 9)):
            if (raw := _u16(ext, offset)) != NOT_AVAILABLE:
                data[key] = raw

    _resolve_power_wraparound(data, host)

    return data


# Above this magnitude a raw reading is close enough to the int16 rails
# (+/-32767) that wraparound is plausible and worth testing for. Below it the
# reading is taken at face value, so ordinary readings are never perturbed.
_WRAP_SUSPECT_W = 20000
_UINT16_SPAN_W = 65536

# Weight on the continuity/magnitude tiebreaker. Must stay below 0.5 so the
# energy balance always dominates the choice of candidate group - see the
# degeneracy note in _resolve_power_wraparound.
_TIEBREAK_WEIGHT = 0.25

# Last resolved values per gateway, used as a continuity prior.
_LAST_RESOLVED: dict[str, tuple[float, float]] = {}


def _resolve_power_wraparound(data: dict[str, Any], host: str) -> None:
    """Undo int16 overflow on the grid and battery power registers.

    Both grid power (model 701 offset 8) and battery power (model 714) are
    *signed 16-bit* values in watts, so each can only represent -32.768 kW to
    +32.767 kW. Real installations exceed that. Observed here 2026-09-08:
    batteries charging at ~19.6 kW plus an EV charger and house load put grid
    import at ~35 kW, which wrapped to about -30 kW and read as export.

    Battery has less headroom than it looks: 3x aPower peaks at 30 kW against a
    32.767 kW ceiling, and a larger bank passes it outright.

    A wrapped value is only known modulo 65536, so candidates are the raw value
    and raw +/- 65536. They are scored against the energy balance

        grid = home_load - battery_power - solar

    which holds because home_load and solar are read as *unsigned* 16-bit and
    therefore cannot have wrapped.

    Degeneracy: the balance residual works out to |base + dg + db|, so it
    depends only on the *sum* of the two offsets. Shifting grid up by one span
    and battery down by one span leaves the residual unchanged, meaning the
    balance alone cannot say *which* register wrapped when both are suspect.
    That tie is broken by continuity against the previous poll - real power
    cannot move 65.5 kW in 30 seconds - falling back to preferring the
    smallest-magnitude solution when there is no previous reading.
    """
    raw_g = data.pop("_grid_raw_w", None)
    raw_b = data.pop("_battery_raw_w", None)

    def commit(g_w: float | None, b_w: float | None) -> None:
        if g_w is not None:
            data["grid_power"] = g_w / 1000.0
        if b_w is not None:
            data["battery_power"] = b_w / 1000.0
        if g_w is not None and b_w is not None:
            _LAST_RESOLVED[host] = (g_w, b_w)

    home_kw = data.get("home_load")
    solar_kw = data.get("solar_power")

    # Without the balance there is nothing to disambiguate against.
    if raw_g is None or raw_b is None or home_kw is None or solar_kw is None:
        commit(raw_g, raw_b)
        return

    solar_w = solar_kw * 1000.0
    home_w = home_kw * 1000.0

    def candidates(raw: int) -> tuple[int, ...]:
        # A reading well inside the rails cannot have wrapped.
        if abs(raw) < _WRAP_SUSPECT_W:
            return (raw,)
        return (raw, raw + _UINT16_SPAN_W, raw - _UINT16_SPAN_W)

    prev = _LAST_RESOLVED.get(host)

    def score(g_w: int, b_w: int) -> float:
        balance = abs(g_w - (home_w - b_w - solar_w))
        if prev is not None:
            tiebreak = abs(g_w - prev[0]) + abs(b_w - prev[1])
        else:
            tiebreak = abs(g_w) + abs(b_w)
        return balance + _TIEBREAK_WEIGHT * tiebreak

    best_g, best_b = min(
        ((g, b) for g in candidates(raw_g) for b in candidates(raw_b)),
        key=lambda pair: score(*pair),
    )

    if best_g != raw_g or best_b != raw_b:
        _LOGGER.debug(
            "int16 wraparound corrected: grid %d -> %d W, battery %d -> %d W "
            "(home %.1f kW, solar %.1f kW)",
            raw_g, best_g, raw_b, best_b, home_kw, solar_w / 1000.0,
        )

    commit(best_g, best_b)


# ── Identity ─────────────────────────────────────────────────────────


async def read_identity(host: str, port: int) -> dict[str, str] | None:
    """Read model, firmware and serial number, or None if this is not an aGate."""
    retry_until = asyncio.get_running_loop().time() + MODBUS_RETRY_WINDOW
    try:
        if await _read_block(host, port, 0, 2, retry_until) != b"SunS":  # SunSpec marker
            return None
        # Model 1, the common model, has the identity of the device.
        raw = await _read_block(host, port, 4, 66, retry_until)
    except ModbusReadError:
        return None
    if len(raw) < 132:
        return None

    def read_str(offset: int, length: int) -> str:
        return (
            raw[offset * 2 : (offset + length) * 2]
            .decode("ascii", errors="replace")
            .strip()
            .strip("\x00")
        )

    return {
        "manufacturer": read_str(0, 16),
        "model": read_str(16, 16),
        "version": read_str(40, 8),
        "serial": read_str(48, 16),
    }


async def refresh_identity(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Show the firmware the aGate has now, not the one it had when it was added."""
    from . import entry_device  # noqa: PLC0415

    if CONF_HOST not in entry.data:
        return
    info = await read_identity(entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT))
    if info is None or info["serial"] != entry.data.get("serial"):
        return
    found = {"model": info["model"], "firmware": info["version"]}
    if found.items() <= entry.data.items():
        return
    hass.config_entries.async_update_entry(entry, data={**entry.data, **found})
    devices = dr.async_get(hass)
    if device := devices.async_get_device(identifiers={entry_device(entry)}):
        devices.async_update_device(
            device.id, model=info["model"], sw_version=info["version"]
        )


# ── Platform setup ───────────────────────────────────────────────────


def _create_coordinator(
    hass: HomeAssistant,
    host: str,
    port: int,
    update_interval: timedelta,
    journal: Any = None,
) -> DataUpdateCoordinator[dict[str, Any]]:
    """Create a Modbus data update coordinator."""

    async def _update_data() -> dict[str, Any]:
        try:
            return await _read_all_registers(host, port, journal)
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Modbus read failed: {err}") from err

    return DataUpdateCoordinator[dict[str, Any]](
        hass,
        _LOGGER,
        name="franklinwh_modbus",
        update_method=_update_data,
        update_interval=update_interval,
        always_update=False,
    )


def _create_entities(
    coordinator: DataUpdateCoordinator[dict[str, Any]],
    prefix: str,
    uid: str | None,
) -> list[ModbusSensor]:
    """Create all Modbus sensor entities."""
    return [
        ModbusBatterySocSensor(coordinator, prefix, uid),
        ModbusGridPowerSensor(coordinator, prefix, uid),
        ModbusHomePowerSensor(coordinator, prefix, uid),
        ModbusBatteryPowerSensor(coordinator, prefix, uid),
        ModbusSolarPowerSensor(coordinator, prefix, uid),
        ModbusGridVoltageSensor(coordinator, prefix, uid),
        ModbusGridFrequencySensor(coordinator, prefix, uid),
        ModbusAmbientTempSensor(coordinator, prefix, uid),
        ModbusCabinetTempSensor(coordinator, prefix, uid),
        ModbusGridConnectedSensor(coordinator, prefix, uid),
        ModbusOperatingModeSensor(coordinator, prefix, uid),
        ModbusReserveSocSensor(coordinator, prefix, uid),
        ModbusBatteryDcVoltageSensor(coordinator, prefix, uid),
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Modbus sensors from a config entry."""
    if CONF_HOST not in entry.data:
        # Reached only if connection_type says modbus/both but the entry has no
        # host (e.g. hand-edited .storage). Before the connection_type dispatch
        # in sensor.py this surfaced as a bare KeyError: 'host'.
        raise ConfigEntryError(
            "This FranklinWH entry is configured for local Modbus but has no "
            "host address. Remove and re-add the integration, choosing the "
            "connection type that matches your setup."
        )
    host = entry.data[CONF_HOST]
    port = entry.data.get(CONF_PORT, DEFAULT_PORT)
    serial = entry.data.get("serial", "")

    from . import entry_gateway, entry_prefix, on_device  # noqa: PLC0415
    from .journal import get_journal  # noqa: PLC0415

    prefix = entry_prefix(entry)
    update_interval = timedelta(seconds=DEFAULT_UPDATE_INTERVAL)

    coordinator = _create_coordinator(
        hass, host, port, update_interval, get_journal(hass, entry_gateway(entry))
    )
    await coordinator.async_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][f"modbus_coordinator_{serial}"] = coordinator

    async_add_entities(
        on_device(entry, _create_entities(coordinator, prefix, serial or None))
    )


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up Modbus sensors from YAML config (legacy)."""
    host: str = config[CONF_HOST]
    port: int = config[CONF_PORT]
    gateway: str = config.get(CONF_ID, "")
    # Unset, it arrives as "False" from the schema of the sensor platform.
    prefix: str = config["prefix"]
    if not prefix or prefix == "False":
        prefix = "FranklinWH"
    update_interval: timedelta = config["update_interval"]

    coordinator = _create_coordinator(hass, host, port, update_interval)
    await coordinator.async_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][f"modbus_coordinator_{gateway}"] = coordinator

    async_add_entities(_create_entities(coordinator, prefix, gateway or None))


# ── Base class ───────────────────────────────────────────────────────


class ModbusSensor(
    CoordinatorEntity[DataUpdateCoordinator[dict[str, Any]]], SensorEntity
):
    """Base class for FranklinWH Modbus sensors."""

    _data_key: str = ""

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[dict[str, Any]],
        prefix: str,
        unique_id: str | None,
        suffix: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_name = f"{prefix} {suffix}"
        if unique_id:
            self._attr_unique_id = f"{unique_id}_modbus_{suffix.lower().replace(' ', '_')}"
            self._attr_has_entity_name = True

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
        )

    @property
    def native_value(self):
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get(self._data_key)


# ── Sensor entities ──────────────────────────────────────────────────


class ModbusBatterySocSensor(ModbusSensor):
    """Battery state of charge (%)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery"
    _data_key = "soc"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Battery SOC")


class ModbusGridPowerSensor(ModbusSensor):
    """Grid active power (kW). Positive=importing, negative=exporting."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "grid_power"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Grid Use")


class ModbusHomePowerSensor(ModbusSensor):
    """Home consumption (kW)."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:home-lightning-bolt"
    _data_key = "home_load"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Home Power")


class ModbusBatteryPowerSensor(ModbusSensor):
    """Battery DC power (kW). Negative=charging, positive=discharging."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:battery-charging"
    _data_key = "battery_power"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Battery Use")


class ModbusSolarPowerSensor(ModbusSensor):
    """Solar production (kW)."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:solar-power"
    _data_key = "solar_power"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Solar Power")


class ModbusGridVoltageSensor(ModbusSensor):
    """Grid voltage (V)."""

    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "grid_voltage"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Grid Voltage")


class ModbusGridFrequencySensor(ModbusSensor):
    """Grid frequency (Hz)."""

    _attr_native_unit_of_measurement = UnitOfFrequency.HERTZ
    _attr_device_class = SensorDeviceClass.FREQUENCY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "grid_frequency"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Grid Frequency")


class ModbusAmbientTempSensor(ModbusSensor):
    """Ambient temperature (°C)."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "ambient_temp"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Ambient Temperature")


class ModbusCabinetTempSensor(ModbusSensor):
    """Cabinet temperature (°C)."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "cabinet_temp"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Cabinet Temperature")


class ModbusGridConnectedSensor(ModbusSensor):
    """Grid connection status."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["Connected", "Disconnected"]
    _data_key = "grid_connected"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Grid Status")

    @property
    def native_value(self):
        if not self.coordinator.data:
            return None
        connected = self.coordinator.data.get("grid_connected")
        if connected is None:
            return None
        return "Connected" if connected else "Disconnected"


class ModbusOperatingModeSensor(ModbusSensor):
    """Current operating mode from Modbus register 15507."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(_MODE_MAP.values())
    _attr_icon = "mdi:battery-sync"
    _data_key = "operating_mode"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Operating Mode (Local)")


class ModbusReserveSocSensor(ModbusSensor):
    """Active reserve SOC setting (%) from Modbus register 15508."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:battery-alert-variant-outline"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "reserve_soc"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Reserve SOC (Local)")


class ModbusBatteryDcVoltageSensor(ModbusSensor):
    """Battery DC bus voltage (V)."""

    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "battery_dc_voltage"

    def __init__(self, coordinator, prefix, uid) -> None:
        super().__init__(coordinator, prefix, uid, "Battery DC Voltage")
