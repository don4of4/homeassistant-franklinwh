"""Config flow for FranklinWH integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping
import json
import logging
import struct
from typing import Any

import httpx
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME

from . import DOMAIN, api as franklinwh, describe_exception, entry_gateway
from .cloud import TIME_LIMIT

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 502
MODBUS_TIMEOUT = 5.0


async def _test_modbus(host: str, port: int) -> dict[str, str] | None:
    """Test Modbus TCP connection and read device info.

    Returns dict with gateway serial and model, or None on failure.
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=MODBUS_TIMEOUT
        )
    except (OSError, asyncio.TimeoutError):
        return None

    try:
        # Read SunSpec 'SunS' marker at addr 0
        request = struct.pack(">HHHBBHH", 1, 0, 6, 1, 3, 0, 2)
        writer.write(request)
        await writer.drain()
        response = await asyncio.wait_for(reader.read(256), timeout=MODBUS_TIMEOUT)
        if len(response) < 13 or response[7] != 3:
            return None
        marker = response[9:13]
        if marker != b"SunS":
            return None

        writer.close()
        await writer.wait_closed()

        # Read Common Model (Model 1) for device identity
        reader2, writer2 = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=MODBUS_TIMEOUT
        )
        # Model 1 starts at addr 4, read 66 registers (full common model)
        request = struct.pack(">HHHBBHH", 2, 0, 6, 1, 3, 4, 66)
        writer2.write(request)
        await writer2.drain()
        response = await asyncio.wait_for(reader2.read(2048), timeout=MODBUS_TIMEOUT)
        writer2.close()
        await writer2.wait_closed()

        if len(response) < 9 + 132 or response[7] != 3:
            return None

        raw = response[9:]

        def read_str(offset: int, length: int) -> str:
            return (
                raw[offset * 2 : (offset + length) * 2]
                .decode("ascii", errors="replace")
                .strip()
                .strip("\x00")
            )

        manufacturer = read_str(0, 16)
        model = read_str(16, 16)
        version = read_str(40, 8)
        serial = read_str(48, 16)

        return {
            "manufacturer": manufacturer,
            "model": model,
            "version": version,
            "serial": serial,
        }
    except (OSError, asyncio.TimeoutError):
        return None


async def _cloud_error(attempt: Awaitable[Any]) -> tuple[str, str] | None:
    """Await a cloud call; return (error key, detail), or None if it worked.

    Only a refusal by the server counts as a wrong password. Calling a timeout
    one invites the user to retype it, and three wrong attempts lock the account.
    """
    try:
        async with asyncio.timeout(TIME_LIMIT):
            await attempt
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


async def _test_cloud(username: str, password: str, gateway: str) -> tuple[str, str] | None:
    """Log in and read the gateway once. Returns like _cloud_error."""
    fetcher = franklinwh.TokenFetcher(username, password)
    return await _cloud_error(franklinwh.Client(fetcher, gateway).get_stats())


async def _test_login(username: str, password: str) -> tuple[str, str] | None:
    """Log in once, without reading anything. Returns like _cloud_error."""
    return await _cloud_error(franklinwh.TokenFetcher.login(username, password))


class FranklinWHConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for FranklinWH."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._modbus_info: dict[str, str] | None = None
        self._connection_type: str = "modbus"
        self._modbus_host: str = ""
        self._modbus_port: int = DEFAULT_PORT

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
                            "both": "Local + Cloud (monitoring via Modbus, commands via Cloud API)",
                            "modbus": "Local only (Modbus TCP — monitoring only, no mode switching)",
                            "cloud": "Cloud only (all features via cloud API)",
                        }
                    ),
                }
            ),
            description_placeholders={
                "info": "Local Modbus reads data directly from your aGate "
                "(fast, no cloud dependency). Cloud API is needed only "
                "for mode switching."
            },
        )

    async def async_step_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Modbus setup — just the IP address."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            port = user_input.get(CONF_PORT, DEFAULT_PORT)

            info = await _test_modbus(host, port)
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
            description_placeholders={
                "info": "Enter the IP address of your FranklinWH aGate. "
                "Modbus TCP must be enabled (Franklin app → SPAN toggle)."
            },
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud API setup — credentials + gateway ID."""
        errors: dict[str, str] = {}
        detail = ""

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            gateway = user_input["gateway_id"]
            prefix = (user_input.get("prefix") or "").strip() or "FranklinWH"

            if failure := await _test_cloud(username, password, gateway):
                errors["base"], detail = failure
                _LOGGER.warning("FranklinWH cloud setup failed: %s", detail)
            else:
                if self._connection_type != "both":
                    await self.async_set_unique_id(gateway)
                    self._abort_if_unique_id_configured()

                if self._connection_type == "both":
                    info = self._modbus_info or {}
                    serial = info.get("serial", gateway)
                    return self.async_create_entry(
                        title=f"FranklinWH {info.get('model', 'aGate')} ({serial[-4:]})",
                        data={
                            "connection_type": "both",
                            CONF_HOST: self._modbus_host,
                            CONF_PORT: self._modbus_port,
                            CONF_USERNAME: username,
                            CONF_PASSWORD: password,
                            "gateway_id": gateway,
                            "serial": serial,
                            "model": info.get("model", ""),
                            "firmware": info.get("version", ""),
                            "prefix": prefix,
                        },
                    )

                return self.async_create_entry(
                    title=f"FranklinWH Cloud ({gateway[-4:]})",
                    data={
                        "connection_type": "cloud",
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                        "gateway_id": gateway,
                        "prefix": prefix,
                    },
                )

        return self.async_show_form(
            step_id="cloud",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Required("gateway_id"): str,
                    vol.Optional("prefix", default="FranklinWH"): str,
                }
            ),
            errors=errors,
            description_placeholders={"detail": detail},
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
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={
                "username": username,
                "gateway": entry_gateway(entry)[-4:],
                "detail": detail,
            },
        )
