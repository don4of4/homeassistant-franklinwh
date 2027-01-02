"""Config flow for FranklinWH integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping
import json
import logging
from typing import Any
from urllib.parse import urlencode

import httpx
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    __version__ as HA_VERSION,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.loader import async_get_integration

from . import DEFAULT_PREFIX, DOMAIN, api as franklinwh, describe_exception, entry_gateway
from .cloud import TIME_LIMIT
from .journal import OPTION_LONG, get_journal
from .modbus import DEFAULT_PORT, read_identity

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


async def _cloud_error(attempt: Awaitable[Any]) -> tuple[str, str] | None:
    """Await a cloud call; return (error key, detail), or None if it worked.

    Only a refusal by the server counts as a wrong password. Calling a timeout
    one invites the user to retype it, and three wrong attempts lock the account.
    """
    try:
        async with asyncio.timeout(TIME_LIMIT):
            await attempt
    except franklinwh.MfaRequiredException as err:
        return "mfa_required", str(err)
    except franklinwh.CREDENTIAL_ERRORS as err:
        # The server's own words, such as how many attempts are left.
        return "invalid_auth", str(err) or type(err).__name__
    except (
        TimeoutError,
        httpx.HTTPError,
        json.JSONDecodeError,  # the HTML page of a 502
        franklinwh.DeviceTimeoutException,
    ) as err:
        return "cloud_unavailable", describe_exception(err)
    except Exception as err:  # noqa: BLE001
        return "gateway_unreadable", describe_exception(err)
    return None


async def _test_gateway(
    fetcher: franklinwh.TokenFetcher, gateway: str
) -> tuple[str, str] | None:
    """Read the gateway once. Returns like _cloud_error."""
    return await _cloud_error(franklinwh.Client(fetcher, gateway).get_stats())


async def _find_gateways(
    fetcher: franklinwh.TokenFetcher,
) -> tuple[dict[str, str], tuple[str, str] | None]:
    """Log in and return the account's gateways as {ID: name}, and any error.

    A list that cannot be understood is not an error, only an empty list: the
    user can still type the ID.
    """
    gateways: dict[str, str] = {}

    async def read() -> None:
        found = await franklinwh.Client(fetcher, "").get_home_gateway_list()
        gateways.update({str(g["id"]): str(g.get("name") or "aGate") for g in found or []})

    failure = await _cloud_error(read())
    if failure and failure[0] == "gateway_unreadable":
        _LOGGER.warning("Could not read the list of gateways: %s", failure[1])
        return {}, None
    return gateways, failure


async def _test_login(username: str, password: str) -> tuple[str, str] | None:
    """Log in once, without reading anything. Returns like _cloud_error."""
    return await _cloud_error(franklinwh.TokenFetcher.login(username, password))


class FranklinWHConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for FranklinWH."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> FranklinWHOptionsFlow:
        """Return what "Configure" opens."""
        return FranklinWHOptionsFlow()

    def __init__(self) -> None:
        """Initialize."""
        self._modbus_info: dict[str, str] | None = None
        self._connection_type: str = "modbus"
        self._modbus_host: str = ""
        self._modbus_port: int = DEFAULT_PORT
        self._login: dict[str, str] = {}
        self._fetcher: franklinwh.TokenFetcher | None = None
        self._prefix: str = DEFAULT_PREFIX
        self._gateways: dict[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First step — choose connection type."""
        if user_input is not None:
            if user_input["connection_type"] == "modbus":
                return await self.async_step_modbus()
            if user_input["connection_type"] == "both":
                self._connection_type = "both"
                return await self.async_step_modbus()
            return await self.async_step_cloud()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("connection_type", default="both"): vol.In(
                        {
                            "both": "Local + Cloud (data and operating mode locally, the rest via the cloud)",
                            "modbus": "Local only (live data and energy totals, no controls)",
                            "cloud": "Cloud only (everything via the cloud, no local access needed)",
                        }
                    ),
                }
            ),
        )

    async def async_step_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Modbus setup — just the IP address."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            port = user_input.get(CONF_PORT, DEFAULT_PORT)

            info = await read_identity(host, port)
            if info is None:
                errors["base"] = "cannot_connect"
            else:
                self._modbus_info = info
                self._modbus_host = host
                self._modbus_port = port
                serial = info["serial"]

                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()

                if self._connection_type == "both":
                    return await self.async_step_cloud()

                return self.async_create_entry(
                    title=f"FranklinWH {info['model']} ({serial[-4:]})",
                    data={
                        "connection_type": "modbus",
                        CONF_HOST: host,
                        CONF_PORT: port,
                        "serial": serial,
                        "model": info["model"],
                        "firmware": info["version"],
                    },
                )

        return self.async_show_form(
            step_id="modbus",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                }
            ),
            errors=errors,
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the login, and find the gateway that belongs to it."""
        errors: dict[str, str] = {}
        detail = ""

        if user_input is not None:
            self._login = {key: user_input[key] for key in (CONF_USERNAME, CONF_PASSWORD)}
            self._prefix = (user_input.get("prefix") or "").strip() or DEFAULT_PREFIX
            self._fetcher = franklinwh.TokenFetcher(**self._login)
            gateways, failure = await _find_gateways(self._fetcher)
            if not failure:
                gateway = self._only_choice(gateways)
                if not gateway:
                    return await self.async_step_gateway()
                failure = await self._use_gateway(gateway)
                if not failure:
                    return self._create_cloud_entry(gateway)
            errors["base"], detail = failure
            _LOGGER.warning("FranklinWH cloud setup failed: %s", detail)

        return self.async_show_form(
            step_id="cloud",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): PASSWORD,
                    vol.Optional("prefix", default=DEFAULT_PREFIX): str,
                }
            ),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    def _only_choice(self, gateways: dict[str, str]) -> str | None:
        """Return the gateway if there is no doubt which one is meant."""
        if self._modbus_info:
            # The cloud knows an aGate by the serial number it reports locally.
            # Anything else might join the readings of one house to the controls
            # of another, so that is for the user to say.
            serial = self._modbus_info["serial"]
            self._gateways = gateways
            return serial if serial in gateways else None
        configured = self._async_current_ids()
        self._gateways = {k: v for k, v in gateways.items() if k not in configured}
        if gateways and not self._gateways:
            raise AbortFlow("already_configured")
        return next(iter(self._gateways)) if len(self._gateways) == 1 else None

    async def async_step_gateway(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the gateway, or type its ID if the cloud did not list any."""
        errors: dict[str, str] = {}
        detail = ""

        if user_input is not None:
            gateway = user_input["gateway_id"].strip()
            failure = await self._use_gateway(gateway)
            if not failure:
                return self._create_cloud_entry(gateway)
            errors["base"], detail = failure
            _LOGGER.warning("FranklinWH cloud setup failed: %s", detail)

        choice: Any = str
        if self._gateways:
            choice = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=gateway, label=f"{name} ({gateway})")
                        for gateway, name in self._gateways.items()
                    ]
                )
            )
        return self.async_show_form(
            step_id="gateway",
            data_schema=vol.Schema({vol.Required("gateway_id"): choice}),
            errors=errors,
            description_placeholders={"detail": detail},
        )

    async def _use_gateway(self, gateway: str) -> tuple[str, str] | None:
        """Abort if the gateway is set up already; otherwise return why it cannot be."""
        if self._connection_type != "both":
            await self.async_set_unique_id(gateway)
            self._abort_if_unique_id_configured()
        return await _test_gateway(self._fetcher, gateway)

    def _create_cloud_entry(self, gateway: str) -> ConfigFlowResult:
        """Store the entry for a cloud connection, with or without a local one."""
        cloud = {**self._login, "gateway_id": gateway, "prefix": self._prefix}
        if self._connection_type != "both":
            return self.async_create_entry(
                title=f"FranklinWH Cloud ({gateway[-4:]})",
                data={"connection_type": "cloud", **cloud},
            )
        info = self._modbus_info or {}
        serial = info.get("serial", gateway)
        return self.async_create_entry(
            title=f"FranklinWH {info.get('model', 'aGate')} ({serial[-4:]})",
            data={
                "connection_type": "both",
                CONF_HOST: self._modbus_host,
                CONF_PORT: self._modbus_port,
                **cloud,
                "serial": serial,
                "model": info.get("model", ""),
                "firmware": info.get("version", ""),
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change what an entry connects to, without losing its entities."""
        kind = self._get_reconfigure_entry().data.get("connection_type", "cloud")
        if kind == "both":
            return self.async_show_menu(
                step_id="reconfigure", menu_options=["address", "account"]
            )
        return await (self.async_step_address() if kind == "modbus" else self.async_step_account())

    async def async_step_address(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the aGate's new address, and check that it is the same aGate."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            info = await read_identity(user_input[CONF_HOST], user_input[CONF_PORT])
            if info is None:
                errors["base"] = "cannot_connect"
            elif info["serial"] != entry.data["serial"]:
                errors["base"] = "other_gateway"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        **user_input, "model": info["model"], "firmware": info["version"]
                    },
                )

        shown = user_input or entry.data
        return self.async_show_form(
            step_id="address",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=shown[CONF_HOST]): str,
                    vol.Required(CONF_PORT, default=shown.get(CONF_PORT, DEFAULT_PORT)): int,
                }
            ),
            errors=errors,
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for another login, and check that it can read the same gateway."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        detail = ""

        if user_input is not None:
            fetcher = franklinwh.TokenFetcher(**user_input)
            if failure := await _test_gateway(fetcher, entry_gateway(entry)):
                errors["base"], detail = failure
                _LOGGER.warning("FranklinWH login failed: %s", detail)
            else:
                return self.async_update_reload_and_abort(entry, data_updates=user_input)

        username = (user_input or entry.data)[CONF_USERNAME]
        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=username): str,
                    vol.Required(CONF_PASSWORD): PASSWORD,
                }
            ),
            errors=errors,
            description_placeholders={"gateway": entry_gateway(entry)[-4:], "detail": detail},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start here when FranklinWH refused the stored password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the current password, check it, and reload the entry."""
        entry = self._get_reauth_entry()
        username = entry.data[CONF_USERNAME]
        errors: dict[str, str] = {}
        detail = ""

        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            if failure := await _test_login(username, password):
                errors["base"], detail = failure
                _LOGGER.warning("FranklinWH login failed: %s", detail)
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD}),
            errors=errors,
            description_placeholders={
                "username": username,
                "gateway": entry_gateway(entry)[-4:],
                "detail": detail,
            },
        )


