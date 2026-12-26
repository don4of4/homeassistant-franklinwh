"""The cloud briefly reports a daily total lower than before, or as 0.

Home Assistant warns about a small drop in a total_increasing sensor and takes a
drop of more than 10% for a new day, which counts the whole total twice. The
readings below are from a real gateway.
"""

from dataclasses import replace

import pytest
from conftest import run

from custom_components.franklin_wh import sensor as sensor_mod
from custom_components.franklin_wh.api.client import empty_stats

POLL = 300


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000.0

    monkeypatch.setattr(sensor_mod.time, "monotonic", lambda: Clock.now)
    return Clock


def reading(**totals):
    stats = empty_stats()
    return replace(stats, totals=replace(stats.totals, **totals))


def series(clock, name, polls, step=POLL):
    """Feed (home_use, value) polls and return what the sensor would report."""
    steady = sensor_mod.SteadyTotals()
    out = []
    for home_use, value in polls:
        stats = steady.apply(reading(home_use=home_use, **{name: value}))
        out.append(getattr(stats.totals, name))
        clock.now += step
    return out


def test_small_grid_import_dip_is_held(clock):
    polls = [(46.865, 70.414), (47.033, 70.41), (47.213, 70.414), (47.4, 70.418)]
    assert series(clock, "grid_import", polls) == [70.414, 70.414, 70.414, 70.418]


def test_export_reported_as_zero_is_held(clock):
    polls = [(79.341, 0.063), (79.504, 0.0), (79.681, 0.069)]
    assert series(clock, "grid_export", polls) == [0.063, 0.063, 0.069]


def test_battery_charge_drop_over_ten_percent_is_held(clock):
    polls = [(79.341, 3.382), (79.504, 2.947), (79.681, 3.382)]
    assert series(clock, "battery_charge", polls) == [3.382, 3.382, 3.382]


@pytest.mark.parametrize(
    "name",
    ["battery_charge", "battery_discharge", "grid_import", "grid_export",
     "solar", "generator"],
)
def test_midnight_restart_passes_at_once(clock, name):
    polls = [(65.7, 20.0), (0.7, 0.1), (0.9, 0.3)]
    assert series(clock, name, polls) == [20.0, 0.1, 0.3]


def test_home_use_itself(clock):
    polls = [(65.7, 0), (65.6, 0), (0.7, 0), (0.9, 0)]
    steady = sensor_mod.SteadyTotals()
    got = [steady.apply(reading(home_use=use)).totals.home_use for use, _ in polls]
    assert got == [65.7, 65.7, 0.7, 0.9]


def test_a_total_that_stays_lower_is_accepted_after_an_hour(clock):
    """A home that reports no use has no restart signal."""
    out = series(clock, "grid_import", [(0, 70.0)] + [(0, 1.0 + i) for i in range(14)])
    assert out[1:13] == [70.0] * 12
    assert out[13:] == [13.0, 14.0]


def test_midnight_missed_during_an_outage(clock):
    polls = [(5.0, 20.0), (40.0, 1.0)]
    assert series(clock, "battery_charge", polls, step=24 * 3600) == [20.0, 1.0]


def test_missing_total_is_left_alone(clock):
    assert series(clock, "solar", [(1, 5.0), (2, None), (3, 5.5)]) == [5.0, None, 5.5]


def test_other_values_are_untouched(clock):
    steady = sensor_mod.SteadyTotals()
    first = reading(home_use=1.0, switch_1_use=500.0)
    first = replace(first, current=replace(first.current, battery_soc=80.0))
    assert steady.apply(first) == first
    second = reading(home_use=2.0, switch_1_use=400.0)
    assert steady.apply(second) == second


def test_the_sensors_use_it(clock, monkeypatch):
    """Through the real setup: a dip must not reach the entity."""
    replies = [reading(home_use=79.3, grid_export=0.063),
               reading(home_use=79.5, grid_export=0.0)]

    class Client:
        async def get_stats(self):
            return replies.pop(0)

    async def shared(*_):
        return Client()

    class Coordinator:
        def __class_getitem__(cls, _):
            return cls

        def __init__(self, *_, update_method, **__):
            self.update_method = update_method

        async def async_refresh(self):
            self.data = await self.update_method()

    monkeypatch.setattr("custom_components.franklin_wh.get_shared_client", shared)
    monkeypatch.setattr(sensor_mod, "DataUpdateCoordinator", Coordinator)
    entities = []

    async def go():
        await sensor_mod._async_add_cloud_sensors(
            None, entities.extend, "u", "p", "g", "FranklinWH", "sn", None,
            tolerate_stale_data=True, skip_modbus_duplicates=True,
        )
        await entities[0].coordinator.async_refresh()

    run(go())
    export = next(e for e in entities if type(e).__name__ == "GridExportSensor")
    assert export.native_value == 0.063
