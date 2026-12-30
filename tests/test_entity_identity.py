"""Unique ids, entity ids, units and state classes that users' history hangs on.

A changed unique id gives every user a second entity and splits the history of
the first. A changed name does the same for new installs and for YAML setups. A
changed unit or state class breaks long-term statistics. If a test here fails,
the change needs a migration. A new entity only needs a new line.
"""

import pytest
from conftest import run
from fake_home import (
    CLOUD, FIRMWARE, GATEWAY, SERIAL, Agate, Site, add_entry, home, running, use_cloud,
)

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

# unique id without the serial | entity id | name | unit | state class
LOCAL = """
_modbus_battery_soc             | sensor.franklinwh_battery_soc          | FranklinWH Battery SOC            | %   | measurement
_modbus_grid_use                | sensor.franklinwh_grid_use             | FranklinWH Grid Use               | kW  | measurement
_modbus_home_power              | sensor.franklinwh_home_power           | FranklinWH Home Power             | kW  | measurement
_modbus_battery_use             | sensor.franklinwh_battery_use          | FranklinWH Battery Use            | kW  | measurement
_modbus_solar_power             | sensor.franklinwh_solar_power          | FranklinWH Solar Power            | kW  | measurement
_modbus_grid_voltage            | sensor.franklinwh_grid_voltage         | FranklinWH Grid Voltage           | V   | measurement
_modbus_grid_frequency          | sensor.franklinwh_grid_frequency       | FranklinWH Grid Frequency         | Hz  | measurement
_modbus_ambient_temperature     | sensor.franklinwh_ambient_temperature  | FranklinWH Ambient Temperature    | °C  | measurement
_modbus_cabinet_temperature     | sensor.franklinwh_cabinet_temperature  | FranklinWH Cabinet Temperature    | °C  | measurement
_modbus_grid_status             | sensor.franklinwh_grid_status          | FranklinWH Grid Status            | -   | -
_modbus_operating_mode_(local)  | sensor.franklinwh_operating_mode_local | FranklinWH Operating Mode (Local) | -   | -
_modbus_reserve_soc_(local)     | sensor.franklinwh_reserve_soc_local    | FranklinWH Reserve SOC (Local)    | %   | measurement
_modbus_battery_dc_voltage      | sensor.franklinwh_battery_dc_voltage   | FranklinWH Battery DC Voltage     | V   | measurement
"""
DAILY_ENERGY = """
_home_use              | sensor.franklinwh_home_use              | FranklinWH Home Use              | kWh | total_increasing
_grid_import           | sensor.franklinwh_grid_import           | FranklinWH Grid Import           | kWh | total_increasing
_grid_export           | sensor.franklinwh_grid_export           | FranklinWH Grid Export           | kWh | total_increasing
_solar_energy          | sensor.franklinwh_solar_energy          | FranklinWH Solar Energy          | kWh | total_increasing
_battery_charge        | sensor.franklinwh_battery_charge        | FranklinWH Battery Charge        | kWh | total_increasing
_battery_discharge     | sensor.franklinwh_battery_discharge     | FranklinWH Battery Discharge     | kWh | total_increasing
_generator_use         | sensor.franklinwh_generator_use         | FranklinWH Generator Use         | kW  | measurement
_generator_energy      | sensor.franklinwh_generator_energy      | FranklinWH Generator Energy      | kWh | total_increasing
"""
CLOUD_ENERGY = DAILY_ENERGY + """\
_switch_1_load         | sensor.franklinwh_switch_1_load         | FranklinWH Switch 1 Load         | W   | measurement
_switch_1_lifetime_use | sensor.franklinwh_switch_1_lifetime_use | FranklinWH Switch 1 Lifetime Use | Wh  | total_increasing
_switch_2_load         | sensor.franklinwh_switch_2_load         | FranklinWH Switch 2 Load         | W   | measurement
_switch_2_lifetime_use | sensor.franklinwh_switch_2_lifetime_use | FranklinWH Switch 2 Lifetime Use | Wh  | total_increasing
_switch_3_load         | sensor.franklinwh_switch_3_load         | FranklinWH Switch 3 Load         | W   | measurement
_switch_3_lifetime_use | sensor.franklinwh_switch_3_lifetime_use | FranklinWH Switch 3 Lifetime Use | Wh  | total_increasing
_v2l_use               | sensor.franklinwh_v2l_use               | FranklinWH V2L Use               | W   | measurement
_v2l_export            | sensor.franklinwh_v2l_export            | FranklinWH V2L Export            | Wh  | total_increasing
_v2l_import            | sensor.franklinwh_v2l_import            | FranklinWH V2L Import            | Wh  | total_increasing
"""
CLOUD_POWER = """
_state_of_charge  | sensor.franklinwh_state_of_charge  | FranklinWH State Of Charge  | %  | measurement
_home_load        | sensor.franklinwh_home_load        | FranklinWH Home Load        | kW | measurement
_battery_use      | sensor.franklinwh_battery_use      | FranklinWH Battery Use      | kW | measurement
_grid_use         | sensor.franklinwh_grid_use         | FranklinWH Grid Use         | kW | measurement
_grid_status      | sensor.franklinwh_grid_status      | FranklinWH Grid Status      | -  | -
_solar_production | sensor.franklinwh_solar_production | FranklinWH Solar Production | kW | measurement
"""
CONTROLS = """
_operating_mode           | select.franklinwh_operating_mode           | FranklinWH Operating Mode           | -  | -
_export_mode              | select.franklinwh_export_mode              | FranklinWH Export Mode              | -  | -
_export_limit             | number.franklinwh_export_limit             | FranklinWH Export Limit             | kW | -
_time_of_use_reserve      | number.franklinwh_time_of_use_reserve      | FranklinWH Time Of Use Reserve      | %  | -
_self_consumption_reserve | number.franklinwh_self_consumption_reserve | FranklinWH Self Consumption Reserve | %  | -
_smart_circuit_1          | switch.franklinwh_pump                     | FranklinWH Pump                     | -  | -
_smart_circuit_2          | switch.franklinwh_oven                     | FranklinWH Oven                     | -  | -
_smart_circuit_3          | switch.franklinwh_car                      | FranklinWH Car                      | -  | -
"""


