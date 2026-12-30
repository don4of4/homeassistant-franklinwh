"""Actions as automations call them, down to what reaches the battery.

The entity classes on their own are covered in test_control_writes.py. Here the
call goes through Home Assistant: its limits, its options, its parallel calls.
"""

import asyncio

import httpx
import pytest
from conftest import run
from fake_home import GATEWAY, Agate, Site, call, home, pass_time, running, state, use_cloud

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component

LIMIT = "number.franklinwh_export_limit"
EXPORT = "select.franklinwh_export_mode"
MODE = "select.franklinwh_operating_mode"
TOU_RESERVE = "number.franklinwh_time_of_use_reserve"
SELF_RESERVE = "number.franklinwh_self_consumption_reserve"


# -- grid export ----------------------------------------------------------------

SOLAR, BATTERY_TOO, NONE = 1, 2, 3  # gridFeedMaxFlag


@pytest.mark.parametrize(
    ("before", "change", "sent", "shown"),
    [
        # (mode, kW), change, (mode, solar kW, battery kW), (mode, limit) as shown
        ((SOLAR, 5.0), 3.5, (SOLAR, 3.5, 0.0), ("solar_only", "3.5")),
        ((BATTERY_TOO, 5.0), 3.5, (BATTERY_TOO, 3.5, -1.0), ("solar_and_apower", "3.5")),
        ((BATTERY_TOO, 5.0), 10, (BATTERY_TOO, -1.0, -1.0), ("solar_and_apower", "10.0")),
        ((SOLAR, 5.0), "solar_and_apower", (BATTERY_TOO, 5.0, -1.0), ("solar_and_apower", "5.0")),
        ((BATTERY_TOO, -1.0), "solar_only", (SOLAR, -1.0, 0.0), ("solar_only", "10.0")),
        ((BATTERY_TOO, 5.0), "no_export", (NONE, 0.0, 0.0), ("no_export", "0.0")),
        ((NONE, 0.0), "solar_only", (SOLAR, -1.0, 0.0), ("solar_only", "10.0")),
        # A limit of 0 that the user set is not the 0 that belongs to no_export.
        ((SOLAR, 0.0), "solar_and_apower", (BATTERY_TOO, 0.0, -1.0), ("solar_and_apower", "0.0")),
    ],
)
def test_an_export_change_sends_the_whole_setting(monkeypatch, before, change, sent, shown):
    """-1 is no limit. The battery may only export if the mode says so."""

    async def scenario():
        site = Site()
        site.export |= {"gridFeedMaxFlag": before[0], "gridFeedMax": before[1]}
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            if isinstance(change, str):
                await call(hass, "select.select_option", EXPORT, option=change)
            else:
                await call(hass, "number.set_value", LIMIT, value=change)
            ((endpoint, body),) = site.writes
            assert endpoint == "setPowerControlV2"
            assert body == {
                "gatewayId": GATEWAY, "lang": "EN_US",
                "gridFeedMaxFlag": sent[0], "gridFeedMax": sent[1],
                "globalGridDischargeMax": sent[2],
                "gridMax": 48.0,  # other settings go back as they were read
            }
            await pass_time(hass)
            assert (state(hass, EXPORT), state(hass, LIMIT)) == shown

    run(scenario())


@pytest.mark.parametrize("value", [3, 10])
def test_a_limit_that_no_export_would_drop_is_an_error(monkeypatch, value):
    async def scenario():
        site = Site()
        site.export |= {"gridFeedMaxFlag": NONE, "gridFeedMax": 0.0}
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            with pytest.raises(HomeAssistantError, match="Choose another export mode first"):
                await call(hass, "number.set_value", LIMIT, value=value)
            await call(hass, "number.set_value", LIMIT, value=0)  # already so
            assert site.writes == []

    run(scenario())


@pytest.mark.parametrize("first", ["mode", "limit"])
def test_export_mode_and_limit_changed_at_once_both_count(monkeypatch, first):
    """Each sends the other along, so the second needs the first's result."""

    async def scenario():
        site = Site()  # solar_only, 5 kW
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            mode = call(hass, "select.select_option", EXPORT, option="solar_and_apower")
            limit = call(hass, "number.set_value", LIMIT, value=3)
            await asyncio.gather(*((mode, limit) if first == "mode" else (limit, mode)))
            assert (site.export["gridFeedMaxFlag"], site.export["gridFeedMax"]) == (BATTERY_TOO, 3.0)
            await pass_time(hass)
            assert (state(hass, EXPORT), state(hass, LIMIT)) == ("solar_and_apower", "3.0")

    run(scenario())


