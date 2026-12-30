"""Which value ends up in which sensor, and what happens to values that are missing.

Every field has its own number here, so two that are mixed up show.
"""

import json
import struct

import pytest
from conftest import run
from fake_cloud import reply
from fake_home import Agate, Site, pass_time, running, state
from test_modbus_retry import SOC, Gate

from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.franklin_wh import modbus

# -- Modbus -------------------------------------------------------------------------

LOCAL = {
    "battery_soc": "50.5", "battery_dc_voltage": "400.0", "battery_use": "1.5",
    "grid_status": "Connected", "grid_use": "-0.2", "grid_frequency": "59.98",
    "grid_voltage": "240.1", "ambient_temperature": "21.5", "cabinet_temperature": "31.2",
    "solar_power": "0.7", "home_power": "2.0", "operating_mode_local": "Time of Use",
    "reserve_soc_local": "35",
}


def shown(hass, names=LOCAL):
    return {name: state(hass, f"sensor.franklinwh_{name}") for name in names}


def local_states(monkeypatch, agate):
    async def scenario():
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            return shown(hass)

    return run(scenario())


def test_every_register_reaches_its_own_sensor(monkeypatch):
    """The registers are written out in Agate, as numbers from the wire."""
    assert local_states(monkeypatch, Agate()) == LOCAL


def test_import_and_charging_have_the_documented_signs(monkeypatch):
    agate = Agate()
    agate.registers[72][8] = 4300  # from the grid
    agate.registers[1048] = [0x10000 - 3000]  # into the battery
    got = local_states(monkeypatch, agate)
    assert (got["grid_use"], got["battery_use"]) == ("4.3", "-3.0")


@pytest.mark.parametrize(("raw", "mode"), [
    (0, "Standby"), (1, "Emergency Backup"), (2, "Self Consumption"), (3, "Time of Use"),
])
def test_the_mode_register_is_named(monkeypatch, raw, mode):
    """Not the cloud's numbering, in which 1 is Time of Use."""
    agate = Agate()
    agate.registers[15500][7] = raw
    assert local_states(monkeypatch, agate)["operating_mode_local"] == mode


@pytest.mark.parametrize(
    ("block", "register", "raw", "sensor", "expected"),
    [
        (1035, 2, 0xFFFF, "battery_soc", "unknown"),
        (1035, 3, 0xFFFF, "battery_dc_voltage", "unknown"),
        (72, 3, 0, "grid_status", "Disconnected"),
        (72, 3, 0xFFFF, "grid_status", "unknown"),  # not an outage
        (72, 16, 0xFFFF, "grid_frequency", "unknown"),
        (15500, 7, 9, "operating_mode_local", "unknown"),
        (15500, 7, 0xFFFF, "operating_mode_local", "unknown"),
        (15500, 8, 0xFFFF, "reserve_soc_local", "unknown"),
        (72, 13, 0, "grid_voltage", "unknown"),
        (72, 13, 0xFFFF, "grid_voltage", "unknown"),
        (72, 16, 0, "grid_frequency", "unknown"),
        (72, 33, 0x10000 - 55, "ambient_temperature", "-5.5"),
        (72, 33, 0x8000, "ambient_temperature", "unknown"),
        (72, 34, 0x7FFF, "cabinet_temperature", "unknown"),
        (15500, 6, 0xFFFF, "home_power", "unknown"),
        (15500, 6, 50000, "home_power", "unknown"),
    ],
)
def test_a_register_without_a_reading_is_unknown(
    monkeypatch, block, register, raw, sensor, expected
):
    agate = Agate()
    agate.registers[block][register] = raw
    assert local_states(monkeypatch, agate) == LOCAL | {sensor: expected}


def test_an_unknown_mode_is_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(modbus, "_UNKNOWN_MODES", set())
    agate = Agate()
    agate.registers[15500][7] = 9

    async def scenario():
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            await pass_time(hass)

    run(scenario())
    assert caplog.text.count("reports operating mode 9") == 1


@pytest.mark.parametrize(
    ("block", "lost"),
    [
        (1048, {"battery_use"}),
        (72, {"grid_status", "grid_use", "grid_frequency", "grid_voltage",
              "ambient_temperature", "cabinet_temperature"}),
        (15500, {"solar_power", "home_power", "operating_mode_local", "reserve_soc_local"}),
    ],
)
@pytest.mark.parametrize("how", ["refused", "too short"])
def test_a_block_that_cannot_be_read_only_blanks_its_own_sensors(monkeypatch, block, lost, how):
    agate = Agate()
    if how == "refused":
        del agate.registers[block]
    else:
        agate.registers[block] = []
        monkeypatch.setattr(Agate, "_modbus", short_answers(Agate._modbus))
    assert local_states(monkeypatch, agate) == LOCAL | dict.fromkeys(lost, "unknown")


