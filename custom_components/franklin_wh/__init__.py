"""FranklinWH integration — shared client, coordinators, and helpers."""

from __future__ import annotations

import logging
import time
from typing import Any

from . import api as franklinwh

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

_LOGGER = logging.getLogger(__name__)

DOMAIN = "franklin_wh"

PLATFORMS_MODBUS = [Platform.SENSOR]
PLATFORMS_CLOUD = [Platform.SENSOR, Platform.SELECT, Platform.NUMBER, Platform.SWITCH]

# Rate limit circuit breaker
_RATE_LIMIT_KEY = "rate_limit_until"
_RATE_LIMIT_BACKOFF_KEY = "rate_limit_backoff"
_INITIAL_BACKOFF_SECONDS = 120
_MAX_BACKOFF_SECONDS = 1800


def check_rate_limit(hass: HomeAssistant) -> None:
    """Raise UpdateFailed if we're in a rate-limit backoff period."""
    data = hass.data.get(DOMAIN, {})
    until = data.get(_RATE_LIMIT_KEY, 0)
    if time.time() < until:
        remaining = int(until - time.time())
        raise UpdateFailed(
            f"FranklinWH API rate limited — backing off for {remaining}s"
        )


def handle_rate_limit(hass: HomeAssistant) -> None:
    """Activate the rate-limit circuit breaker with exponential backoff."""
    hass.data.setdefault(DOMAIN, {})
    current_backoff = hass.data[DOMAIN].get(
        _RATE_LIMIT_BACKOFF_KEY, _INITIAL_BACKOFF_SECONDS
    )
    hass.data[DOMAIN][_RATE_LIMIT_KEY] = time.time() + current_backoff
    hass.data[DOMAIN][_RATE_LIMIT_BACKOFF_KEY] = min(
        current_backoff * 2, _MAX_BACKOFF_SECONDS
    )
    _LOGGER.warning(
        "FranklinWH API rate limited — pausing calls for %ss", current_backoff
    )


def clear_rate_limit(hass: HomeAssistant) -> None:
    """Reset the backoff after a successful API call."""
    data = hass.data.get(DOMAIN, {})
    if _RATE_LIMIT_KEY in data:
        _LOGGER.info("FranklinWH API recovered from rate limit")
        data.pop(_RATE_LIMIT_KEY, None)
        data[_RATE_LIMIT_BACKOFF_KEY] = _INITIAL_BACKOFF_SECONDS



def describe_exception(err: BaseException) -> str:
    """Render an exception as "Type: message", or just "Type" when it has none.

    franklinwh raises bare exceptions such as InvalidDataException() whose
    str() is empty. Interpolating those directly produced the contentless
    "Error fetching FranklinWH mode/export status:" reported in
    richo/homeassistant-franklinwh#82, and naively prefixing the type leaves a
    dangling colon instead.
    """
    text = str(err)
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


DEFAULT_PREFIX = "FranklinWH"


def entry_prefix(entry: ConfigEntry) -> str:
    """Entity-name prefix for a config entry.

    Optional in the cloud step so a second gateway on one account can be told
    apart; entries created before it existed have no key and keep the default.
    """
    return entry.data.get("prefix") or DEFAULT_PREFIX


