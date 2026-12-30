"""The reserve of each operating mode can be set, without switching modes.

The real entities, coordinator and client, against a simulated cloud.
"""

from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from conftest import run
from fake_cloud import reply

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.franklin_wh import DOMAIN
from custom_components.franklin_wh import number as number_mod
from custom_components.franklin_wh.cloud import CloudCoordinator


class Gateway:
    """Override for FakeCloud: time of use is active, backup has a fixed reserve."""

    def __init__(self):
        self.profiles = [
            {"id": 70189, "workMode": 1, "soc": 35.0, "oldIndex": 3, "editSocFlag": True},
            {"id": 70190, "workMode": 2, "soc": 20.0, "oldIndex": 2, "editSocFlag": True},
            {"id": 70191, "workMode": 3, "soc": 100.0, "oldIndex": 1, "editSocFlag": False},
        ]
        self.answer = reply({})
        self.reads_until_applied = 0  # None: accepted, never applied
        self.down = False
        self.sent = []
        self.other_writes = []

    def __call__(self, request):
        path = request.url.path
        if path.endswith("getGatewayTouListV2"):
            if self.down:
                raise httpx.ReadTimeout("")
            if self.sent and self.reads_until_applied is not None:
                if self.reads_until_applied == 0 and not isinstance(self.answer, Exception):
                    for profile in self.profiles:
                        if str(profile["workMode"]) == self.sent[-1]["workMode"]:
                            profile["soc"] = float(self.sent[-1]["soc"])
                self.reads_until_applied = max(0, self.reads_until_applied - 1)
            return reply({"currendId": 70189, "stromEn": 0, "list": self.profiles})
        if path.endswith("updateSocV2"):
            self.sent.append(dict(request.url.params))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        if "/update" in path or "/set" in path:
            self.other_writes.append(path)
        return None


def with_entities(cloud_server, gateway, act):
    """Set the platform up as Home Assistant does, then run act(reserves, poll)."""
    server = cloud_server(override=lambda r: gateway(r) if r.headers.get("loginToken") else None)

    async def scenario():
        hass = HomeAssistant("/tmp")
        client = server.client()
        await client.get_home_gateway_list()  # logs in
        hass.data[DOMAIN] = {"client_GW123": client}
        added = []

        def add(entities):
            for entity in entities:
                entity.async_write_ha_state = lambda: None
                added.append(entity)

        # The coordinator that reads the reserves, also before it has an entity.
        coordinators = []
        refresh = CloudCoordinator.async_refresh

        async def noting(self):
            coordinators.append(self)
            await refresh(self)

        with patch.object(CloudCoordinator, "async_refresh", noting):
            await number_mod._async_add_numbers(
                hass, add, "user@example.com", "pw", "GW123", "FranklinWH", "SN1",
                timedelta(seconds=300), 10.0,
            )
        (coordinator,) = [c for c in coordinators if c.name == "franklinwh_reserves"]

        def reserves():
            found = [e for e in added if isinstance(e, number_mod.ModeReserveNumber)]
            by_mode = {e._operating_mode: e for e in found}
            assert len(by_mode) == len(found), "a reserve was added twice"
            return by_mode

        await act(reserves, coordinator.async_refresh)
        await hass.async_block_till_done()
        for c in coordinators:
            await c.async_shutdown()

    run(scenario())


def test_one_control_per_reserve_the_gateway_lets_you_change(cloud_server):
    async def act(reserves, _):
        found = reserves()
        assert {m: e.native_value for m, e in found.items()} == {
            "time_of_use": 35, "self_consumption": 20,
        }
        assert found["time_of_use"].name == "FranklinWH Time Of Use Reserve"
        assert found["time_of_use"].unique_id == "SN1_time_of_use_reserve"

    with_entities(cloud_server, Gateway(), act)


