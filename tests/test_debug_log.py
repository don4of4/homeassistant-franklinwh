"""Debug logs get pasted into public issues, so they must not identify anyone."""

import json
import logging

import httpx
from conftest import run
from fake_cloud import reply

from custom_components.franklin_wh import api, get_shared_client
from custom_components.franklin_wh.api import debug_log

GATEWAY = "10060000X00X00000000"
LOGGER = "custom_components.franklin_wh"


def test_a_debug_log_has_no_token_or_gateway(cloud_server, caplog):
    server = cloud_server()

    async def scenario():
        client = server.client(GATEWAY)
        await client.get_stats()
        await client.get_export_settings()
        await client.get_tou_settings()
        await client.get_smart_switch_state()

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        run(scenario())
    assert "getDeviceCompositeInfo" in caplog.text, "the filter in the README must catch it"
    assert "'pro_load': [1, 0, 0]" in caplog.text, "circuit states are what a report needs"
    for private in ("TOKEN1", "logintoken", GATEWAY, "user@example.com"):
        assert private.lower() not in caplog.text.lower()


def test_a_circuit_change_can_be_followed_in_the_log(cloud_server, caplog):
    """What a report about a circuit that does not switch needs (issue #6)."""
    circuits = {"SwMerge": 0, "Sw1Name": "Car charger", "Sw1Mode": 0, "Sw1ProLoad": 0,
                "Sw1MsgType": 2, "Sw1TimeEn": [1, 1, 0, 0], "Sw1AtuoEn": 1}

    def override(request):
        if not request.url.path.endswith("sendMqtt") or "loginToken" not in request.headers:
            return None
        writing = json.loads(request.content)["dataArea"]["opt"] == 1
        return reply({"dataArea": json.dumps({"result": 0} if writing else circuits)})

    client = cloud_server(override=override).client(GATEWAY)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        run(client.set_smart_switch_state(api.SwitchState([True, None, None])))
    for field in ("'SwMerge': 0", "'Sw1Mode': 1", "'Sw1ProLoad': 0", "'Sw1MsgType': 1",
                  "'Sw1TimeEn': [1, 1, 0, 0]", "'Sw1AtuoEn': 1", "{'result': 0}"):
        assert field in caplog.text
    assert "Car charger" not in caplog.text and GATEWAY not in caplog.text


def test_logging_can_be_switched_on_later(cloud_server, caplog):
    """Home Assistant's "Enable debug logging" button works on a running client."""
    server = cloud_server()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        client = server.client(GATEWAY)
        run(client.get_export_settings())
        assert caplog.text == ""
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        run(client.get_export_settings())
    assert "getPowerControlSetting" in caplog.text


def test_a_reply_that_is_not_json_does_not_break_the_request(cloud_server, caplog):
    cloud_server(override=lambda r: httpx.Response(502, text="<html>x</html>"))

    async def scenario():
        client = api.Client(api.TokenFetcher("u", "p"), GATEWAY)
        return await client.session.get("https://example.invalid/page")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert run(scenario()).status_code == 502
    assert "Response: 502 /page <14 bytes" in caplog.text


def test_creating_the_client_does_not_log_the_gateway(cloud_server, ha_client_options, caplog):
    from homeassistant.core import HomeAssistant

    cloud_server()

    async def scenario():
        await get_shared_client(HomeAssistant("/tmp"), "user@example.com", "pw", GATEWAY)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        run(scenario())
    assert ha_client_options, "the client must have been created here"
    assert GATEWAY not in caplog.text


def test_scrub_hides_text_it_does_not_know_and_keeps_numbers():
    reply_body = {
        "code": 200,
        "message": f"gateway {GATEWAY} of a.b@example.com is offline",
        "result": {
            "dataArea": json.dumps({
                "Sw1Name": "Well Pump", "Sw1Mode": 1, "Sw1TimeEn": [1, 0], "Sw1TimeSet": ["07:30"],
                "fhpSn": [GATEWAY], "name": "Time of Use",
            }),
            "email": "a.b@example.com", "nickname": "Lake House", "latitude": 47.6, "provinceId": 12,
            "phone": 2065550100, "currendId": 70189, "stromEn": 1, "p_load": 2.544,
        },
    }
    out = debug_log.scrub(reply_body)
    hidden = debug_log.HIDDEN
    assert out["message"] == f"gateway {hidden} of {hidden} is offline"
    assert out["result"]["dataArea"] == {
        "Sw1Name": hidden, "Sw1Mode": 1, "Sw1TimeEn": [1, 0], "Sw1TimeSet": ["07:30"],
        "fhpSn": [hidden], "name": "Time of Use",
    }
    assert out["result"] | {"dataArea": None} == {
        "dataArea": None, "email": hidden, "nickname": hidden, "latitude": hidden, "provinceId": hidden,
        "phone": hidden, "currendId": 70189, "stromEn": 1, "p_load": 2.544,
    }


def test_a_form_write_is_readable_without_the_gateway(cloud_server, caplog):
    cloud_server(override=lambda r: reply({}))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        run(api.Client(api.TokenFetcher("u", "p"), GATEWAY)._post_form(
            "https://example.invalid/updateTouMode", {"gatewayId": GATEWAY, "currendId": "7", "soc": "35"}
        ))
    assert "'soc': '35'" in caplog.text and GATEWAY not in caplog.text
