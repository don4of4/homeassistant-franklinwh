"""Gateways whose smart circuits are switched with command 387 (issue #6).

The simulated one also accepts, stores and reports changes made with the older
command 311 without switching anything, as the gateway in issue #6 did. The reply
to 387 has the shape captured from the app in richo/franklinwh-python#35.
"""

import json

import httpx
import pytest
from conftest import run
from fake_cloud import reply
from test_control_writes import Gateway, attempt, circuit_switch, turn_on

from homeassistant.exceptions import HomeAssistantError

from custom_components.franklin_wh import api
from custom_components.franklin_wh.api import client as client_mod


class NewerGateway(Gateway):
    """Obeys 387; a write to 311 is stored and reported back, nothing more."""

    def __init__(self, merge=(0, 0), actions=(1, 1, 1), **options):
        self.silent = 0  # how many reads of 387 stay unanswered
        self.obeys = True
        self.result = 0
        super().__init__(**options)
        self.circuits["SwMerge"] = int(any(merge))
        self.block = {
            "opt": 0,
            "merge": list(merge),
            "smartSwitch": [
                {
                    "index": n, "name": f"Circuits {n}", "socThreshold": 20,
                    "openAction": action, "openStatus": 0,
                    "schedule": {"mode": 2, "repeat": [0] * 7, "cycleInterval": 15,
                                 "nextCycleStart": "", "nextCycleEnd": ""},
                }
                for n, action in enumerate(actions, 1)
            ],
            "cmd": 372,
        }
        self.reads = []
        self.sent_newer = []

    def __call__(self, request):
        if not request.url.path.endswith("sendMqtt"):
            return super().__call__(request)
        body = json.loads(request.content)
        area = body["dataArea"]
        if body["cmdType"] != 387:
            self.reads.append(body["cmdType"])
            return super().__call__(request)
        if area["opt"] == 1:
            self.sent_newer.append(area)
            if self.obeys and self.result == 0:
                self.block = area | {"opt": 0}
            return reply({"dataArea": json.dumps({"opt": 1, "result": self.result})})
        self.reads.append(387)
        if self.silent:
            self.silent -= 1
            raise httpx.ReadTimeout("")
        return reply({"dataArea": json.dumps(self.block)})


def turn_off(entity):
    return entity.async_turn_off()


def actions(area):
    return [c["openAction"] for c in area["smartSwitch"]]


def test_the_command_the_gateway_acts_on_is_used(cloud_server):
    gateway = NewerGateway()
    entity = attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert gateway.sent == [], "311 would be stored and ignored"
    assert [actions(a) for a in gateway.sent_newer] == [[2, 1, 1]]
    assert entity.coordinator.data == (True, False, False)


def test_merged_circuits_stay_merged_and_switch_together(cloud_server):
    gateway = NewerGateway(merge=(1, 2), actions=(1, 1, 2))
    before = json.loads(json.dumps(gateway.block))
    entity = attempt(cloud_server, gateway, circuit_switch(0, 1), turn_on)
    (sent,) = gateway.sent_newer
    assert sent["merge"] == [1, 2], "without it the gateway separates them"
    assert actions(sent) == [2, 2, 2]
    for circuit in sent["smartSwitch"] + before["smartSwitch"]:
        del circuit["openAction"]
    assert sent["smartSwitch"] == before["smartSwitch"], "names and schedules are left alone"
    assert entity.is_on is True


def test_merged_circuits_are_switched_off_together(cloud_server):
    gateway = NewerGateway(merge=(1, 2), actions=(2, 2, 2))
    entity = attempt(cloud_server, gateway, circuit_switch(0, 1), turn_off)
    assert actions(gateway.sent_newer[0]) == [1, 1, 2]
    assert entity.is_on is False


