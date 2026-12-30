"""Test bootstrap.

The integration lives at custom_components/franklin_wh, so putting the repo
root on sys.path makes it importable exactly as Home Assistant sees it.

Run with tools/run-tests.sh, which uses a throwaway container of the Home
Assistant image plus pytest. There is no pytest-asyncio there, so coroutines
are driven with the `run` helper below rather than an async plugin.
"""

import asyncio
import pathlib
import sys

# Must come before anything that imports httpx: Home Assistant replaces httpx
# with httpx2 when it is imported, and refuses to start if httpx is already
# loaded. The integration's api package imports httpx, and in production Home
# Assistant is always there first.
import homeassistant  # noqa: F401
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # makes `custom_components.franklin_wh` importable

from custom_components.franklin_wh.cloud import CloudCoordinator  # noqa: E402


def run(coro):
    """Run a coroutine to completion (stands in for pytest-asyncio)."""
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    """Retries are tested for what they do, not for how long they wait."""
    from custom_components.franklin_wh import cloud, modbus, number, switch
    from custom_components.franklin_wh.api import client

    monkeypatch.setattr(cloud, "READ_RETRY_DELAY", 0)
    monkeypatch.setattr(client, "TOU_RETRY_DELAY", 0)
    # raising=False: lets these tests run against versions without a retry too.
    monkeypatch.setattr(modbus, "MODBUS_RETRY_DELAY", 0, raising=False)
    monkeypatch.setattr(
        number, "CONFIRM_DELAYS", (0,) * len(getattr(number, "CONFIRM_DELAYS", ())), raising=False
    )
    monkeypatch.setattr(switch, "CONFIRM_DELAYS", (0,) * len(switch.CONFIRM_DELAYS))


class FakeCoordinator(CloudCoordinator):
    """The real write rules, but refreshes are only counted."""

    def __init__(self, data=None):
        self.data = data
        self.last_update_success = True
        self.refreshed = 0
        self._missed = self._writes = 0

    async def async_refresh(self):
        self.refreshed += 1

    def async_set_updated_data(self, data):
        self.data = data

    def refresh_soon(self):
        self.refreshed += 1


class FakeEntry:
    """Minimal stand-in for ConfigEntry; the setup paths only read .data."""

    def __init__(self, data):
        self.data = data
        self.entry_id = "test-entry"
        self.title = "FranklinWH Test"

    def async_create_background_task(self, hass, coro, name):
        coro.close()


@pytest.fixture
def cloud_entry():
    """Exactly what async_step_cloud writes: gateway_id, and no serial/host."""
    return FakeEntry(
        {
            "connection_type": "cloud",
            "username": "user@example.com",
            "password": "secret",
            "gateway_id": "GW123456789",
        }
    )


@pytest.fixture
def modbus_entry():
    return FakeEntry(
        {
            "connection_type": "modbus",
            "host": "10.0.0.5",
            "port": 502,
            "serial": "SN987654321",
            "model": "aGate X",
        }
    )


@pytest.fixture
def both_entry():
    return FakeEntry(
        {
            "connection_type": "both",
            "host": "10.0.0.5",
            "port": 502,
            "username": "user@example.com",
            "password": "secret",
            "gateway_id": "GW123456789",
            "serial": "SN987654321",
        }
    )


@pytest.fixture
def ha_client_options(monkeypatch):
    """Options passed to Home Assistant's httpx client factory, one dict per client.

    The clients themselves are plain ones: HTTP/2 needs the h2 package, which
    the Home Assistant image has but a pip install of homeassistant does not.
    """
    import httpx

    from homeassistant.helpers import httpx_client

    seen = []

    def create(hass, **kwargs):
        seen.append(kwargs)
        return httpx.AsyncClient(timeout=kwargs.get("timeout"))

    monkeypatch.setattr(httpx_client, "create_async_httpx_client", create)
    return seen


@pytest.fixture
def cloud_server():
    """Factory for a FakeCloud that every client built during the test talks to."""
    import httpx

    from custom_components.franklin_wh import api
    from fake_cloud import FakeCloud

    before = api.HttpClientFactory.factory

    def start(**kwargs):
        server = FakeCloud(**kwargs)
        api.HttpClientFactory.set_client_factory(
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(server))
        )
        return server

    yield start
    api.HttpClientFactory.factory = before
