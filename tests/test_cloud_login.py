"""Logins are scarce: three wrong ones lock the account, and each new one kills
the token before it. Whatever happens in parallel, the server sees one login.
"""

import asyncio
import hashlib

import pytest
from conftest import run

from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.franklin_wh import api
from custom_components.franklin_wh import config_flow
from custom_components.franklin_wh import number as number_mod
from custom_components.franklin_wh import select as select_mod
from custom_components.franklin_wh import sensor as sensor_mod


async def all_platforms(client):
    return await asyncio.gather(
        client.get_stats(),
        select_mod._read_mode_and_export(client),
        number_mod._read_export_settings(client),
        client.get_smart_switch_state(),
    )


def test_cold_start_of_all_platforms_logs_in_once(cloud_server):
    server = cloud_server()
    run(all_platforms(server.client()))
    assert server.logins == 1


def test_a_token_killed_by_the_phone_app_costs_one_login(cloud_server):
    server = cloud_server()

    async def scenario():
        client = server.client()
        await all_platforms(client)
        server.token = "the phone app's"
        await all_platforms(client)

    run(scenario())
    assert server.logins == 2


def test_two_gateways_in_parallel_share_one_login(cloud_server):
    server = cloud_server()

    async def scenario():
        a = server.client("GW-A")
        b = server.client("GW-B", a.fetcher)
        await asyncio.gather(all_platforms(a), all_platforms(b))

    run(scenario())
    assert server.logins == 1


def test_a_wrong_password_is_sent_once_and_never_again(cloud_server):
    server = cloud_server(password="wrong")

    async def scenario():
        client = server.client()
        for _ in range(3):
            with pytest.raises(ConfigEntryAuthFailed):
                await sensor_mod._fetch_stats(
                    client, sensor_mod.StaleDataCache(), tolerate_stale_data=True
                )
        with pytest.raises(ConfigEntryAuthFailed):
            await select_mod._read_mode_and_export(client)

    run(scenario())
    assert server.logins == 1


def test_a_refused_login_is_not_hidden_behind_cached_values(cloud_server):
    server = cloud_server(password="wrong")
    cache = sensor_mod.StaleDataCache()
    cache.store("last-good")
    with pytest.raises(ConfigEntryAuthFailed) as err:
        run(sensor_mod._fetch_stats(server.client(), cache, tolerate_stale_data=True))
    assert "2 chances" in str(err.value), "the server says how many attempts are left"


def test_forgetting_the_refusal_allows_another_login(cloud_server):
    server = cloud_server(password="wrong")

    async def scenario():
        client = server.client()
        with pytest.raises(api.AccountLockedException):
            await client.get_stats()
        server.password_ok = True
        with pytest.raises(api.AccountLockedException):
            await client.get_stats()
        client.fetcher.forget_refusal()
        await client.get_stats()

    run(scenario())
    assert server.logins == 2


def test_a_server_error_during_login_is_not_a_refusal(cloud_server):
    import httpx

    server = cloud_server(
        override=lambda r: httpx.Response(502, text="<html>") if "Login" in r.url.path else None
    )

    async def scenario():
        client = server.client()
        with pytest.raises(httpx.HTTPStatusError):
            await client.get_stats()
        server.override = None
        await client.get_stats()

    run(scenario())


def test_a_token_rejected_twice_says_so(cloud_server):
    """It used to surface as KeyError('result')."""
    from fake_cloud import LOGIN, reply

    server = cloud_server(
        override=lambda r: None if r.url.path.endswith(LOGIN) else reply(code=401, message="no")
    )
    with pytest.raises(api.TokenExpiredException):
        run(server.client().get_export_settings())


def mfa_challenge(request):
    """The answer to a correct password when the account has MFA on (issue #31)."""
    from fake_cloud import LOGIN, reply

    if not request.url.path.endswith(LOGIN):
        return None
    return reply(
        {"token": None, "mfaRequired": True, "mfaToken": "CHALLENGE", "mfaMethod": "TOTP"},
        message="Query success!",
    )


def test_an_account_with_mfa_is_not_logged_in_again_and_again(cloud_server):
    server = cloud_server(override=mfa_challenge)
    client = server.client()
    for _ in range(2):
        with pytest.raises(ConfigEntryAuthFailed) as err:
            run(sensor_mod._fetch_stats(client, sensor_mod.StaleDataCache(), tolerate_stale_data=True))
        assert "multi-factor" in str(err.value)
    assert server.requests.count("appUserOrInstallerLogin") == 1


