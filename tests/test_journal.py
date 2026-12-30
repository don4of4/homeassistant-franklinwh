"""The record of requests, the diagnostics file and the prepared bug report.

The file ends up in public issues, so the first question is what is not in it.
"""

from datetime import timedelta
import json
import logging
import pathlib
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from conftest import run
from fake_cloud import reply
from fake_home import CLOUD, GATEWAY, SERIAL, Agate, Site, call, pass_time, running

from homeassistant.util import dt as dt_util

from custom_components.franklin_wh import DOMAIN, api, journal as journal_mod
from custom_components.franklin_wh.diagnostics import async_get_config_entry_diagnostics
from custom_components.franklin_wh.journal import Journal

MODE = "select.franklinwh_operating_mode"
LOG = "custom_components.franklin_wh"

PRIVATE = {
    "ownerName": "Grace Hopper", "address": "12 Harbour Street", "ssid": "HopperNet",
    "email": "grace@example.com", "phone": "2065550123", "gatewayName": "Beach house",
    "latitude": 47.6123, "longitude": -122.3344, "zipCode": "98101", "userId": 4411223,
    "ipAddress": "192.168.7.44", "fhpSn": ["10050011A00B22330044"], "note": "call Grace first",
}
SECRETS = [
    "Grace", "Hopper", "Harbour", "example.com", "2065550123", "Beach", "47.6123", "122.3344",
    "98101", "4411223", "192.168.7.44", "10050011A00B22330044", "127.0.0.1", GATEWAY, SERIAL,
    "TOKEN1", "Pump", "Barn", CLOUD["username"], '"pw"',
]


class Chatty(Site):
    """A cloud that adds personal details to every answer."""

    def __call__(self, request):
        answer = super().__call__(request)
        if answer is None:
            return None
        body = json.loads(answer.content)
        if isinstance(body.get("result"), dict):
            body["result"] |= PRIVATE
            if isinstance(area := body["result"].get("dataArea"), str) and area.startswith("{"):
                body["result"]["dataArea"] = json.dumps(json.loads(area) | PRIVATE)
        return httpx.Response(200, json=body)


def assert_private(text):
    found = [secret for secret in SECRETS if secret.lower() in text.lower()]
    assert not found


async def diagnostics(hass, entry):
    return json.loads(json.dumps(await async_get_config_entry_diagnostics(hass, entry)))


@pytest.mark.parametrize("kind", ["modbus", "cloud", "both"])
def test_the_file_identifies_nobody(monkeypatch, kind):
    async def scenario():
        site, agate = Chatty(), Agate()
        async with running(monkeypatch, kind, site=site, agate=agate, prefix="Barn") as (hass, entry):
            if kind != "modbus":
                await call(hass, "switch.turn_on", "switch.barn_pump")
                await call(hass, "select.select_option", "select.barn_operating_mode",
                           option="emergency_backup")
            site.down = agate.modbus_down = True
            await pass_time(hass)
            logging.getLogger(f"{LOG}.select").warning(
                "Cannot reach %s of %s at 192.168.7.44:9000 or fe80::1:2:3:4",
                SERIAL if kind == "modbus" else GATEWAY, CLOUD["username"],
            )
            file = await diagnostics(hass, entry)
            text = json.dumps(file)
            assert_private(text)
            assert "fe80" not in text and "Cannot reach <hidden> of <hidden>" in text
            assert file["connection_type"] == kind
            assert file["own_prefix"] is True
            return file

    file = run(scenario())
    vias = {event.get("via") for part in file["record"].values() for event in part}
    assert vias >= {"modbus": {"modbus"}, "cloud": {"cloud"}, "both": {"modbus", "cloud", "local"}}[kind]


def test_the_record_has_what_a_fault_needs(monkeypatch):
    """Requests with their answers, and the raw registers."""

    async def scenario():
        async with running(monkeypatch, "both") as (hass, entry):
            file = await diagnostics(hass, entry)
            reads = {(e["via"], e["call"]): e for e in file["record"]["reads"]}
            modes = reads["cloud", "getGatewayTouListV2"]
            assert modes["status"] == 200
            assert modes["got"]["result"]["list"][0]["soc"] == 35.0
            assert modes["got"]["result"]["list"][0]["editSocFlag"] is True
            assert reads["cloud", "sendMqtt 311"]["got"]["result"]["dataArea"]["SwMerge"] == 0
            assert reads["modbus", "1048, 1"]["got"] == [1500]
            assert reads["local", "1725"]["got"]["current_id"] == Agate().current
            assert file["states"]["modbus_battery_soc"] == "50.5"
            assert file["states"]["smart_circuit_1"] == "off"

    run(scenario())


def test_changes_and_failures_outlive_the_reads(monkeypatch):
    async def scenario():
        site = Site()
        async with running(monkeypatch, "cloud", site=site) as (hass, entry):
            await call(hass, "number.set_value", "number.franklinwh_time_of_use_reserve", value=62)
            site.down = True
            await pass_time(hass)
            later = dt_util.utcnow() + timedelta(days=3)
            monkeypatch.setattr(journal_mod.dt_util, "utcnow", lambda: later)
            record = (await diagnostics(hass, entry))["record"]
            assert record["reads"] == []
            kept = record["failures_and_changes"]
            (change,) = [e for e in kept if e.get("call") == "updateSocV2"]
            assert change["sent"]["soc"] == "62"
            assert change["got"]["code"] == 200
            assert any(e.get("error") == "ReadTimeout" for e in kept)
            assert any("keeping the last value" in e.get("log", "") for e in kept)

    run(scenario())


