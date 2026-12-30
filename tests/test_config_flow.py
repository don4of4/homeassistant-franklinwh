"""The set-up dialog, driven through Home Assistant's own flow manager.

The aGate is a real socket and the cloud a simulated one, so what is stored in
the entry is what a user would get.
"""

import asyncio

import pytest
from conftest import run
from fake_cloud import reply
from fake_home import (
    CLOUD, FIRMWARE, GATEWAY, LOGIN, SERIAL, Agate, Site, home, running, state, use_cloud,
)

from homeassistant.config_entries import ConfigEntryState

from custom_components.franklin_wh import DOMAIN


async def start(hass, connection_type):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await submit(hass, flow, {"connection_type": connection_type})


async def submit(hass, flow, answers):
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], answers)
    await hass.async_block_till_done()
    return result


def address(local):
    return {"host": local["host"], "port": local["port"]}


def test_local_only_stores_what_the_agate_says_about_itself(monkeypatch):
    async def scenario():
        async with home() as hass, Agate().listen(monkeypatch) as local:
            form = await start(hass, "modbus")
            assert (form["type"], form["step_id"]) == ("form", "modbus")
            done = await submit(hass, form, address(local))
            assert (done["type"], done["title"]) == ("create_entry", "FranklinWH aGate X (4321)")
            entry = done["result"]
            assert entry.unique_id == SERIAL
            assert dict(entry.data) == {
                "connection_type": "modbus", **address(local),
                "serial": SERIAL, "model": "aGate X", "firmware": FIRMWARE,
            }
            assert entry.state is ConfigEntryState.LOADED

    run(scenario())


def test_cloud_only_stores_the_login_and_the_gateway(monkeypatch):
    async def scenario():
        use_cloud(monkeypatch, Site())
        async with home() as hass:
            form = await start(hass, "cloud")
            assert (form["type"], form["step_id"]) == ("form", "cloud")
            done = await submit(hass, form, LOGIN | {"prefix": "  Barn "})
            assert (done["type"], done["title"]) == ("create_entry", "FranklinWH Cloud (6789)")
            entry = done["result"]
            assert entry.unique_id == GATEWAY
            assert dict(entry.data) == {"connection_type": "cloud", **CLOUD, "prefix": "Barn"}
            assert entry.state is ConfigEntryState.LOADED

    run(scenario())


def test_local_and_cloud_asks_for_both_and_stores_both(monkeypatch):
    async def scenario():
        # The cloud knows the aGate by the serial number that it reports locally.
        use_cloud(monkeypatch, Site()).gateways = [GATEWAY, SERIAL]
        async with home() as hass, Agate().listen(monkeypatch) as local:
            form = await submit(hass, await start(hass, "both"), address(local))
            assert (form["type"], form["step_id"]) == ("form", "cloud")
            done = await submit(hass, form, LOGIN)
            assert (done["type"], done["title"]) == ("create_entry", "FranklinWH aGate X (4321)")
            entry = done["result"]
            assert entry.unique_id == SERIAL
            assert dict(entry.data) == {
                "connection_type": "both", **address(local), **LOGIN, "gateway_id": SERIAL,
                "serial": SERIAL, "model": "aGate X", "firmware": FIRMWARE, "prefix": "FranklinWH",
            }
            assert entry.state is ConfigEntryState.LOADED

    run(scenario())


def test_an_answer_in_pieces_is_still_an_agate(monkeypatch):
    """TCP may split an answer anywhere."""

    class Pieces(Agate):
        async def _modbus(self, reader, writer):
            class Slow:
                def write(self, data):
                    self.rest = data[10:]
                    writer.write(data[:10])

                def close(self):
                    pass

            slow = Slow()
            await super()._modbus(reader, slow)
            await asyncio.sleep(0.02)
            writer.write(slow.rest)
            writer.close()

    async def scenario():
        async with home() as hass, Pieces().listen(monkeypatch) as local:
            done = await submit(hass, await start(hass, "modbus"), address(local))
            assert done["type"] == "create_entry"

    run(scenario())


