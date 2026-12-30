"""FranklinWH integration — shared client and helpers."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from . import api as franklinwh

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.typing import ConfigType

if TYPE_CHECKING:
    from .local import LocalGateway

_LOGGER = logging.getLogger(__name__)

DOMAIN = "franklin_wh"

PLATFORMS_MODBUS = [Platform.SENSOR]
PLATFORMS_CLOUD = [Platform.SENSOR, Platform.SELECT, Platform.NUMBER, Platform.SWITCH]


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


def entry_device(entry: ConfigEntry) -> tuple[str, str]:
    """The identifier of the entry's device, which all its entities belong to."""
    return DOMAIN, entry.data.get("serial") or entry.data.get("gateway_id", "")


def on_device[E: Entity](entry: ConfigEntry | None, entities: Iterable[E]) -> list[E]:
    """Put the entities of a config entry on the device of its gateway.

    Home Assistant shows the device's name in front of theirs. The device is
    therefore named like the prefix, which is taken off the entities: full names
    and entity IDs stay what they were without a device. YAML has no entry and
    no device, so there the prefix stays.
    """
    entities = list(entities)
    if entry is None:
        return entities
    prefix = entry_prefix(entry)
    identifier = entry_device(entry)
    device = DeviceInfo(
        identifiers={identifier},
        name=prefix,
        manufacturer="FranklinWH",
        model=entry.data.get("model") or "aGate",
        serial_number=identifier[1],
        sw_version=entry.data.get("firmware") or None,
    )
    for entity in entities:
        entity._attr_name = entity._attr_name.removeprefix(prefix).strip()
        entity._attr_device_info = device
    return entities


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the FranklinWH integration (legacy YAML support)."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up FranklinWH from a config entry."""
    from .journal import start_journal  # noqa: PLC0415

    hass.data.setdefault(DOMAIN, {})
    await start_journal(hass, entry)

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

    if conn_type != "cloud":
        from .modbus import refresh_identity  # noqa: PLC0415

        entry.async_create_background_task(
            hass, refresh_identity(hass, entry), "franklin_wh identity"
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
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(f"local_{entry_gateway(entry)}", None)
        if conn_type != "modbus":
            _drop_shared_client(hass, entry_gateway(entry))
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up after an entry that was deleted."""
    from .journal import remove_journal  # noqa: PLC0415

    await remove_journal(hass, entry)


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
        from .journal import get_journal  # noqa: PLC0415
        from .sensor import supports_http2  # noqa: PLC0415

        journal = get_journal(hass, gateway)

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
            client = franklinwh.Client(fetcher, gateway, journal=journal)
        else:
            client = await hass.async_add_executor_job(
                partial(franklinwh.Client, fetcher, gateway, journal=journal)
            )
        hass.data[DOMAIN][key] = client

    return hass.data[DOMAIN][key]


def get_local_gateway(hass: HomeAssistant, host: str, gateway: str) -> LocalGateway:
    """Return the client for the aGate's local protocol, shared by the platforms.

    Shared so that their requests come one after the other.
    """
    from . import local  # noqa: PLC0415
    from .journal import get_journal  # noqa: PLC0415

    clients = hass.data.setdefault(DOMAIN, {})
    key = f"local_{gateway}"
    if key not in clients:
        clients[key] = local.LocalGateway(host, journal=get_journal(hass, gateway))
    return clients[key]


def _drop_shared_client(hass: HomeAssistant, gateway: str) -> None:
    """Forget a gateway's client, so the next setup starts from the entry's data.

    A second gateway on the account keeps the shared login. Reloading is also
    how a user says "try again", so a remembered refusal is cleared for both.
    """
    client = hass.data.get(DOMAIN, {}).pop(f"client_{gateway}", None)
    if client is not None:
        client.fetcher.forget_refusal()