def test_an_error_page_and_a_refusal_are_failures(cloud_server):
    answers = {"getPowerControlSetting": httpx.Response(502, text="<html>Grace</html>"),
               "getGatewayTouListV2": reply(code=181, message="no permission for 10050011A00B22330044")}

    def override(request):
        return answers.get(request.url.path.rsplit("/", 1)[-1]) if "loginToken" in request.headers else None

    async def scenario():
        record = Journal()
        cloud_server(override=override)
        client = api.Client(api.TokenFetcher("user@example.com", "pw"), GATEWAY, journal=record)
        for read in (client.get_export_settings, client.get_tou_settings):
            with pytest.raises(Exception):  # noqa: B017, PT011 - only the record matters
                await read()
        return record.dump()["failures_and_changes"]

    page, refusal = run(scenario())
    assert (page["status"], page["bytes"]) == (502, 18)
    assert refusal["got"]["message"] == "no permission for <hidden>"


def test_the_record_stays_within_its_limits(monkeypatch):
    monkeypatch.setattr(journal_mod, "SHORT_SIZE", 10_000)
    record = Journal()
    for n in range(1000):
        record.add(n % 2 == 0, via="cloud", call=str(n), got="x" * 100)
    dump = record.dump()
    assert len(json.dumps(dump["reads"])) < 11_000
    assert dump["reads"][-1]["call"] == "999"
    assert len(dump["failures_and_changes"]) == journal_mod.IMPORTANT


async def configure(hass, entry, choice, *answers):
    flow = hass.config_entries.options
    step = await flow.async_init(entry.entry_id)
    assert step["type"] == "menu"
    step = await flow.async_configure(step["flow_id"], {"next_step_id": choice})
    for answer in answers:
        step = await flow.async_configure(step["flow_id"], answer)
    await hass.async_block_till_done()
    return step


def test_the_long_record_survives_a_reload_and_is_deleted_when_switched_off(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, entry):
            store = journal_mod._store(hass, entry)
            await configure(hass, entry, "record", {"long_record": True})
            assert entry.options == {"long_record": True}
            first = (await diagnostics(hass, entry))["record"]["reads"][0]
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            reads = (await diagnostics(hass, entry))["record"]["reads"]
            assert reads[0] == first
            assert len(reads) > 1
            assert await store.async_load()
            await configure(hass, entry, "record", {"long_record": False})
            assert await store.async_load() is None

    run(scenario())


def test_the_long_record_goes_away_with_the_entry(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, entry):
            store = journal_mod._store(hass, entry)
            await configure(hass, entry, "record", {"long_record": True})
            await hass.config_entries.async_remove(entry.entry_id)
            await hass.async_block_till_done()
            assert await store.async_load() is None

    run(scenario())


def test_nothing_is_recorded_after_the_entry_is_unloaded(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, entry):
            logger = logging.getLogger(LOG)
            first = hass.data[DOMAIN]["journal_handler"]
            assert first in logger.handlers
            for _ in range(2):
                assert await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()
            second = hass.data[DOMAIN]["journal_handler"]
            assert second in logger.handlers and first not in logger.handlers
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            assert second not in logger.handlers
            assert hass.data[DOMAIN]["journals"] == {}
            assert (await diagnostics(hass, entry))["record"] is None

    run(scenario())


def test_the_prepared_issue_has_the_facts_and_nothing_private(monkeypatch):
    async def scenario():
        site = Chatty()
        async with running(monkeypatch, "both", site=site) as (hass, entry):
            site.down = True
            await pass_time(hass)
            step = await configure(
                hass, entry, "report", {"summary": "Mode & more", "details": "It\nstopped"}
            )
            assert step["step_id"] == "report_link"
            link = step["description_placeholders"]["link"]
            assert link.startswith("https://github.com/don4of4/homeassistant-franklinwh/issues/new?")
            asked = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
            assert asked["template"] == "bug_report.yml"
            assert (asked["title"], asked["what"]) == ("Mode & more", "It\nstopped")
            assert asked["connection"] == "Local + Cloud"
            assert " on Home Assistant 20" in asked["version"]
            assert "ReadTimeout" in asked["errors"]
            assert_private(link)
            done = await hass.config_entries.options.async_configure(step["flow_id"], {})
            assert done["type"] == "create_entry"
            assert entry.options == {}

    run(scenario())


def test_a_long_description_still_gives_a_link_that_github_takes(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, entry):
            step = await configure(
                hass, entry, "report", {"summary": "Long", "details": "é long story " * 2000}
            )
            assert 3000 < len(step["description_placeholders"]["link"]) <= 7000

    run(scenario())


def test_the_issue_form_has_the_fields_that_are_filled_in():
    root = pathlib.Path(__file__).parent.parent
    form = yaml.safe_load((root / ".github/ISSUE_TEMPLATE/bug_report.yml").read_text())
    fields = {part["id"]: part for part in form["body"] if "id" in part}
    assert set(fields) >= {"version", "connection", "firmware", "what", "errors"}
    assert set(fields["connection"]["attributes"]["options"]) >= {"Local", "Cloud", "Local + Cloud"}