def test_half_of_a_merged_pair_is_never_switched(cloud_server):
    gateway = NewerGateway(merge=(1, 2))
    with pytest.raises(HomeAssistantError, match="are merged"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert gateway.sent_newer == gateway.sent == []


def test_a_change_the_gateway_ignores_is_an_error(cloud_server):
    gateway = NewerGateway()
    gateway.obeys = False
    with pytest.raises(HomeAssistantError, match="did not change"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert attempt.entity.is_on is False


def test_a_change_the_gateway_refuses_is_an_error(cloud_server):
    gateway = NewerGateway()
    gateway.result = 1
    with pytest.raises(HomeAssistantError, match=r"refused the change \(result 1\)"):
        attempt(cloud_server, gateway, circuit_switch(0), turn_on)


def read_states(cloud_server, gateway, times, between=None):
    server = cloud_server(override=lambda r: gateway(r) if r.headers.get("loginToken") else None)

    async def scenario():
        client = server.client()
        await client.get_home_gateway_list()  # logs in
        states = []
        for n in range(times):
            if between:
                between(n)
            try:
                states.append(await client.get_smart_switch_state())
            except Exception as err:  # noqa: BLE001 - compared by the test
                states.append(type(err))
        return states

    return run(scenario())


def test_the_state_comes_from_the_newer_command(cloud_server):
    gateway = NewerGateway(actions=(2, 1, 7))
    gateway.circuits |= {"Sw1Mode": 0, "Sw2Mode": 1}  # stored, not obeyed
    assert read_states(cloud_server, gateway, 2) == [(True, False, None)] * 2
    assert gateway.reads == [387, 387]


def test_one_missed_answer_does_not_settle_for_the_older_command(cloud_server):
    gateway = NewerGateway(actions=(2, 1, 1))
    gateway.silent = 1
    assert read_states(cloud_server, gateway, 2) == [(False, False, False), (True, False, False)]


def test_an_older_gateway_is_soon_left_alone(cloud_server):
    gateway = NewerGateway()
    gateway.silent = 99
    read_states(cloud_server, gateway, 5)
    assert gateway.reads == [387, 311] * client_mod.CIRCUIT_PROBE_TRIES + [311, 311]


def test_reading_back_a_change_does_not_wait_for_the_newer_command(cloud_server):
    """The read-back has a time limit, and an older gateway never answers 387."""
    gateway = NewerGateway()
    gateway.silent = 99
    entity = attempt(cloud_server, gateway, circuit_switch(0), turn_on)
    assert entity.is_on is True
    assert gateway.reads.count(387) == 1


def test_silence_while_the_gateway_is_offline_proves_nothing(cloud_server):
    gateway = NewerGateway(actions=(2, 1, 1))
    offline = NewerGateway()
    offline.circuit = lambda area: (_ for _ in ()).throw(httpx.ReadTimeout(""))
    offline.silent = 99
    current = {"gateway": offline}

    def between(n):
        if n == 5:
            current["gateway"] = gateway

    states = read_states(cloud_server, lambda r: current["gateway"](r), 6, between)
    assert states == [httpx.ReadTimeout] * 5 + [(True, False, False)]


@pytest.mark.parametrize(
    "answer",
    [None, {}, {"merge": [0, 0]}, {"merge": [0, 0], "smartSwitch": [{"index": 1, "openAction": 1}]},
     {"smartSwitch": [{"index": n, "openAction": 1} for n in (1, 2, 3)]}],
    ids=["null", "empty", "no circuits", "one circuit", "no merge"],
)
def test_an_unusable_answer_is_not_built_on(cloud_server, answer):
    gateway = NewerGateway()
    gateway.block = answer
    assert read_states(cloud_server, gateway, 1) == [(False, False, False)]
    assert gateway.reads == [387, 311]


def blank_gateway():
    """Without the newer module: 387 is answered, but with nothing set."""
    gateway = NewerGateway(actions=(0, 0, 0))
    gateway.block["merge"] = []
    gateway.circuits |= {"Sw1Mode": 1}
    return gateway


def test_a_blank_answer_leaves_the_older_command_in_use(cloud_server):
    gateway = blank_gateway()
    assert read_states(cloud_server, gateway, 5) == [(True, False, False)] * 5
    assert gateway.reads == [387, 311] * client_mod.CIRCUIT_PROBE_TRIES + [311, 311]


def test_a_gateway_with_a_blank_answer_is_switched_with_the_older_command(cloud_server):
    gateway = blank_gateway()
    entity = attempt(cloud_server, gateway, circuit_switch(1), turn_on)
    assert gateway.sent_newer == []
    assert [area["Sw2Mode"] for area in gateway.sent] == [1]
    assert entity.is_on is True


def test_one_circuit_that_is_set_is_enough_for_the_newer_command(cloud_server):
    gateway = NewerGateway(actions=(2, 0, 0))
    assert read_states(cloud_server, gateway, 1) == [(True, None, None)]
    assert gateway.reads == [387]


def test_a_refused_login_is_not_taken_for_an_older_gateway(cloud_server):
    server = cloud_server(password="wrong")

    async def scenario():
        with pytest.raises(api.CREDENTIAL_ERRORS):
            await server.client().get_smart_switch_state()

    run(scenario())
    assert server.logins == 1
