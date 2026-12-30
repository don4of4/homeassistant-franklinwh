"""Changes to the gateway: send only what was read, report only what was done.

The real entities and the real client, against a simulated cloud.
"""

import json
from urllib.parse import parse_qsl

import httpx
import pytest
from conftest import FakeCoordinator, run
from fake_cloud import reply

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.franklin_wh import api
from custom_components.franklin_wh import number as number_mod
from custom_components.franklin_wh import select as select_mod
from custom_components.franklin_wh import switch as switch_mod

TOU = {
    "currendId": 70189,
    "stromEn": 0,
    "list": [
        {"id": 70189, "workMode": 1, "soc": 35, "oldIndex": 3},
        {"id": 70191, "workMode": 3, "soc": 100, "oldIndex": 1},
    ],
}


class Gateway:
    """Override for FakeCloud: a gateway with modes, circuits and export settings."""

    def __init__(self, **options):
        self.tou = [TOU]  # successive answers; the last one repeats
        self.mode_reply = reply({})
        self.export = {"gridFeedMaxFlag": 1, "gridFeedMax": 5.0}
        self.circuits = {"SwMerge": 0, "modeChoose": 3, "result": 0}
        for n in (1, 2, 3):
            self.circuits |= {
                f"Sw{n}Mode": 0, f"Sw{n}ProLoad": 0, f"Sw{n}MsgType": 0,
                f"Sw{n}TimeEn": [0, 0, 0, 0],
            }
        self.circuit_result = 0
        self.reads_until_applied = 0  # None: acknowledged, never applied
        self.pro_load = [0, 0, 0]
        self.fail_reads = False
        self.sent = []
        self.pending = None
        for name, value in options.items():
            assert hasattr(self, name)
            setattr(self, name, value)

    def __call__(self, request):
        path = request.url.path
        if path.endswith("getGatewayTouListV2"):
            return reply(self.tou.pop(0) if len(self.tou) > 1 else self.tou[0])
        if path.endswith("updateTouMode"):
            self.sent.append(dict(parse_qsl(request.content.decode())))
            return self.mode_reply
        if path.endswith("getPowerControlSetting"):
            return reply(self.export)
        if path.endswith("setPowerControlV2"):
            self.sent.append(json.loads(request.content))
            return reply({})
        if path.endswith("sendMqtt"):
            body = json.loads(request.content)
            if body["cmdType"] == 203:
                return reply({"dataArea": json.dumps({"pro_load": self.pro_load})})
            if body["cmdType"] == 311:
                return reply({"dataArea": json.dumps(self.circuit(body["dataArea"]))})
        return None

    def circuit(self, area):
        if area["opt"] == 1:
            self.sent.append(area)
            self.pending = self.reads_until_applied
            return {"result": self.circuit_result}
        if self.sent and self.fail_reads:
            raise httpx.ReadTimeout("")
        if self.pending is not None:
            if self.pending == 0:
                self.circuits |= {k: v for k, v in self.sent[-1].items() if k.endswith("Mode")}
            self.pending = self.pending - 1 if self.pending else None
        return self.circuits | {"selfMinSoc": 20, "touMinSoc": 35, "backupMaxSoc": 100}


def attempt(cloud_server, gateway, make, act):
    """Run act(entity) logged in; return the entity."""
    client = cloud_server(override=lambda r: gateway(r) if r.headers.get("loginToken") else None)

    async def scenario():
        c = client.client()
        await c.get_home_gateway_list()  # logs in
        entity = make(c)
        entity._client = c
        entity.async_write_ha_state = lambda: None
        attempt.entity = entity
        await act(entity)

    run(scenario())
    return attempt.entity


def mode_select(client):
    e = select_mod.OperatingModeSelect.__new__(select_mod.OperatingModeSelect)
    e.coordinator = FakeCoordinator({"operating_mode": "time_of_use"})
    return e


def circuit_switch(*indices):
    def make(client):
        e = switch_mod.SmartCircuitSwitch.__new__(switch_mod.SmartCircuitSwitch)
        e._indices = list(indices)
        e.coordinator = FakeCoordinator(api.SwitchState([False] * 3))
        return e

    return make