def short_answers(serve):
    """Let the fake answer with as many registers as it has, not as asked for."""
    async def short(self, reader, writer):
        request = await reader.readexactly(12)
        addr, count = struct.unpack(">HH", request[8:])
        have = len(self.registers.get(addr, [0] * count))

        class Again:
            async def readexactly(self, _):
                return request[:10] + struct.pack(">H", min(count, have))

        await serve(self, Again(), writer)

    return short


def test_a_short_charge_reading_is_a_failed_poll_not_a_number(monkeypatch):
    agate = Agate()
    agate.registers[1035] = [0, 0, 505]
    monkeypatch.setattr(Agate, "_modbus", short_answers(Agate._modbus))
    assert set(local_states(monkeypatch, agate).values()) == {"unavailable"}


def test_an_answer_to_another_question_is_not_decoded():
    wrong = Gate({SOC: [bytes([0, 1, 0, 0, 0, 5, 1, 4, 2, 0xFF, 0xFF])] * 10})
    with pytest.raises(UpdateFailed, match=r"unexpected answer \(function 4\)"):
        wrong.poll()


def test_a_silent_agate_makes_the_sensors_unavailable_until_it_answers(monkeypatch):
    async def scenario():
        agate = Agate()
        async with running(monkeypatch, "modbus", agate=agate) as (hass, _):
            agate.modbus_down = True
            await pass_time(hass, 31)
            assert set(shown(hass).values()) == {"unavailable"}
            agate.modbus_down = False
            await pass_time(hass, 31)
            assert shown(hass) == LOCAL

    run(scenario())


# -- the cloud ------------------------------------------------------------------------

STATS = {
    "p_sun": 1.1, "p_gen": 1.2, "genStat": 1, "p_fhp": -1.3, "p_uti": 1.4, "p_load": 1.5,
    "soc": 66.0, "kwh_fhp_chg": 2.1, "kwh_fhp_di": 2.2, "kwh_uti_in": 2.3, "kwh_uti_out": 2.4,
    "kwh_sun": 2.5, "kwh_gen": 2.6, "kwh_load": 2.7,
}
USAGE = {
    "SW1ExpPower": 31, "SW2ExpPower": 32, "CarSWPower": 33, "SW1ExpEnergy": 41,
    "SW2ExpEnergy": 42, "CarSWExpEnergy": 43, "CarSWImpEnergy": 44,
}
CLOUD = {
    "solar_production": "1.1", "generator_use": "1.2", "battery_use": "-1.3", "grid_use": "1.4",
    "home_load": "1.5", "state_of_charge": "66.0", "grid_status": "NORMAL",
    "battery_charge": "2.1", "battery_discharge": "2.2", "grid_import": "2.3",
    "grid_export": "2.4", "solar_energy": "2.5", "generator_energy": "2.6", "home_use": "2.7",
    "switch_1_load": "31", "switch_2_load": "32", "switch_3_load": "33", "v2l_use": "33",
    "switch_1_lifetime_use": "41", "switch_2_lifetime_use": "42", "switch_3_lifetime_use": "43",
    "v2l_export": "43", "v2l_import": "44",
}


class Meter(Site):
    """A Site with readings."""

    def __init__(self, **stats):
        super().__init__()
        self.stats = STATS | stats

    def __call__(self, request):
        if not self.down and request.headers.get("loginToken") == self.server.token:
            if request.url.path.endswith("getDeviceCompositeInfo"):
                return reply({"runtimeData": self.stats})
            if (request.url.path.endswith("sendMqtt")
                    and json.loads(request.content)["cmdType"] == 353):
                return reply({"dataArea": json.dumps(USAGE)})
        return super().__call__(request)


def cloud_states(monkeypatch, site):
    async def scenario():
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            return shown(hass, CLOUD)

    return run(scenario())


def test_every_cloud_value_reaches_its_own_sensor(monkeypatch):
    assert cloud_states(monkeypatch, Meter()) == CLOUD


@pytest.mark.parametrize(("reason", "status"), [(None, "NORMAL"), (-1, "NORMAL"), (0, "DOWN"), (1, "OFF")])
def test_a_grid_outage_is_told_from_going_off_grid(monkeypatch, reason, status):
    """Automations use this to save energy in an outage."""
    assert cloud_states(monkeypatch, Meter(offgridreason=reason))["grid_status"] == status


@pytest.mark.parametrize(
    ("field", "sensor"), [("soc", "state_of_charge"), ("kwh_uti_in", "grid_import")]
)
def test_one_empty_value_only_blanks_its_own_sensor(monkeypatch, field, sensor):
    assert cloud_states(monkeypatch, Meter(**{field: None})) == CLOUD | {sensor: "unknown"}


def test_a_failed_poll_keeps_the_last_cloud_values(monkeypatch):
    async def scenario():
        site = Meter()
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            site.down = True
            await pass_time(hass)
            assert shown(hass, CLOUD) == CLOUD
            site.down, site.stats = False, STATS | {"soc": 70.0}
            await pass_time(hass)
            assert state(hass, "sensor.franklinwh_state_of_charge") == "70.0"

    run(scenario())