def test_a_reserve_without_the_editable_mark_gets_no_control(cloud_server):
    gateway = Gateway()
    del gateway.profiles[1]["editSocFlag"]

    async def act(reserves, _):
        assert list(reserves()) == ["time_of_use"]

    with_entities(cloud_server, gateway, act)


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        ({"minSoc": 5.0, "maxSoc": 100.0}, (5, 100)),
        ({"minSoc": 10, "maxSoc": 90}, (10, 90)),
        ({}, (0, 100)),
        ({"minSoc": None, "maxSoc": None}, (0, 100)),
        ({"minSoc": 5.0}, (0, 100)),
        ({"minSoc": 0, "maxSoc": 0}, (0, 100)),
        ({"minSoc": 5, "maxSoc": 1000}, (0, 100)),
    ],
)
def test_the_range_is_what_the_gateway_allows(cloud_server, limits, expected):
    """Without a usable range in the reply it is 0 to 100%."""
    gateway = Gateway()
    gateway.profiles[0] |= limits

    async def act(reserves, _):
        found = reserves()
        ours, other = found["time_of_use"], found["self_consumption"]
        assert (ours.native_min_value, ours.native_max_value) == expected
        assert (other.native_min_value, other.native_max_value) == (0, 100)
        assert ours.native_value == 35

    with_entities(cloud_server, gateway, act)


def test_a_range_that_changes_is_followed(cloud_server):
    gateway = Gateway()

    async def act(reserves, poll):
        entity = reserves()["time_of_use"]
        gateway.profiles[0] |= {"minSoc": 20, "maxSoc": 100}
        await poll()
        assert entity.native_min_value == 20

    with_entities(cloud_server, gateway, act)


@pytest.mark.parametrize(
    ("mode", "work_mode"), [("time_of_use", "1"), ("self_consumption", "2")]
)
def test_setting_a_reserve_sends_only_that_reserve(cloud_server, mode, work_mode):
    gateway = Gateway()

    async def act(reserves, _):
        found = reserves()
        before = {m: e.native_value for m, e in found.items()}
        await found[mode].async_set_native_value(62.0)
        assert {m: e.native_value for m, e in found.items()} == before | {mode: 62}

    with_entities(cloud_server, gateway, act)
    assert len(gateway.sent) == 1
    sent = gateway.sent[0]
    assert (sent["workMode"], sent["soc"], sent["gatewayId"]) == (work_mode, "62", "GW123")
    assert gateway.other_writes == [], "the operating mode must not be written"


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (reply(code=400, message="not allowed"), "not allowed"),
        (reply(code=176, message="offline"), "queued"),
        (httpx.ReadTimeout(""), "may still have been applied"),
    ],
)
def test_a_change_that_failed_is_an_error_and_not_shown(
    cloud_server, answer, message
):
    gateway = Gateway()
    gateway.answer = answer
    gateway.reads_until_applied = None

    async def act(reserves, _):
        entity = reserves()["time_of_use"]
        with pytest.raises(HomeAssistantError, match=message):
            await entity.async_set_native_value(62)
        assert entity.native_value == 35

    with_entities(cloud_server, gateway, act)
    assert len(gateway.sent) == 1, "a write is never repeated"


def test_a_change_is_done_once_the_gateway_reports_it(cloud_server):
    gateway = Gateway()
    gateway.reads_until_applied = 2

    async def act(reserves, _):
        await reserves()["time_of_use"].async_set_native_value(62)
        assert reserves()["time_of_use"].native_value == 62

    with_entities(cloud_server, gateway, act)
    assert len(gateway.sent) == 1


def test_a_change_that_is_accepted_but_ignored_is_an_error(cloud_server):
    gateway = Gateway()
    gateway.reads_until_applied = None

    async def act(reserves, _):
        entity = reserves()["time_of_use"]
        with pytest.raises(HomeAssistantError, match="still reads 35"):
            await entity.async_set_native_value(62)
        assert entity.native_value == 35

    with_entities(cloud_server, gateway, act)
    assert len(gateway.sent) == 1


def test_controls_appear_once_the_cloud_answers(cloud_server):
    gateway = Gateway()
    gateway.down = True

    async def act(reserves, poll):
        assert reserves() == {}
        gateway.down = False
        await poll()
        assert set(reserves()) == {"time_of_use", "self_consumption"}
        await poll()
        assert len(reserves()) == 2

    with_entities(cloud_server, gateway, act)


def test_a_reserve_changed_in_the_app_shows_up(cloud_server):
    gateway = Gateway()

    async def act(reserves, poll):
        entity = reserves()["time_of_use"]
        gateway.profiles[0]["soc"] = 50.0
        await poll()
        assert entity.native_value == 50
        del gateway.profiles[0]
        await poll()
        assert not entity.available

    with_entities(cloud_server, gateway, act)