def the_device(hass, entry):
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


def table(owner, *parts):
    rows = [line.split("|") for part in parts for line in part.strip().splitlines()]
    return {owner + row[0].strip(): tuple(cell.strip() for cell in row[1:]) for row in rows}


def found(hass):
    out = {}
    for entity in er.async_get(hass).entities.values():
        shown = hass.states.get(entity.entity_id)
        out[entity.unique_id] = (
            entity.entity_id,
            # The cloud sensors have a double space in their names, which no
            # screen shows.
            " ".join(shown.name.split()),
            shown.attributes.get("unit_of_measurement", "-"),
            shown.attributes.get("state_class", "-"),
        )
    return out


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("modbus", table(SERIAL, LOCAL, DAILY_ENERGY)),
        ("cloud", table(GATEWAY, CLOUD_ENERGY, CLOUD_POWER, CONTROLS)),
        # No cloud copies of what Modbus reads: they would share its names.
        ("both", table(SERIAL, LOCAL, CLOUD_ENERGY, CONTROLS)),
    ],
)
def test_entities_of_a_connection_type_keep_their_identity(monkeypatch, kind, expected):
    async def scenario():
        async with running(monkeypatch, kind) as (hass, _):
            assert found(hass) == expected

    run(scenario())


@pytest.mark.parametrize("kind", ["modbus", "cloud", "both"])
def test_an_entry_from_before_there_was_a_device_keeps_its_names(monkeypatch, kind):
    """The registry of such an entry has the prefix in every name and no device."""

    async def scenario():
        async with running(monkeypatch, kind) as (hass, entry):
            now = found(hass)
            await hass.config_entries.async_unload(entry.entry_id)
            registry = er.async_get(hass)
            for entity in list(registry.entities.values()):
                full = now[entity.unique_id][1]
                registry.async_update_entity(
                    entity.entity_id, device_id=None, original_name=full
                )
            dr.async_get(hass).async_remove_device(the_device(hass, entry).id)
            assert len(registry.entities) == len(now)

            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert found(hass) == now
            device = the_device(hass, entry)
            assert {e.device_id for e in registry.entities.values()} == {device.id}

    run(scenario())