@pytest.mark.parametrize(
    ("entity_id", "value"),
    [(LIMIT, 10.5), (LIMIT, -1), (TOU_RESERVE, 101), (TOU_RESERVE, -1)],
)
def test_a_value_out_of_range_is_not_sent(monkeypatch, entity_id, value):
    """A limit of -1 would mean no limit to FranklinWH."""

    async def scenario():
        site = Site()
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            with pytest.raises(ServiceValidationError):
                await call(hass, "number.set_value", entity_id, value=value)
            assert site.writes == []

    run(scenario())


def test_a_reserve_below_the_gateways_own_minimum_is_not_sent(monkeypatch):
    async def scenario():
        site = Site()
        for profile in site.modes["list"]:
            profile |= {"minSoc": 5.0, "maxSoc": 100.0}
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            with pytest.raises(ServiceValidationError):
                await call(hass, "number.set_value", TOU_RESERVE, value=4)
            assert site.writes == []
            await call(hass, "number.set_value", TOU_RESERVE, value=5)
            assert state(hass, TOU_RESERVE) == "5.0"

    run(scenario())


# -- operating mode and reserves --------------------------------------------------


@pytest.mark.parametrize(
    ("active", "option", "sent"),
    [
        (70189, "self_consumption", ("70190", "2", "2", "20")),
        (70189, "emergency_backup", ("70191", "3", "1", "100")),
        (70191, "time_of_use", ("70189", "1", "3", "35")),
    ],
)
def test_a_mode_change_keeps_reserve_and_storm_hedge(monkeypatch, active, option, sent):
    async def scenario():
        site = Site()
        site.modes["currendId"] = active
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            await call(hass, "select.select_option", MODE, option=option)
            ((endpoint, body),) = site.writes
            assert endpoint == "updateTouMode"
            assert body == {
                "gatewayId": GATEWAY, "lang": "EN_US", "stromEn": "1",
                **dict(zip(("currendId", "workMode", "oldIndex", "soc"), sent)),
            }
            await pass_time(hass)
            assert state(hass, MODE) == option

    run(scenario())


@pytest.mark.parametrize("reserve", [0, 62])
def test_a_mode_change_sends_the_reserve_that_was_just_set(monkeypatch, reserve):
    """0 is a reserve too, not a missing one."""

    async def scenario():
        site = Site()
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            await call(hass, "number.set_value", SELF_RESERVE, value=reserve)
            await call(hass, "select.select_option", MODE, option="self_consumption")
            assert site.writes[-1][1]["soc"] == str(reserve)
            await pass_time(hass)
            assert float(state(hass, SELF_RESERVE)) == reserve
            assert state(hass, TOU_RESERVE) == "35.0"

    run(scenario())


@pytest.mark.parametrize("missing", ["id", "soc"])
def test_a_mode_without_its_id_or_reserve_is_not_switched_to(monkeypatch, missing):
    async def scenario():
        site = Site()
        del site.profile(2)[missing]
        site.circuit = lambda area: {"SwMerge": 0, "selfMinSoc": "n/a"}  # the other source
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            with pytest.raises(HomeAssistantError):
                await call(hass, "select.select_option", MODE, option="self_consumption")
            assert site.writes == []
            assert state(hass, MODE) == "time_of_use"

    run(scenario())


def test_a_reserve_that_cannot_be_read_back_is_an_error(monkeypatch):
    class Lost(Site):
        def __call__(self, request):
            if self.writes and request.url.path.endswith("getGatewayTouListV2"):
                raise httpx.ReadTimeout("")
            return super().__call__(request)

    async def scenario():
        site = Lost()
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            with pytest.raises(HomeAssistantError, match="could not be read back.*ReadTimeout"):
                await call(hass, "number.set_value", TOU_RESERVE, value=62)
            assert len(site.writes) == 1

    run(scenario())


def test_with_a_local_connection_a_mode_change_stays_local(monkeypatch):
    async def scenario():
        site, agate = Site(), Agate()
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            assert hass.states.get(MODE).attributes["mode_source"] == "local"
            await call(hass, "select.select_option", MODE, option="self_consumption")
            assert [data for cmd, data in agate.requests if cmd == 1727] == [
                {"opt": 3, "current_id": 4242}
            ]
            assert site.writes == []
            assert state(hass, MODE) == "self_consumption"

    run(scenario())


