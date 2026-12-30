"""Code 181 on the smart-circuit read must not cost the other cloud sensors.

get_stats() reads the main values and the circuit loads side by side. The server
sometimes refuses the second (richo/franklinwh-python#38), and that used to
throw the first away as well.
"""

import json

import pytest
from conftest import run
from fake_cloud import STATS, USAGE, reply

from custom_components.franklin_wh import api, config_flow, sensor


class Usage:
    """Answers command 353 with 181 while `refused`, else with `value`."""

    refused = True
    value = 1.5

    def __call__(self, request):
        path = request.url.path
        if path.endswith("getDeviceCompositeInfo") and request.headers["loginToken"]:
            return reply({"runtimeData": dict.fromkeys(STATS, 7)})
        if path.endswith("sendMqtt") and json.loads(request.content)["cmdType"] == 353:
            if self.refused:
                return reply(code=181, message="Operation without permission")
            return reply({"dataArea": json.dumps(dict.fromkeys(USAGE, self.value))})
        return None


CIRCUIT_SENSORS = [
    name for name in sensor._CLOUD_ONLY_SENSOR_CLASSES if name.startswith(("Sw", "V2L"))
]


def values(stats):
    class Coordinator:
        data = stats

    names = sensor._CLOUD_ONLY_SENSOR_CLASSES + sensor._MODBUS_DUPLICATE_SENSOR_CLASSES
    return {
        name: getattr(sensor, name)(Coordinator(), "FranklinWH", None).native_value
        for name in names
    }


def test_without_an_earlier_reading_only_the_circuit_sensors_are_unknown(cloud_server):
    got = values(run(cloud_server(override=Usage()).client().get_stats()))
    assert len(CIRCUIT_SENSORS) == 9
    assert {name for name, value in got.items() if value is None} == set(CIRCUIT_SENSORS)
    assert got["HomeUseSensor"] == got["FranklinBatterySensor"] == 7


def test_the_last_circuit_values_stay_while_the_server_refuses(cloud_server):
    usage = Usage()
    client = cloud_server(override=usage).client()

    async def go():
        usage.refused = False
        await client.get_stats()
        usage.refused = True
        during = await client.get_stats()
        usage.refused, usage.value = False, 2.5
        return during, await client.get_stats()

    during, after = run(go())
    assert during.current.solar_production == 7
    assert all(values(during)[name] == 1.5 for name in CIRCUIT_SENSORS)
    assert all(values(after)[name] == 2.5 for name in CIRCUIT_SENSORS)


def test_other_failures_of_the_same_read_still_count_as_failures(cloud_server):
    def offline(request):
        if request.url.path.endswith("sendMqtt"):
            return reply(code=136, message="offline")
        return None

    with pytest.raises(api.GatewayOfflineException):
        run(cloud_server(override=offline).client().get_stats())


def test_setup_accepts_a_system_without_the_module(cloud_server):
    cloud_server(override=Usage())
    assert run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "pw"), "GW123")) is None