def nothing_there(agate):
    agate.modbus_down = True


def another_device(agate):
    agate.registers[0] = [0, 0]


def no_modbus_map(agate):
    del agate.registers[0]


def no_identity(agate):
    del agate.registers[4]


@pytest.mark.parametrize("problem", [nothing_there, another_device, no_modbus_map, no_identity])
def test_an_address_without_an_agate_is_asked_for_again(monkeypatch, problem):
    async def scenario():
        broken, good = Agate(), Agate()
        problem(broken)
        async with (
            home() as hass,
            broken.listen(monkeypatch) as wrong,
            good.listen(monkeypatch) as right,
        ):
            form = await submit(hass, await start(hass, "modbus"), address(wrong))
            assert (form["type"], form["step_id"]) == ("form", "modbus")
            assert form["errors"] == {"base": "cannot_connect"}
            assert not hass.config_entries.async_entries(DOMAIN)
            done = await submit(hass, form, address(right))
            assert done["type"] == "create_entry"

    run(scenario())


def test_an_address_where_nothing_listens_is_asked_for_again(monkeypatch):
    async def scenario():
        async with Agate().listen(monkeypatch) as local:
            closed = address(local)
        async with home() as hass:
            form = await submit(hass, await start(hass, "modbus"), closed)
            assert form["errors"] == {"base": "cannot_connect"}

    run(scenario())


def test_a_wrong_password_can_be_corrected_in_the_same_dialog(monkeypatch):
    async def scenario():
        server = use_cloud(monkeypatch, Site(), password="wrong")
        async with home() as hass:
            form = await submit(hass, await start(hass, "cloud"), LOGIN)
            assert (form["type"], form["step_id"]) == ("form", "cloud")
            assert form["errors"] == {"base": "invalid_auth"}
            assert "2 chances" in form["description_placeholders"]["detail"]
            assert server.logins == 1, "three wrong attempts lock the account"
            server.password_ok = True
            assert (await submit(hass, form, LOGIN))["type"] == "create_entry"

    run(scenario())


def test_a_cloud_problem_in_the_second_step_keeps_the_agate_from_the_first(monkeypatch):
    async def scenario():
        site = Site()
        use_cloud(monkeypatch, site).gateways = [SERIAL]
        async with home() as hass, Agate().listen(monkeypatch) as local:
            form = await submit(hass, await start(hass, "both"), address(local))
            site.down = True
            form = await submit(hass, form, LOGIN)
            assert form["errors"] == {"base": "cloud_unavailable"}
            site.down = False
            done = await submit(hass, form, LOGIN)
            assert (done["data"]["serial"], done["data"]["port"]) == (SERIAL, local["port"])

    run(scenario())


@pytest.mark.parametrize("kind", ["modbus", "cloud", "both"])
def test_the_same_gateway_cannot_be_added_twice(monkeypatch, kind):
    async def scenario():
        use_cloud(monkeypatch, Site()).gateways = [GATEWAY if kind == "cloud" else SERIAL]
        async with home() as hass, Agate().listen(monkeypatch) as local:
            for expected in ("create_entry", "abort"):
                result = await start(hass, kind)
                if kind != "cloud":
                    result = await submit(hass, result, address(local))
                if result["type"] == "form":
                    result = await submit(hass, result, LOGIN)
                assert result["type"] == expected
            assert result["reason"] == "already_configured"
            assert len(hass.config_entries.async_entries(DOMAIN)) == 1

    run(scenario())


def reauth_flows(hass):
    return [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]