def entry_gateway(entry: ConfigEntry) -> str:
    """The gateway ID the cloud knows this entry's aGate by."""
    return entry.data.get("gateway_id") or entry.data.get("serial", "")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the FranklinWH integration (legacy YAML support)."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up FranklinWH from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    conn_type = entry.data.get("connection_type", "cloud")

    if conn_type == "modbus":
        await hass.config_entries.async_forward_entry_setups(
            entry, PLATFORMS_MODBUS
        )
    elif conn_type == "both":
        await hass.config_entries.async_forward_entry_setups(
            entry, PLATFORMS_CLOUD
        )
    else:
        await hass.config_entries.async_forward_entry_setups(
            entry, PLATFORMS_CLOUD
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    conn_type = entry.data.get("connection_type", "cloud")
    if conn_type == "modbus":
        platforms = PLATFORMS_MODBUS
    elif conn_type == "both":
        platforms = PLATFORMS_CLOUD
    else:
        platforms = PLATFORMS_CLOUD
    unloaded = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unloaded and conn_type != "modbus":
        _drop_shared_client(hass, entry_gateway(entry))
    return unloaded


# ── Shared helpers (used by YAML platforms and config entry platforms) ──


async def get_shared_client(
    hass: HomeAssistant,
    username: str,
    password: str,
    gateway: str,
) -> franklinwh.Client:
    """Return a shared FranklinWH Client for the given gateway.

    One client per gateway, reused by every cloud platform (sensor, select,
    number, switch), and one TokenFetcher per account, shared by every
    gateway on it. A login invalidates the account's previous token, so two
    gateways each logging in on their own knock each other out in a loop of
    401s (richo/homeassistant-franklinwh#87); with a shared fetcher the
    second client adopts the first one's token instead. This account also
    locks after 3 bad attempts and has been disassociated once already, so
    logins are treated as a scarce resource.

    Clients live until their entry is unloaded. A fetcher is found through the
    clients using it, so it lives exactly as long as they do, and only one with
    the same password is reused.
    """
    hass.data.setdefault(DOMAIN, {})
    key = f"client_{gateway}"

    if key not in hass.data[DOMAIN]:
        _LOGGER.debug("Creating shared FranklinWH client")
        from .sensor import supports_http2  # noqa: PLC0415

        fetcher = next(
            (
                client.fetcher
                for name, client in hass.data[DOMAIN].items()
                if name.startswith("client_")
                and client.fetcher.username == username
                and client.fetcher.password == password
            ),
            None,
        ) or franklinwh.TokenFetcher(username, password)
        if supports_http2():
            # pylint: disable=no-name-in-module,import-outside-toplevel
            from homeassistant.helpers.httpx_client import (  # noqa: PLC0415
                SSL_ALPN_HTTP11_HTTP2,  # type: ignore  # noqa: PGH003
                create_async_httpx_client,
            )
            # pylint: enable=no-name-in-module,import-outside-toplevel

            def get_client() -> Any:
                return create_async_httpx_client(
                    hass,
                    alpn_protocols=SSL_ALPN_HTTP11_HTTP2,
                    timeout=franklinwh.DEFAULT_TIMEOUT,
                )

            franklinwh.HttpClientFactory.set_client_factory(get_client)
            client = franklinwh.Client(fetcher, gateway)
        else:
            client = await hass.async_add_executor_job(
                franklinwh.Client, fetcher, gateway
            )
        hass.data[DOMAIN][key] = client

    return hass.data[DOMAIN][key]


def _drop_shared_client(hass: HomeAssistant, gateway: str) -> None:
    """Forget a gateway's client, so the next setup starts from the entry's data.

    A second gateway on the account keeps the shared login. Reloading is also
    how a user says "try again", so a remembered refusal is cleared for both.
    """
    client = hass.data.get(DOMAIN, {}).pop(f"client_{gateway}", None)
    if client is not None:
        client.fetcher.forget_refusal()


def get_shared_coordinator(
    hass: HomeAssistant,
    gateway: str,
    name: str,
) -> DataUpdateCoordinator[dict[str, Any]] | None:
    """Retrieve a shared coordinator stored by another platform."""
    return hass.data.get(DOMAIN, {}).get(f"coordinator_{gateway}_{name}")


def set_shared_coordinator(
    hass: HomeAssistant,
    gateway: str,
    name: str,
    coordinator: DataUpdateCoordinator[dict[str, Any]],
) -> None:
    """Store a coordinator for sharing across platforms."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][f"coordinator_{gateway}_{name}"] = coordinator