def test_a_mode_change_falls_back_to_the_cloud_when_the_agate_refuses(monkeypatch):
    async def scenario():
        site, agate = Site(), Agate(result=1)
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            await call(hass, "select.select_option", MODE, option="self_consumption")
            assert [endpoint for endpoint, _ in site.writes] == ["updateTouMode"]
            assert state(hass, MODE) == "self_consumption"

    run(scenario())


def test_a_mode_the_agate_lacks_is_neither_offered_nor_sent(monkeypatch):
    async def scenario():
        site = Site()
        agate = Agate(programmes=[
            {"id": 135494, "reserved_soc": 100, "scheduling_type": 3},
            {"id": 70189, "reserved_soc": 35, "scheduling_type": 1},
        ])
        async with running(monkeypatch, "both", site=site, agate=agate) as (hass, _):
            assert hass.states.get(MODE).attributes["options"] == ["time_of_use", "emergency_backup"]
            with pytest.raises(ServiceValidationError):
                await call(hass, "select.select_option", MODE, option="self_consumption")
            assert site.writes == [] and not [c for c, _ in agate.requests if c == 1727]

    run(scenario())


# -- smart circuits -----------------------------------------------------------------


def test_circuits_switched_with_one_call_do_not_undo_each_other(monkeypatch):
    """Each change sends all circuits back, so the second needs the first's result."""

    async def scenario():
        site = Site(reads_until_applied=1)
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            names = [f"switch.franklinwh_{n}" for n in ("pump", "oven", "car")]
            await call(hass, "switch.turn_on", names)
            assert [site.circuits[f"Sw{n}Mode"] for n in (1, 2, 3)] == [1, 1, 1]
            assert [state(hass, name) for name in names] == ["on"] * 3

    run(scenario())


def test_circuits_switched_by_separate_calls_do_not_undo_each_other(monkeypatch):
    async def scenario():
        site = Site(reads_until_applied=1)
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            names = [f"switch.franklinwh_{n}" for n in ("pump", "oven", "car")]
            await asyncio.gather(*(call(hass, "switch.turn_on", name) for name in names))
            assert [site.circuits[f"Sw{n}Mode"] for n in (1, 2, 3)] == [1, 1, 1]

    run(scenario())


def test_switching_a_circuit_off_leaves_the_others_on(monkeypatch):
    async def scenario():
        site = Site()
        site.circuits |= {"Sw1Mode": 1, "Sw2Mode": 1, "Sw3Mode": 1}
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            await call(hass, "switch.turn_off", "switch.franklinwh_oven")
            ((_, sent),) = site.writes
            assert [sent[f"Sw{n}Mode"] for n in (1, 2, 3)] == [1, 0, 1]
            assert [sent[f"Sw{n}MsgType"] for n in (1, 2, 3)] == [0, 1, 0]
            assert sent["Sw2ProLoad"] == 1

    run(scenario())


def test_a_yaml_switch_changes_only_the_circuits_it_lists(monkeypatch):
    """Circuits are 1 to 3 in the configuration."""

    async def scenario():
        site = Site()
        use_cloud(monkeypatch, site)
        async with home() as hass:
            assert await async_setup_component(hass, "switch", {"switch": [{
                "platform": "franklin_wh", "username": "user@example.com", "password": "pw",
                "id": GATEWAY, "name": "Heating", "switches": [1, 3],
            }]})
            await hass.async_block_till_done()
            await call(hass, "switch.turn_on", "switch.franklinwh_heating")
            assert [site.circuits[f"Sw{n}Mode"] for n in (1, 2, 3)] == [1, 0, 1]
            assert state(hass, "switch.franklinwh_heating") == "on"

    run(scenario())


# -- the login ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "entity_id", "data"),
    [
        ("select.select_option", MODE, {"option": "emergency_backup"}),
        ("select.select_option", EXPORT, {"option": "no_export"}),
        ("number.set_value", LIMIT, {"value": 3}),
        ("number.set_value", TOU_RESERVE, {"value": 62}),
        ("switch.turn_on", "switch.franklinwh_pump", {}),
    ],
)
def test_a_change_after_the_phone_app_took_the_login_is_sent_once(
    monkeypatch, action, entity_id, data
):
    async def scenario():
        site = Site()
        async with running(monkeypatch, "cloud", site=site) as (hass, _):
            site.server.token = "the phone app's"
            await call(hass, action, entity_id, **data)
            assert len(site.writes) == 1
            assert site.server.logins == 2

    run(scenario())