def export_limit(client):
    e = number_mod.ExportLimitNumber.__new__(number_mod.ExportLimitNumber)
    e._attr_native_max_value = 10.0
    e.coordinator = FakeCoordinator({})
    return e


def to_backup(entity):
    return entity.async_select_option("emergency_backup")


def turn_on(entity):
    return entity.async_turn_on()


# -- operating mode over the cloud --------------------------------------------


def test_a_mode_change_sends_the_gateways_own_values(cloud_server):
    gateway = Gateway()
    entity = attempt(cloud_server, gateway, mode_select, to_backup)
    (sent,) = gateway.sent
    assert (sent["currendId"], sent["oldIndex"], sent["stromEn"], sent["soc"]) == ("70191", "1", "0", "100")
    assert entity.current_option == "emergency_backup"


def test_an_empty_mode_list_is_asked_for_again(cloud_server):
    # The first answer serves the reserve, the second the change itself.
    gateway = Gateway(tou=[TOU, None, TOU])
    attempt(cloud_server, gateway, mode_select, to_backup)
    assert [s["currendId"] for s in gateway.sent] == ["70191"]


@pytest.mark.parametrize(
    "tou",
    [None, {}, {**TOU, "list": None}, {k: v for k, v in TOU.items() if k != "stromEn"}],
    ids=["null", "empty", "no list", "no Storm Hedge"],
)
def test_nothing_is_sent_when_the_settings_cannot_be_read(cloud_server, tou):
    """It used to send profile id 9322-9324, which is not ours, and turn Storm Hedge on."""
    gateway = Gateway(tou=[tou])
    with pytest.raises(HomeAssistantError, match="(Cannot|Could not) switch to emergency_backup"):
        attempt(cloud_server, gateway, mode_select, to_backup)
    assert gateway.sent == []
    assert attempt.entity.current_option == "time_of_use"


def test_a_mode_the_gateway_lacks_is_refused_as_over_the_local_connection(cloud_server):
    gateway = Gateway()
    with pytest.raises(ServiceValidationError, match="no programme for that mode"):
        attempt(cloud_server, gateway, mode_select, lambda e: e.async_select_option("self_consumption"))
    assert gateway.sent == []


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (reply(None, code=500, message="system busy"), "500: system busy"),
        # Not success, and not a refusal either: it may still happen.
        (reply(None, code=176, message="queued"), "yet: the gateway is offline"),
    ],
    ids=["rejected", "queued"],
)
def test_a_mode_change_that_did_not_happen_is_not_shown(cloud_server, answer, text):
    """An automation waiting for emergency_backup must not see it."""
    gateway = Gateway(mode_reply=answer)
    with pytest.raises(HomeAssistantError, match=text):
        attempt(cloud_server, gateway, mode_select, to_backup)
    assert len(gateway.sent) == 1
    assert attempt.entity.current_option == "time_of_use"
    assert attempt.entity.coordinator.refreshed == 1, "the real mode is read again"


# -- smart circuits -------------------------------------------------------------


def test_only_the_switched_circuit_is_marked_as_changed(cloud_server):
    gateway = Gateway()
    gateway.circuits |= {"Sw2MsgType": 2, "Sw2Mode": 1, "Sw3TimeEn": [1, 1, 0, 0]}
    del gateway.circuits["modeChoose"], gateway.circuits["result"]  # not always there
    entity = attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    (sent,) = gateway.sent
    assert [sent[f"Sw{n}MsgType"] for n in (1, 2, 3)] == [1, 0, 0]
    assert [sent[f"Sw{n}Mode"] for n in (1, 2, 3)] == [1, 1, 0]
    assert (sent["Sw1ProLoad"], sent["opt"]) == (0, 1)
    assert sent["Sw3TimeEn"] == [1, 1, 0, 0], "schedules are left alone"
    assert entity.coordinator.data == (True, True, False)


def test_merged_circuits_are_changed_together(cloud_server):
    gateway = Gateway()
    gateway.circuits["SwMerge"] = 1
    entity = attempt(cloud_server, gateway, circuit_switch(0, 1), turn_on)
    assert [gateway.sent[0][f"Sw{n}MsgType"] for n in (1, 2, 3)] == [1, 1, 0]
    assert entity.is_on is True