@pytest.mark.parametrize("kind", ["cloud", "both"])
def test_a_refused_password_is_asked_for_and_the_new_one_brings_everything_back(monkeypatch, kind):
    async def scenario():
        site = Site()
        async with running(monkeypatch, kind, site=site) as (hass, entry):
            await hass.config_entries.async_unload(entry.entry_id)
            site.server.password_ok, site.server.logins = False, 0
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            (flow,) = reauth_flows(hass)
            assert flow["step_id"] == "reauth_confirm"
            assert site.server.logins == 1, "four platforms, one attempt"
            assert state(hass, "sensor.franklinwh_v2l_export") == "unavailable"

            form = await submit(hass, flow, {"password": "still wrong"})
            assert form["errors"] == {"base": "invalid_auth"}
            assert entry.data["password"] == "pw"

            site.server.password_ok = True
            done = await submit(hass, form, {"password": "NEW"})
            assert (done["type"], done["reason"]) == ("abort", "reauth_successful")
            assert entry.data["password"] == "NEW"
            assert entry.data["connection_type"] == kind, "the rest of the entry is kept"
            assert reauth_flows(hass) == []
            assert state(hass, "sensor.franklinwh_v2l_export") == "0"
            assert state(hass, "number.franklinwh_export_limit") == "5.0"

    run(scenario())


def test_the_dialog_names_the_account_and_only_the_end_of_the_gateway(monkeypatch):
    async def scenario():
        async with running(monkeypatch, "cloud") as (hass, entry):
            entry.async_start_reauth(hass)
            await hass.async_block_till_done()
            (flow,) = reauth_flows(hass)
            form = await hass.config_entries.flow.async_configure(flow["flow_id"])
            shown = form["description_placeholders"]
            assert (shown["username"], shown["gateway"]) == ("user@example.com", "6789")

    run(scenario())


def test_a_login_that_works_for_a_gateway_that_does_not_is_not_stored(monkeypatch):
    class NotMine(Site):
        def __call__(self, request):
            if request.url.path.endswith("getDeviceCompositeInfo"):
                return reply(None) if request.headers["loginToken"] == self.server.token else None
            return super().__call__(request)

    async def scenario():
        use_cloud(monkeypatch, NotMine())
        async with home() as hass:
            form = await submit(hass, await start(hass, "cloud"), LOGIN)
            assert form["errors"] == {"base": "gateway_unreadable"}
            assert not hass.config_entries.async_entries(DOMAIN)

    run(scenario())


# -- finding the gateway ------------------------------------------------------


def choices(form):
    (field,) = form["data_schema"].schema.values()
    return [option["value"] for option in field.config["options"]]


def test_with_several_gateways_you_choose_one_and_then_the_other(monkeypatch):
    async def scenario():
        server = use_cloud(monkeypatch, Site())
        server.gateways = ["GW1", "GW2"]
        async with home() as hass:
            form = await submit(hass, await start(hass, "cloud"), LOGIN)
            assert (form["type"], form["step_id"]) == ("form", "gateway")
            assert choices(form) == ["GW1", "GW2"]
            assert server.logins == 1
            done = await submit(hass, form, {"gateway_id": "GW2"})
            assert (done["type"], done["data"]["gateway_id"]) == ("create_entry", "GW2")

            # One is left, so there is nothing to ask.
            done = await submit(hass, await start(hass, "cloud"), LOGIN | {"prefix": "Barn"})
            assert (done["type"], done["data"]["gateway_id"]) == ("create_entry", "GW1")
            assert len(hass.config_entries.async_entries(DOMAIN)) == 2

    run(scenario())


def test_an_agate_that_is_not_on_the_account_is_not_paired_without_asking(monkeypatch):
    """Readings of one house and controls of another would look like one system."""

    async def scenario():
        use_cloud(monkeypatch, Site())  # has GATEWAY; the aGate says SERIAL
        async with home() as hass, Agate().listen(monkeypatch) as local:
            form = await submit(hass, await start(hass, "both"), address(local))
            form = await submit(hass, form, LOGIN)
            assert (form["step_id"], choices(form)) == ("gateway", [GATEWAY])

    run(scenario())