@pytest.mark.parametrize(
    ("kind", "prefix", "owner", "firmware"),
    [("both", "Barn", SERIAL, FIRMWARE), ("cloud", "FranklinWH", GATEWAY, None)],
)
def test_the_device_is_named_like_the_prefix(monkeypatch, kind, prefix, owner, firmware):
    async def scenario():
        async with running(monkeypatch, kind, prefix=prefix) as (hass, entry):
            device = the_device(hass, entry)
            assert (device.name, device.serial_number, device.sw_version) == (
                prefix, owner, firmware,
            )
            assert device.manufacturer == "FranklinWH" and device.model.startswith("aGate")
            name = hass.states.get(f"sensor.{prefix.lower()}_home_use").name
            assert name == f"{prefix} Home Use"

    run(scenario())


def test_the_device_shows_the_firmware_after_an_update(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "modbus", firmware="V0") as (hass, entry):
            await hass.async_block_till_done(wait_background_tasks=True)
            device = the_device(hass, entry)
            assert device.sw_version == entry.data["firmware"] == FIRMWARE

    run(scenario())


def test_merged_circuits_keep_their_identity(monkeypatch):
    site = Site()
    site.circuits["SwMerge"] = 1

    async def scenario():
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            switches = {u: v[0] for u, v in found(hass).items() if v[0].startswith("switch.")}
            assert switches == {
                f"{GATEWAY}_smart_circuit_1_2": "switch.franklinwh_pump_oven",
                f"{GATEWAY}_smart_circuit_3": "switch.franklinwh_car",
            }

    run(scenario())


def test_a_second_gateway_with_its_own_prefix_shares_no_identity(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, _):
            first = found(hass)
            await add_entry(
                hass, {"connection_type": "cloud", **CLOUD, "gateway_id": "GW2", "prefix": "Barn"}
            )
            second = {u: v for u, v in found(hass).items() if u not in first}
            assert len(second) == len(first)
            assert all(u.startswith("GW2_") for u in second)
            assert all(name.startswith("Barn ") for _, name, *_ in second.values())
            assert not any(entity_id.endswith("_2") for entity_id, *_ in second.values())

    run(scenario())


@pytest.mark.parametrize("use_sn", [True, False])
def test_yaml_entities_have_the_same_names_and_a_unique_id_on_request(monkeypatch, use_sn):
    """Set up with async_setup_component, so the schemas and defaults are used too."""
    expected = table(GATEWAY, CLOUD_ENERGY, CLOUD_POWER, CONTROLS)
    for n in (1, 2, 3):  # YAML names and groups the circuits itself
        del expected[f"{GATEWAY}_smart_circuit_{n}"]
    expected[f"{GATEWAY}_smart_circuit_1_3"] = ("switch.franklinwh_heating",)

    async def scenario():
        use_cloud(monkeypatch, Site())
        async with home() as hass:
            config = {"platform": "franklin_wh", "username": "user@example.com",
                      "password": "pw", "id": GATEWAY, "use_sn": use_sn}
            for platform in ("sensor", "number", "select", "switch"):
                extra = {"name": "Heating", "switches": [1, 3]} if platform == "switch" else {}
                assert await async_setup_component(hass, platform, {platform: [config | extra]})
            await hass.async_block_till_done()
            assert set(hass.states.async_entity_ids()) == {v[0] for v in expected.values()}
            assert set(found(hass)) == (set(expected) if use_sn else set())

    run(scenario())


@pytest.mark.parametrize("prefix", [{}, {"prefix": "FranklinWH"}])
def test_yaml_modbus_entities_keep_their_identity(monkeypatch, prefix):
    async def scenario():
        async with home() as hass, Agate().listen(monkeypatch) as local:
            config = {"platform": "franklin_wh", "host": local["host"], "port": local["port"],
                      "id": SERIAL, **prefix}
            assert await async_setup_component(hass, "sensor", {"sensor": [config]})
            await hass.async_block_till_done()
            assert found(hass) == table(SERIAL, LOCAL)

    run(scenario())
