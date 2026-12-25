"""The solar register: large arrays, and what the aGate sends when idle."""

import struct

import pytest
from conftest import run

from custom_components.franklin_wh import modbus as modbus_mod


def read(monkeypatch, solar, home=2000, grid=0, battery=0):
    async def registers(host, port, addr, count, unit=1):
        words = [0] * count
        if addr == 72:
            words[8] = grid & 0xFFFF
        elif addr == 1048:
            words[0] = battery & 0xFFFF
        elif addr == 15500:
            words[2], words[6] = solar, home
        return struct.pack(f">{count}H", *words)

    monkeypatch.setattr(modbus_mod, "_modbus_read", registers)
    monkeypatch.setattr(modbus_mod, "_LAST_RESOLVED", {})
    return run(modbus_mod._read_all_registers("host", 502))


@pytest.mark.parametrize("watts", [0, 8000, 26000, 48000])
def test_production_is_reported_up_to_what_the_service_carries(monkeypatch, watts):
    """Above 25 kW it used to say 0."""
    assert read(monkeypatch, watts)["solar_power"] == watts / 1000


@pytest.mark.parametrize("raw", [0xFFFF, 65531, 0xFF00])
def test_an_idle_array_is_zero_not_unknown(monkeypatch, raw):
    """Common at some sites, so unknown would blank the sensor for hours."""
    assert read(monkeypatch, raw)["solar_power"] == 0.0


def test_an_impossible_value_is_unknown_and_left_out_of_the_balance(monkeypatch):
    # -29 kW is far from the balance if solar is taken as 0, and was "corrected"
    # to 36.5 kW of import.
    data = read(monkeypatch, 60000, home=2000, grid=-29000)
    assert "solar_power" not in data
    assert data["grid_power"] == -29.0


def test_a_large_array_does_not_turn_export_into_import(monkeypatch):
    data = read(monkeypatch, 35000, home=2000, grid=-33000 + 65536)
    assert data["grid_power"] == -33.0