@pytest.mark.parametrize("answer", [[], None, "?", [{"name": "no id"}]])
def test_without_a_usable_list_the_id_can_be_typed(monkeypatch, answer):
    class NoList(Site):
        def __call__(self, request):
            if request.url.path.endswith("getHomeGatewayList"):
                return reply(answer)
            return super().__call__(request)

    async def scenario():
        use_cloud(monkeypatch, NoList())
        async with home() as hass:
            form = await submit(hass, await start(hass, "cloud"), LOGIN)
            assert (form["step_id"], form["errors"]) == ("gateway", {})
            done = await submit(hass, form, {"gateway_id": f" {GATEWAY} "})
            assert (done["type"], done["data"]["gateway_id"]) == ("create_entry", GATEWAY)

    run(scenario())


def test_a_chosen_gateway_that_cannot_be_read_can_be_tried_again(monkeypatch):
    async def scenario():
        site = Site()
        use_cloud(monkeypatch, site).gateways = ["GW1", "GW2"]
        async with home() as hass:
            form = await submit(hass, await start(hass, "cloud"), LOGIN)
            site.down = True
            form = await submit(hass, form, {"gateway_id": "GW1"})
            assert (form["step_id"], form["errors"]) == ("gateway", {"base": "cloud_unavailable"})
            site.down = False
            assert (await submit(hass, form, {"gateway_id": "GW1"}))["type"] == "create_entry"

    run(scenario())


# -- changing an entry --------------------------------------------------------


async def reconfigure(hass, entry, choice=None):
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    if choice:
        assert (form["type"], form["menu_options"]) == ("menu", ["address", "account"])
        form = await submit(hass, form, {"next_step_id": choice})
    return form


@pytest.mark.parametrize("kind", ["modbus", "both"])
def test_the_address_can_change_and_everything_else_stays(monkeypatch, kind):
    async def scenario():
        moved = Agate()
        moved.registers[15500][8] = 77
        moved.registers[4][40:48] = [0x5631] + [0] * 7  # "V1": updated meanwhile
        async with running(monkeypatch, kind) as (hass, entry), moved.listen(monkeypatch) as new:
            before = dict(entry.data)
            form = await reconfigure(hass, entry, "address" if kind == "both" else None)
            assert form["step_id"] == "address"
            done = await submit(hass, form, address(new))
            assert (done["type"], done["reason"]) == ("abort", "reconfigure_successful")
            assert dict(entry.data) == before | address(new) | {"firmware": "V1"}
            assert state(hass, "sensor.franklinwh_reserve_soc_local") == "77"

    run(scenario())


def test_the_address_of_another_agate_is_refused(monkeypatch):
    async def scenario():
        other = Agate()
        other.registers[4][48] ^= 1  # another serial number
        async with (
            running(monkeypatch, "modbus") as (hass, entry),
            other.listen(monkeypatch) as wrong,
        ):
            before = dict(entry.data)
            form = await submit(hass, await reconfigure(hass, entry), address(wrong))
            assert form["errors"] == {"base": "other_gateway"}
            form = await submit(hass, form, {"host": "127.0.0.1", "port": 1})
            assert form["errors"] == {"base": "cannot_connect"}
            assert dict(entry.data) == before
            assert entry.state is ConfigEntryState.LOADED

    run(scenario())


@pytest.mark.parametrize("kind", ["cloud", "both"])
def test_the_account_can_change_if_it_can_read_the_same_gateway(monkeypatch, kind):
    async def scenario():
        site = Site()
        async with running(monkeypatch, kind, site=site) as (hass, entry):
            before = dict(entry.data)
            form = await reconfigure(hass, entry, "account" if kind == "both" else None)
            assert form["step_id"] == "account"
            new = {"username": "other@example.com", "password": "new"}
            site.server.password_ok = False
            form = await submit(hass, form, new)
            assert form["errors"] == {"base": "invalid_auth"}
            assert dict(entry.data) == before
            site.server.password_ok = True
            done = await submit(hass, form, new)
            assert (done["type"], done["reason"]) == ("abort", "reconfigure_successful")
            assert dict(entry.data) == before | new
            assert state(hass, "number.franklinwh_export_limit") == "5.0"

    run(scenario())
