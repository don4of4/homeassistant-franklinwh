"""get_shared_client: one client per gateway, one TokenFetcher per account."""

from conftest import FakeEntry, run

from custom_components.franklin_wh import async_unload_entry, get_shared_client
from custom_components.franklin_wh import api as franklinwh
from custom_components.franklin_wh import sensor as sensor_mod


class FakeHass:
    def __init__(self):
        self.data = {}
        self.config_entries = self

    async def async_unload_platforms(self, entry, platforms):
        return True

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class FakeClient:
    def __init__(self, fetcher, gateway, journal=None):
        self.fetcher = fetcher
        self.gateway = gateway


def test_two_gateways_one_account_share_a_fetcher(monkeypatch):
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    a = run(get_shared_client(hass, "user@example.com", "secret", "GW-A"))
    b = run(get_shared_client(hass, "user@example.com", "secret", "GW-B"))
    assert a is not b, "each gateway needs its own client"
    assert a.fetcher is b.fetcher, "but the account login must be shared"
    assert isinstance(a.fetcher, franklinwh.TokenFetcher)


def test_same_gateway_returns_the_same_client(monkeypatch):
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    a = run(get_shared_client(hass, "user@example.com", "secret", "GW-A"))
    assert run(get_shared_client(hass, "user@example.com", "secret", "GW-A")) is a


def test_different_accounts_do_not_share_a_fetcher(monkeypatch):
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    a = run(get_shared_client(hass, "one@example.com", "s", "GW-A"))
    b = run(get_shared_client(hass, "two@example.com", "s", "GW-B"))
    assert a.fetcher is not b.fetcher
    assert (a.fetcher.username, b.fetcher.username) == ("one@example.com", "two@example.com")


def entry(gateway, password):
    return FakeEntry({"connection_type": "cloud", "username": "user@example.com",
                      "password": password, "gateway_id": gateway})


def client_for(hass, e):
    return run(get_shared_client(hass, e.data["username"], e.data["password"], e.data["gateway_id"]))


def test_a_changed_password_is_used_after_the_entry_is_unloaded(monkeypatch):
    """Deleting and re-adding the entry used to keep the old password until a restart."""
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    old = entry("GW-A", "OLD")
    client_for(hass, old)
    run(async_unload_entry(hass, old))
    assert client_for(hass, entry("GW-A", "NEW")).fetcher.password == "NEW"


def test_unloading_one_gateway_keeps_the_login_the_other_uses(monkeypatch):
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    first, second = entry("GW-A", "s"), entry("GW-B", "s")
    client_for(hass, first)
    fetcher = client_for(hass, second).fetcher
    run(async_unload_entry(hass, first))
    assert client_for(hass, second).fetcher is fetcher
    assert client_for(hass, first).fetcher is fetcher, "a reload joins the login again"


def test_a_second_gateway_with_a_new_password_does_not_get_the_old_login(monkeypatch):
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    client_for(hass, entry("GW-A", "OLD"))
    assert client_for(hass, entry("GW-B", "NEW")).fetcher.password == "NEW"


def test_reloading_an_entry_allows_one_more_login(monkeypatch):
    """A code 400 can be a passing fault, so a refusal must not outlive a reload."""
    monkeypatch.setattr(sensor_mod, "supports_http2", lambda: False)
    monkeypatch.setattr(franklinwh, "Client", FakeClient)
    hass = FakeHass()
    first, second = entry("GW-A", "s"), entry("GW-B", "s")
    client_for(hass, first)
    client_for(hass, second).fetcher.refused = franklinwh.AccountLockedException("no")
    run(async_unload_entry(hass, first))
    assert client_for(hass, first).fetcher.refused is None