# GitHub refuses addresses longer than about 8000 characters.
MAX_LINK = 7000


class FranklinWHOptionsFlow(OptionsFlow):
    """Report a problem, or keep a longer record for one."""

    _link = ""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the choices."""
        return self.async_show_menu(step_id="init", menu_options=["report", "record"])

    async def async_step_record(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how long the record is kept."""
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="record",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        OPTION_LONG, default=self.config_entry.options.get(OPTION_LONG, False)
                    ): bool
                }
            ),
        )

    async def async_step_report(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask what is wrong, and prepare the GitHub issue."""
        if user_input is not None:
            self._link = await self._issue_link(user_input["summary"], user_input["details"])
            return await self.async_step_report_link()
        return self.async_show_form(
            step_id="report",
            data_schema=vol.Schema(
                {
                    vol.Required("summary"): str,
                    vol.Required("details"): TextSelector(TextSelectorConfig(multiline=True)),
                }
            ),
            last_step=False,
        )

    async def async_step_report_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the link. Nothing is sent from here: the user reads and submits it."""
        if user_input is not None:
            return self.async_create_entry(data=dict(self.config_entry.options))
        return self.async_show_form(
            step_id="report_link",
            data_schema=vol.Schema({}),
            description_placeholders={"link": self._link},
        )

    async def _issue_link(self, summary: str, details: str) -> str:
        """Return the address of a new issue with everything known filled in."""
        entry = self.config_entry
        integration = await async_get_integration(self.hass, DOMAIN)
        journal = get_journal(self.hass, entry_gateway(entry))
        fields = {
            "template": "bug_report.yml",
            "title": summary,
            "version": f"{integration.version} on Home Assistant {HA_VERSION}",
            "connection": {
                "modbus": "Local", "cloud": "Cloud", "both": "Local + Cloud"
            }[entry.data.get("connection_type", "cloud")],
            "firmware": entry.data.get("firmware", ""),
            "what": details,
        }
        errors = journal.last_errors(10)
        while True:
            link = f"{integration.issue_tracker}/new?" + urlencode(
                fields | {"errors": "\n".join(errors)}
            )
            if len(link) <= MAX_LINK:
                return link
            if errors:
                errors.pop(0)
            else:
                fields["what"] = fields["what"][: len(fields["what"]) * 3 // 4]