def test_a_login_without_a_token_or_a_challenge_is_still_bad_data(cloud_server):
    from fake_cloud import LOGIN, reply

    server = cloud_server(
        override=lambda r: reply({"mfaRequired": False}) if r.url.path.endswith(LOGIN) else None
    )
    with pytest.raises(api.InvalidDataException):
        run(server.client().get_stats())


# -- config flow -------------------------------------------------------------


def test_setup_with_a_wrong_password_uses_one_attempt(cloud_server):
    server = cloud_server(password="wrong")
    key, detail = run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "bad"), "GW123"))
    assert key == "invalid_auth" and "2 chances" in detail
    assert server.logins == 1


def test_setup_with_mfa_says_so_in_the_account_step(cloud_server, monkeypatch):
    """It used to go on to ask for the gateway ID."""
    server = cloud_server(override=mfa_challenge)
    flow = config_flow.FranklinWHConfigFlow()
    monkeypatch.setattr(flow, "async_show_form", lambda **kw: {"type": "form", **kw})
    form = run(flow.async_step_cloud({"username": "user@example.com", "password": "pw"}))
    assert form["step_id"] == "cloud" and form["errors"] == {"base": "mfa_required"}
    assert server.requests.count("appUserOrInstallerLogin") == 1


def test_setup_during_a_cloud_outage_does_not_blame_the_password(cloud_server):
    import httpx

    def slow(request):
        raise httpx.ReadTimeout("")

    cloud_server(override=slow)
    key, detail = run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "pw"), "GW123"))
    assert (key, detail) == ("cloud_unavailable", "ReadTimeout")

    cloud_server(override=lambda r: httpx.Response(502, text="<html>"))
    assert run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "pw"), "GW123"))[0] == "cloud_unavailable"


def test_setup_with_a_wrong_gateway_points_at_the_gateway(cloud_server):
    from fake_cloud import reply

    cloud_server(override=lambda r: reply(None) if "CompositeInfo" in r.url.path else None)
    assert run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "pw"), "NOPE"))[0] == "gateway_unreadable"


def test_setup_with_good_credentials_reports_no_error(cloud_server):
    server = cloud_server()
    assert run(config_flow._test_gateway(api.TokenFetcher("user@example.com", "pw"), "GW123")) is None
    assert server.logins == 1


def reauth_flow(entry, monkeypatch):
    flow = config_flow.FranklinWHConfigFlow()
    updates = []
    monkeypatch.setattr(flow, "_get_reauth_entry", lambda: entry)
    monkeypatch.setattr(
        flow, "async_update_reload_and_abort",
        lambda e, **kw: updates.append((e, kw)) or {"type": "abort"},
    )
    monkeypatch.setattr(flow, "async_show_form", lambda **kw: {"type": "form", **kw})
    return flow, updates


def test_reauth_stores_the_new_password_and_reloads(cloud_server, cloud_entry, monkeypatch):
    server = cloud_server()
    flow, updates = reauth_flow(cloud_entry, monkeypatch)
    form = run(flow.async_step_reauth(cloud_entry.data))
    assert form["step_id"] == "reauth_confirm" and server.logins == 0
    run(flow.async_step_reauth_confirm({"password": "NEW"}))
    assert updates == [(cloud_entry, {"data_updates": {"password": "NEW"}})]
    assert server.logins == 1


def test_reauth_with_a_wrong_password_asks_again(cloud_server, cloud_entry, monkeypatch):
    server = cloud_server(password="wrong")
    flow, updates = reauth_flow(cloud_entry, monkeypatch)
    form = run(flow.async_step_reauth_confirm({"password": "bad"}))
    assert form["errors"] == {"base": "invalid_auth"}
    assert "2 chances" in form["description_placeholders"]["detail"]
    assert updates == [] and server.logins == 1


def test_every_error_the_flow_can_return_has_a_text():
    import json
    import pathlib

    strings = json.loads(
        (pathlib.Path(config_flow.__file__).parent / "strings.json").read_text()
    )["config"]
    assert {"cannot_connect", "invalid_auth", "mfa_required", "cloud_unavailable", "gateway_unreadable"} <= set(
        strings["error"]
    )
    assert "reauth_confirm" in strings["step"] and "reauth_successful" in strings["abort"]


def test_a_password_with_other_letters_than_a_to_z_can_be_sent(cloud_server):
    """It is hashed first; that used to fail before anything was sent."""
    sent = []
    server = cloud_server(override=lambda r: sent.append(r.content.decode()))
    run(server.client(fetcher=api.TokenFetcher("user@example.com", "pässwörd")).get_stats())
    assert "password=" + hashlib.md5("pässwörd".encode()).hexdigest() in "".join(sent)