def test_a_slow_circuit_is_waited_for(cloud_server):
    gateway = Gateway(reads_until_applied=4)
    entity = attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert entity.is_on is True
    assert len(gateway.sent) == 1, "asked again for the state, not for the change"


def test_a_refused_circuit_change_is_an_error(cloud_server):
    gateway = Gateway(circuit_result=1, reads_until_applied=None)
    with pytest.raises(HomeAssistantError, match=r"refused the change \(result 1\)"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert attempt.entity.is_on is False


@pytest.mark.parametrize("scheduled", [1, 2], ids=["this circuit", "another circuit"])
def test_a_change_that_is_acknowledged_but_dropped_is_an_error(cloud_server, scheduled):
    gateway = Gateway(reads_until_applied=None)
    gateway.circuits[f"Sw{scheduled}TimeEn"] = [1, 1, 0, 0]
    with pytest.raises(HomeAssistantError, match="did not change") as err:
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert ("schedule is active" in str(err.value)) == (scheduled == 1)
    assert gateway.sent[0][f"Sw{scheduled}TimeEn"] == [1, 1, 0, 0], "never disarmed for the user"
    assert attempt.entity.is_on is False
    assert attempt.entity.coordinator.refreshed == 1


def test_a_circuit_that_cannot_be_read_back_is_an_error(cloud_server):
    gateway = Gateway(fail_reads=True)
    with pytest.raises(HomeAssistantError, match="ReadTimeout.*may have worked"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)


def test_waiting_for_a_circuit_ends_at_the_limit(cloud_server, monkeypatch):
    monkeypatch.setattr(switch_mod, "CONFIRM_LIMIT", 0.05)
    monkeypatch.setattr(switch_mod, "CONFIRM_DELAYS", (0, 60))
    with pytest.raises(HomeAssistantError, match="did not change"):
        attempt(cloud_server, Gateway(reads_until_applied=None), circuit_switch(0), turn_on)


def test_no_circuit_change_is_built_on_an_empty_reading(cloud_server):
    gateway = Gateway(circuits={})
    with pytest.raises(HomeAssistantError, match="did not report its circuit settings"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert gateway.sent == []


@pytest.mark.parametrize(
    ("modes", "expected"),
    [
        ((1, 0, 0), (True, False, False)),
        ((1, None, 2), (True, False, True)),  # unknown ones come from pro_load
    ],
)
def test_circuit_state_follows_the_mode_field(cloud_server, modes, expected):
    gateway = Gateway(pro_load=[0, 0, 1])
    for n, mode in enumerate(modes, 1):
        gateway.circuits[f"Sw{n}Mode"] = mode
    server = cloud_server(override=lambda r: gateway(r) if r.headers.get("loginToken") else None)

    async def scenario():
        client = server.client()
        await client.get_home_gateway_list()
        return await client.get_smart_switch_state()

    assert run(scenario()) == expected


# -- export settings ------------------------------------------------------------


def test_an_unknown_export_mode_is_shown_as_unknown_and_never_written(cloud_server):
    """It used to be read as solar_only, and a new limit then wrote solar_only."""
    gateway = Gateway(export={"gridFeedMaxFlag": 0, "gridFeedMax": 5.0})
    seen = []

    async def act(entity):
        seen.append(await number_mod._read_export_settings(entity._client))
        seen.append(await select_mod._read_export_settings(entity._client))
        await entity.async_set_native_value(3.0)

    with pytest.raises(HomeAssistantError, match="export mode this integration does not know"):
        attempt(cloud_server, gateway, export_limit, act)
    assert seen == [(None, 5.0)] * 2
    assert gateway.sent == []


def test_a_known_export_mode_can_be_chosen_from_an_unknown_one(cloud_server):
    gateway = Gateway(export={"gridFeedMaxFlag": 0, "gridFeedMax": 5.0})

    def make(client):
        e = select_mod.ExportModeSelect.__new__(select_mod.ExportModeSelect)
        e.coordinator = FakeCoordinator({"export_mode": None})
        return e

    attempt(cloud_server, gateway, make, lambda e: e.async_select_option("solar_only"))
    assert (gateway.sent[0]["gridFeedMaxFlag"], gateway.sent[0]["gridFeedMax"]) == (1, 5.0)
