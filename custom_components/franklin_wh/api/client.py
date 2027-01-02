"""Client for interacting with FranklinWH gateway API.

This module provides classes and functions to authenticate, send commands,
and retrieve statistics from FranklinWH energy gateway devices.
"""

from __future__ import annotations
from collections.abc import Callable

import asyncio
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import logging
import time
from typing import Any
import zlib

import httpx

from . import debug_log
from .constants import DEFAULT_TIMEOUT, DEFAULT_URL_BASE


class AccessoryType(Enum):
    """Represents the type of accessory connected to the FranklinWH gateway.

    Attributes:
        SMART_CIRCUIT_MODULE (int): A Smart Circuit module, see https://www.franklinwh.com/document/download/smart-circuits-module-installation-guide-sku-accy-scv2-us
        GENERATOR_MODULE (int): A Generator module, see https://www.franklinwh.com/document/download/generator-module-installation-guide-sku-accy-genv2-us
    """

    GENERATOR_MODULE = 3
    SMART_CIRCUIT_MODULE = 4


def to_hex(inp):
    """Convert an integer to an 8-character uppercase hexadecimal string.

    Parameters
    ----------
    inp : int
        The integer to convert.

    Returns:
    -------
    str
        The hexadecimal string representation of the input.
    """
    return f"{inp:08X}"


def empty_stats():
    """Return a Stats object with all values set to zero.

    Returns:
    -------
    Stats
        A Stats object with zeroed Current and Totals values.
    """
    return Stats(
        Current(
            0.0,
            0.0,
            False,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            GridStatus.NORMAL,
        ),
        Totals(
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ),
    )


class GridStatus(Enum):
    """Represents the status of the grid connection for the FranklinWH gateway.

    Attributes:
        NORMAL (int): Grid connection is normal / up.
        DOWN (int): Grid connection is abnormal / down.
        OFF (int): Grid connection is turned off at the gateway.

    OFF is set by software, specifically Settings / Go Off-Grid in the app.
    DOWN is external to the gateway.
    NORMAL indicates normal operation.
    """

    NORMAL = 0
    DOWN = 1
    OFF = 2

    @staticmethod
    def from_offgridreason(value: int | None) -> GridStatus:
        """Convert an offgridreason value to a GridStatus.

        Parameters
        ----------
        value : int | None
            The offgridreason value to convert.

        Returns:
        -------
        GridStatus
            The corresponding GridStatus.
        """
        match value:
            case None | -1:
                return GridStatus.NORMAL
            case 0:
                return GridStatus.DOWN
            case 1:
                return GridStatus.OFF
            case _:
                raise ValueError(f"Unknown offgridreason value: {value}")


class ExportMode(Enum):
    """Represents the grid export mode for the FranklinWH gateway.

    Attributes:
        SOLAR_ONLY (int): Solar can export to the grid; battery (aPower) cannot.
        SOLAR_AND_APOWER (int): Both solar and battery can export to the grid.
        NO_EXPORT (int): No grid export permitted.
    """

    SOLAR_ONLY = 1
    SOLAR_AND_APOWER = 2
    NO_EXPORT = 3

    @staticmethod
    def from_flag(value: int) -> ExportMode | None:
        """Convert a gridFeedMaxFlag API value to an ExportMode.

        None for a value we do not know. Guessing a mode here would write the
        guess to the gateway the next time the export limit is changed.

        Parameters
        ----------
        value : int
            The gridFeedMaxFlag value from the API response.

        Returns:
        -------
        ExportMode | None
            The corresponding ExportMode.
        """
        try:
            return ExportMode(value)
        except ValueError:
            return None


@dataclass
class ExportSettings:
    """Current grid export configuration for the FranklinWH gateway.

    Attributes:
        mode: The active export mode, or None if the gateway reports an unknown one.
        limit_kw: Export power cap in kW, or None if unlimited.
    """

    mode: ExportMode | None
    limit_kw: float | None


@dataclass
class Current:
    """Current statistics for FranklinWH gateway."""

    solar_production: float
    generator_production: float
    generator_enabled: bool
    battery_use: float
    grid_use: float
    home_load: float
    battery_soc: float
    switch_1_load: float | None
    switch_2_load: float | None
    v2l_use: float | None
    grid_status: GridStatus


@dataclass
class Totals:
    """Total energy statistics for FranklinWH gateway."""

    battery_charge: float
    battery_discharge: float
    grid_import: float
    grid_export: float
    solar: float
    generator: float
    home_use: float
    switch_1_use: float | None
    switch_2_use: float | None
    v2l_export: float | None
    v2l_import: float | None


@dataclass
class Stats:
    """Statistics for FranklinWH gateway."""

    current: Current
    totals: Totals


MODE_TIME_OF_USE = "time_of_use"
MODE_SELF_CONSUMPTION = "self_consumption"
MODE_EMERGENCY_BACKUP = "emergency_backup"

# workMode is the stable enum; the profile *ids* alongside it are per-account.
WORK_MODE_TO_NAME = {
    1: MODE_TIME_OF_USE,
    2: MODE_SELF_CONSUMPTION,
    3: MODE_EMERGENCY_BACKUP,
}

MODE_MAP = {
    9322: MODE_TIME_OF_USE,
    9323: MODE_SELF_CONSUMPTION,
    9324: MODE_EMERGENCY_BACKUP,
}


class Mode:
    """Represents an operating mode for the FranklinWH gateway.

    Provides static methods to create specific modes (time of use, emergency backup, self consumption)
    and generates payloads for API requests to set the gateway's operating mode.

    Attributes:
    ----------
    soc : int
        The state of charge value for the mode.
    currendId : int | None
        The current mode identifier.
    workMode : int | None
        The work mode value.

    Methods:
    -------
    time_of_use(soc=20)
        Create a time of use mode instance.
    emergency_backup(soc=100)
        Create an emergency backup mode instance.
    self_consumption(soc=20)
        Create a self consumption mode instance.
    payload(gateway)
        Generate the payload dictionary for API requests.
    """

    @staticmethod
    def time_of_use(soc=20):
        """Create a time of use mode instance.

        Parameters
        ----------
        soc : int, optional
            The state of charge value for the mode, defaults to 20.

        Returns:
        -------
        Mode
            An instance of Mode configured for time of use.
        """
        mode = Mode(soc)
        mode.currendId = 9322
        mode.workMode = 1
        mode.oldIndex = 3
        return mode

    @staticmethod
    def emergency_backup(soc=100):
        """Create an emergency backup mode instance.

        Parameters
        ----------
        soc : int, optional
            The state of charge value for the mode, defaults to 100.

        Returns:
        -------
        Mode
            An instance of Mode configured for emergency backup.
        """
        mode = Mode(soc)
        mode.currendId = 9324
        mode.workMode = 3
        mode.oldIndex = 1
        return mode

    @staticmethod
    def self_consumption(soc=20):
        """Create a self consumption mode instance.

        Parameters
        ----------
        soc : int, optional
            The state of charge value for the mode, defaults to 20.

        Returns:
        -------
        Mode
            An instance of Mode configured for self consumption.
        """
        mode = Mode(soc)
        mode.currendId = 9323
        mode.workMode = 2
        mode.oldIndex = 2
        return mode

    def __init__(self, soc: int) -> None:
        """Initialize a Mode instance with the given state of charge.

        Parameters
        ----------
        soc : int
            The state of charge value for the mode.
        """
        self.soc = soc
        self.currendId = None
        self.workMode = None
        # oldIndex differs per mode (issue #28); stromEn is the Storm Hedge toggle
        # and must not be forced on (issue #8). set_mode() fills them from the
        # gateway's own tou list; payload() refuses to invent them.
        self.oldIndex = None
        self.stromEn = None

    def payload(self, gateway) -> dict:
        """Generate the payload dictionary for API requests to set the gateway's operating mode.

        Parameters
        ----------
        gateway : str
            The gateway identifier.

        Returns:
        -------
        dict
            The payload dictionary for the API request.
        """
        for field in ("currendId", "oldIndex", "stromEn", "workMode"):
            if getattr(self, field) is None:
                raise ValueError(f"{field} is not known")
        return {
            "currendId": str(self.currendId),
            "gatewayId": gateway,
            "lang": "EN_US",
            "oldIndex": str(self.oldIndex),
            "soc": str(self.soc),
            "stromEn": str(self.stromEn),
            "workMode": str(self.workMode),
        }


class SwitchState(tuple[bool | None, bool | None, bool | None]):
    """Represents the state of the smart switches connected to the FranklinWH gateway.

    Each element in the tuple corresponds to a switch:
        - True: Switch is ON
        - False: Switch is OFF
        - None: Switch state is unchanged
    """

    __slots__ = ()

    def __new__(cls, lst: list[bool | None] | None = None):
        """Convert a list to a SwitchState tuple.

        Parameters
        ----------
        lst : optional list[bool | None]
            The list to convert, defaults to [None, None, None].

        Returns:
        -------
        SwitchState
            The converted SwitchState tuple.
        """
        if lst is None:
            lst = [None, None, None]

        if len(lst) != 3:
            raise ValueError(
                "List must have exactly 3 elements to convert to SwitchState."
            )
        return super().__new__(cls, lst)


class TokenExpiredException(Exception):
    """raised when the token has expired to signal upstream that you need to create a new client or inject a new token."""


class AccountLockedException(Exception):
    """raised when the account is locked."""


class InvalidCredentialsException(Exception):
    """raised when the credentials are invalid."""


class MfaRequiredException(Exception):
    """raised when the account wants a one-time code, which this client cannot give."""


# The server looked at the username and password and gave no token for them.
# Repeating the same login cannot help, and the account locks after three wrong
# attempts.
CREDENTIAL_ERRORS = (
    InvalidCredentialsException,
    AccountLockedException,
    MfaRequiredException,
)


class DeviceTimeoutException(Exception):
    """raised when the device times out."""


class GatewayOfflineException(Exception):
    """raised when the gateway is offline."""


class InvalidDataException(Exception):
    """raised when the API returns data that is structurally invalid"""


class RequestRefusedException(Exception):
    """raised when the server or the gateway refused a change."""


class ChangeQueuedException(Exception):
    """raised when the server kept a change for later because the gateway is offline."""


class NoSuchModeException(Exception):
    """raised when the gateway has no profile for the requested operating mode."""


class PermissionDeniedException(Exception):
    """raised when the API returns code 181 (Operation without permission), typically when polling for an optional accessory (Smart Circuit, V2L) that is not provisioned on the account."""


def _raise_unless_accepted(reply: dict) -> None:
    """Raise if the server did not carry out a change."""
    code, message = reply.get("code"), reply.get("message") or "no reason given"
    if code == 176:
        # Meaning taken from david2069/franklinwh-cloud, not seen here.
        raise ChangeQueuedException(message)
    if code != 200:
        raise RequestRefusedException(f"{code}: {message}")


# Pause before asking again for a tou list that came back empty.
TOU_RETRY_DELAY = 2  # seconds

# Which smart-circuit command a gateway understands is found out by asking. In
# the reports so far, one without the newer command did not answer it at all, and
# one with it answered in about a second. After this many tries without a usable
# answer, while the older command was answered, the question is settled.
CIRCUIT_PROBE_LIMIT = 10  # seconds
CIRCUIT_PROBE_TRIES = 3


# The fields of command 353 that get_stats() reports.
_USAGE_FIELDS = (
    "SW1ExpPower",
    "SW2ExpPower",
    "CarSWPower",
    "SW1ExpEnergy",
    "SW2ExpEnergy",
    "CarSWExpEnergy",
    "CarSWImpEnergy",
)


class HttpClientFactory:
    """Factory to create AsyncClient."""

    @staticmethod
    def default_get_client() -> httpx.AsyncClient:
        """Create an HTTP/2 AsyncClient."""
        return httpx.AsyncClient(http2=True, timeout=DEFAULT_TIMEOUT)

    factory: Callable[..., httpx.AsyncClient] = default_get_client

    @classmethod
    def set_client_factory(cls, factory: Callable[..., httpx.AsyncClient]) -> None:
        """Set AsyncClient factory method."""
        cls.factory = factory

    @classmethod
    def get_client(cls) -> httpx.AsyncClient:
        """Create an AsyncClient via factory method."""
        return cls.factory()


class TokenFetcher(HttpClientFactory):
    """Fetches and refreshes authentication tokens for FranklinWH API."""

    def __init__(self, username: str, password: str) -> None:
        """Initialize the TokenFetcher with the provided username and password."""
        self.username = username
        self.password = password
        self.info: dict | None = None
        # The most recent token this fetcher issued. Clients sharing one
        # fetcher (several gateways on one account) adopt it instead of
        # logging in again - a fresh login invalidates the previous token,
        # so independent logins per gateway ping-pong each other into 401s
        # (richo/homeassistant-franklinwh#87).
        self.token: str | None = None
        # The server's refusal of these credentials, if it refused them. Kept
        # so nothing sends them again; see forget_refusal().
        self.refused: Exception | None = None
        self._lock = asyncio.Lock()

    async def get_token(self):
        """Fetch a new authentication token using the stored credentials.

        Store the intermediate account information in self.info.
        """
        try:
            self.info = await self.fetch_token()
        except CREDENTIAL_ERRORS as err:
            self.refused = err
            raise
        self.refused = None
        self.token = self.info["token"]
        return self.token

    async def replace_token(self, rejected: str) -> str:
        """Return a token newer than `rejected`, logging in at most once.

        Requests run side by side, so several can be told at the same moment
        that their token is dead. The first one through the lock logs in and
        the others take its token; logging in again would kill it.
        """
        async with self._lock:
            if self.token and self.token != rejected:
                return self.token
            self.raise_if_refused()
            return await self.get_token()

    def raise_if_refused(self) -> None:
        """Raise the remembered refusal, if any, without asking the server."""
        if self.refused is not None:
            raise type(self.refused)(*self.refused.args)

    def forget_refusal(self) -> None:
        """Allow one more login with these credentials.

        Every code 400 is read as a refusal, and one of those could be a
        passing fault, so there has to be a way back without a restart.
        """
        self.refused = None

    @staticmethod
    async def login(username: str, password: str):
        """Log in to the FranklinWH API and retrieve an authentication token."""
        await TokenFetcher(username, password).get_token()

    async def fetch_token(self) -> dict:
        """Log in to the FranklinWH API and retrieve account information."""
        url = (
            DEFAULT_URL_BASE + "hes-gateway/terminal/initialize/appUserOrInstallerLogin"
        )
        form = {
            "account": self.username,
            "password": hashlib.md5(self.password.encode()).hexdigest(),
            "lang": "en_US",
            "type": 1,
        }
        async with self.get_client() as client:
            res = await client.post(url, data=form, timeout=10)
        res.raise_for_status()
        js = res.json()

        if js["code"] == 401:
            raise InvalidCredentialsException(js["message"])

        if js["code"] == 400:
            raise AccountLockedException(js["message"])

        result = js.get("result") or {}
        if not result.get("token"):
            # Code 200 and "Query success!", but a challenge instead of a token.
            if result.get("mfaRequired") or result.get("mfaToken"):
                raise MfaRequiredException(
                    "multi-factor authentication is on for this account"
                )
            raise InvalidDataException(
                f"login returned no token ({js['code']}: {js.get('message')})"
            )
        return result


# openAction in command 387; 0 where a circuit was never set with it
_CIRCUIT_ACTIONS = {1: False, 2: True}
_MERGED_MISMATCH = (
    "Smart switches 1 and 2 are merged! Setting them to different values "
    "could do bad things to your house. Aborting."
)


def _circuit_reply(answer: dict) -> dict:
    """Return the gateway's reply to a circuit change, or raise if it said no."""
    reply = json.loads(answer["result"]["dataArea"]) or {}
    if reply.get("result") not in (0, None):
        raise RequestRefusedException(
            f"the gateway refused the change (result {reply['result']})"
        )
    return reply


class Client(HttpClientFactory):
    """Client for interacting with FranklinWH gateway API."""

    _journal: Any = None

    def __init__(
        self,
        fetcher: TokenFetcher,
        gateway: str,
        url_base: str = DEFAULT_URL_BASE,
        journal: Any = None,
    ) -> None:
        """Initialize the Client with the provided TokenFetcher, gateway ID, and optional URL base.

        `journal` records the requests, see journal.py of the integration.
        """
        self.fetcher = fetcher
        self.gateway = gateway
        self.url_base = url_base
        self.token = ""
        self.snno = 0
        # Last complete smart-circuit reading; None in every field until then.
        self._last_usage: dict = dict.fromkeys(_USAGE_FIELDS)
        # Whether circuits are switched with command 387; None: not known yet.
        self._newer_circuits: bool | None = None
        self._circuit_probes = 0
        self._circuit_probe_lock = asyncio.Lock()
        self.session = self.get_client()

        # To log requests, use "Enable debug logging" on the integration page or
        # add this to configuration.yaml:
        # logger:
        #   logs:
        #     custom_components.franklin_wh: debug
        debug_log.attach(self.session, logging.getLogger(__name__))
        self._journal = journal
        if journal is not None:
            debug_log.record(self.session, journal)

    async def _authorized(self, send):
        """Return the reply to send(token), renewing the token once on a 401.

        send gets the token as an argument because self.token may have moved on
        by the time a 401 arrives. Comparing against the token that was really
        sent is what tells "mine is old" from "the current one is dead".
        """
        self.fetcher.raise_if_refused()
        sent = self.token
        reply = await send(sent)
        if reply["code"] != 401:
            return reply
        await self.refresh_token(sent)
        reply = await send(self.token)
        if reply["code"] == 401:
            raise TokenExpiredException(reply.get("message") or "token rejected twice")
        return reply

    async def _post(self, url, payload, params: dict | None = None):
        if params is not None:
            params = params.copy()
            params.update({"gatewayId": self.gateway, "lang": "en_US"})

        async def __post(token):
            return (
                await self.session.post(
                    url,
                    params=params,
                    headers={
                        "loginToken": token,
                        "Content-Type": "application/json",
                    },
                    data=payload,
                )
            ).json()

        return await self._authorized(__post)

    async def _post_form(self, url, payload):
        async def __post(token):
            return (
                await self.session.post(
                    url,
                    headers={
                        "loginToken": token,
                        "Content-Type": "application/x-www-form-urlencoded",
                        "optsource": "3",
                    },
                    data=payload,
                )
            ).json()

        return await self._authorized(__post)

    async def _get(self, url, params: dict | None = None):
        if params is None:
            params = {}
        else:
            params = params.copy()
        params.update({"gatewayId": self.gateway, "lang": "en_US"})

        async def __get(token):
            return (
                await self.session.get(url, params=params, headers={"loginToken": token})
            ).json()

        return await self._authorized(__get)

    async def refresh_token(self, rejected: str | None = None):
        """Replace the token after the server rejected `rejected`.

        If another client on the same fetcher has already logged in since we
        last did, that token is still valid and ours is the one that was
        invalidated - adopt it rather than logging in again (which would in
        turn invalidate theirs).
        """
        rejected = self.token if rejected is None else rejected
        if self._journal is None:
            self.token = await self.fetcher.replace_token(rejected)
            return
        with self._journal.exchange("cloud", "login"):
            self.token = await self.fetcher.replace_token(rejected)

    async def get_accessories(self):
        """Get the list of accessories connected to the gateway."""
        url = self.url_base + "hes-gateway/common/getAccessoryList"
        # with no accessories this returns:
        # {"code":200,"message":"Query success!","result":[],"success":true,"total":0}
        return (await self._get(url))["result"]

    async def get_smart_switch_state(self, status: dict | None = None) -> SwitchState:
        """Get the current state of the smart switches.

        From openAction (command 387) on gateways that have it; a circuit that is
        neither on nor off there is None. Otherwise read from SwNMode (command
        311), which followed the app where pro_load (command 203) did not,
        according to david2069/franklinwh-cloud. pro_load is used for a circuit
        whose SwNMode is missing or is neither on nor off. Pass `status` to use
        a get_circuit_settings() you already have.
        """
        if status is None:
            status = await self.get_circuit_settings()
        if "smartSwitch" in status:
            actions = {c["index"]: c.get("openAction") for c in status["smartSwitch"]}
            return SwitchState([_CIRCUIT_ACTIONS.get(actions[n]) for n in (1, 2, 3)])
        switches = [status.get(f"Sw{n}Mode") for n in (1, 2, 3)]
        if any(x not in (0, 1) for x in switches):
            loads = (await self._status())["pro_load"]
            switches = [x if x in (0, 1) else loads[i] for i, x in enumerate(switches)]
        return SwitchState([x == 1 for x in switches])

    async def get_circuit_settings(self, probe: bool = True) -> dict:
        """Return the smart-circuit settings from the command this gateway acts on.

        The app switches the newer smart-circuit module with command 387. An
        answer to 311 does not show that 311 is the right one: in issue #6 the
        gateway stored and reported what was written there without switching the
        circuit. Nor does any answer to 387: a gateway without the newer module
        can send a blank one, in which no circuit was ever set. So 387 is used if
        its answer has a circuit that is on or off, and 311 otherwise. With
        probe=False an open question stays open, which saves waiting for an
        answer that may not come.
        """
        if probe and self._newer_circuits is None:
            async with self._circuit_probe_lock:
                if self._newer_circuits is None and (block := await self._probe_circuits()):
                    self._newer_circuits = True
                    return block
        if self._newer_circuits:
            return await self._circuit_block()
        status = await self._switch_status()
        if probe and self._newer_circuits is None:
            # Counted only now: the gateway is online and answers the older one.
            self._circuit_probes += 1
            if self._circuit_probes >= CIRCUIT_PROBE_TRIES:
                self._newer_circuits = False
        return status

    async def _probe_circuits(self) -> dict | None:
        """Return the reply to command 387, or None if there is no usable one."""
        try:
            async with asyncio.timeout(CIRCUIT_PROBE_LIMIT):
                block = await self._circuit_block()
            if not any(c.get("openAction") in _CIRCUIT_ACTIONS for c in block["smartSwitch"]):
                raise InvalidDataException("no circuit was ever set with it")
            return block
        except CREDENTIAL_ERRORS:
            raise
        except Exception as err:  # noqa: BLE001 - whatever it is, 311 is next
            logging.getLogger(__name__).debug(
                "No usable answer to the newer smart-circuit command: %s: %s", type(err).__name__, err
            )
            return None

    # Sends a 387, the settings of the newer smart-circuit module. Captured from
    # the app by jkt628: https://github.com/richo/franklinwh-python/issues/35
    async def _circuit_block(self) -> dict:
        payload = self._build_payload(387, {"opt": 0})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        block = json.loads(data)
        if (
            not isinstance(block, dict)
            or not isinstance(block.get("merge"), list)
            or not isinstance(block.get("smartSwitch"), list)
            or sorted(c.get("index", 0) for c in block["smartSwitch"]) != [1, 2, 3]
        ):
            raise InvalidDataException("the gateway did not report its circuit settings")
        return block

    async def _set_circuit_block(self, block: dict, state: SwitchState) -> dict:
        """Switch circuits with command 387, given a block that was just read.

        The whole block goes back. Without "merge" in it the gateway separates
        circuits 1 and 2, which are one 240 V load where they are merged.
        """
        if any(block["merge"]) and state[0] != state[1]:
            raise RuntimeError(_MERGED_MISMATCH)
        circuits = []
        for circuit in block["smartSwitch"]:
            wanted = state[circuit["index"] - 1]
            if wanted is not None:
                circuit = circuit | {"openAction": 2 if wanted else 1}
            circuits.append(circuit)
        payload = self._build_payload(387, block | {"opt": 1, "smartSwitch": circuits})
        return _circuit_reply(await self._mqtt_send(payload))

    async def set_smart_switch_state(self, state: SwitchState):
        """Set the state of the smart circuits.

        Setting a value in the state tuple to True will turn on that circuit,
        setting to False will turn it off. Setting to None will make it
        unchanged.

        Raises RequestRefusedException if the gateway says no. Returning is not
        proof of success: the gateway also acknowledges changes it then drops,
        so read the state back.
        """

        payload = await self.get_circuit_settings()
        if payload and "smartSwitch" in payload:
            return await self._set_circuit_block(payload, state)
        if not payload or "SwMerge" not in payload:
            # The whole block is sent back, so do not build on an empty one.
            raise InvalidDataException("the gateway did not report its circuit settings")
        payload["opt"] = 1
        payload.pop("modeChoose", None)
        payload.pop("result", None)

        if payload["SwMerge"] == 1:
            if state[0] != state[1]:
                raise RuntimeError(_MERGED_MISMATCH)

        for i in range(3):
            sw = i + 1
            msg_type = f"Sw{sw}MsgType"
            # What kind of change this is for the circuit: 0 none, 1 on/off,
            # 2 schedule. One left over from an earlier change must not be sent
            # again for a circuit that is to stay as it is.
            if msg_type in payload:
                payload[msg_type] = 0
            if state[i] is not None:
                mode = f"Sw{sw}Mode"
                pro_load = f"Sw{sw}ProLoad"

                payload[msg_type] = 1
                payload[mode] = int(bool(state[i]))
                payload[pro_load] = payload[mode] ^ 1

        wire_payload = self._build_payload(311, payload)
        return _circuit_reply(await self._mqtt_send(wire_payload))

    # Sends a 203 which is a high level status
    async def _status(self):
        payload = self._build_payload(203, {"opt": 1, "refreshData": 1})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    # Sends a 311 which appears to be a more specific switch command
    async def _switch_status(self):
        payload = self._build_payload(311, {"opt": 0, "order": self.gateway})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    # Sends a 353 which grabs real-time smart-circuit load information
    # https://github.com/richo/homeassistant-franklinwh/issues/27#issuecomment-2714422732
    async def _switch_usage(self):
        payload = self._build_payload(353, {"opt": 0, "order": self.gateway})
        data = (await self._mqtt_send(payload))["result"]["dataArea"]
        return json.loads(data)

    async def _usage_or_last(self) -> dict:
        """Return the smart-circuit loads, or the last ones after a code 181.

        The server answers 181 to this command now and then, and possibly always
        without a smart-circuit module (richo/franklinwh-python#38). That is no
        reason to lose the rest of the statistics.
        """
        try:
            return await self._switch_usage()
        except PermissionDeniedException as err:
            logging.getLogger(__name__).debug(
                "Smart-circuit loads refused (%s); keeping the last values", err
            )
            return self._last_usage

    async def set_mode(self, mode):
        """Set the operating mode of the FranklinWH gateway.

        Sends nothing unless the gateway's own profile for the mode and its
        Storm Hedge setting could be read, and raises if the server does not
        accept the change.
        """
        # Time of use:
        # currendId=9322&gatewayId=___&lang=EN_US&oldIndex=3&soc=15&stromEn=1&workMode=1

        # Emergency Backup:
        # currendId=9324&gatewayId=___&lang=EN_US&oldIndex=1&soc=100&stromEn=1&workMode=3

        # Self consumption
        # currendId=9323&gatewayId=___&lang=EN_US&oldIndex=2&soc=20&stromEn=1&workMode=2
        try:
            settings = await self.get_tou_settings()
        except InvalidDataException:
            # An empty answer is usually gone on the next try.
            await asyncio.sleep(TOU_RETRY_DELAY)
            settings = await self.get_tou_settings()
        profile = settings["profiles"].get(mode.workMode)
        if profile is None:
            raise NoSuchModeException(
                f"the gateway has no {WORK_MODE_TO_NAME.get(mode.workMode, mode.workMode)} profile"
            )
        # Use the gateway's own values, not the class constants: ids differ per
        # account, and oldIndex ships alongside the profile that owns it.
        mode.currendId = profile.get("id")
        if mode.currendId is None:
            raise InvalidDataException("the gateway's profile for this mode has no id")
        if profile.get("oldIndex") is not None:
            mode.oldIndex = profile["oldIndex"]
        if mode.stromEn is None:
            mode.stromEn = settings["stromEn"]
        if mode.stromEn is None:
            raise InvalidDataException("the gateway did not report its Storm Hedge setting")

        url = DEFAULT_URL_BASE + "hes-gateway/terminal/tou/updateTouMode"
        payload = mode.payload(self.gateway)
        _raise_unless_accepted(await self._post_form(url, payload))

    async def get_tou_settings(self):
        """Fetch the gateway's tou profile list, the active profile, and stromEn.

        This is the authoritative source for everything set_mode() needs to send:
        the profile ids are per-account (not the 9322/9323/9324 constants), oldIndex
        differs per mode, and stromEn is the user's Storm Hedge setting.

        Raises InvalidDataException if there is no list in the reply, which
        happens now and then.
        """
        url = self.url_base + "hes-gateway/terminal/tou/getGatewayTouListV2"
        reply = await self._post(url, None, {"showType": 1})
        res = reply.get("result")
        if reply.get("code") != 200 or not res or not res.get("list"):
            raise InvalidDataException(
                f"no operating mode list in the reply ({reply.get('code')}: {reply.get('message')})"
            )
        active = res.get("currendId")
        profiles = {m.get("workMode"): m for m in res["list"]}
        return {"active_id": active, "profiles": profiles, "stromEn": res.get("stromEn")}

    async def get_mode(self):
        """Get the current operating mode of the FranklinWH gateway.

        Resolved from the tou list rather than a constant table: profile ids are
        per-account, so mapping runingMode through MODE_MAP raises KeyError on any
        gateway that does not happen to use 9322/9323/9324.
        """
        settings = await self.get_tou_settings()
        for work_mode, profile in settings["profiles"].items():
            if profile.get("id") == settings["active_id"]:
                name = WORK_MODE_TO_NAME.get(work_mode)
                if name is None:
                    raise RuntimeError(f"Unknown workMode {work_mode}")
                return (name, profile.get("soc"))
        raise RuntimeError(f"Active profile {settings['active_id']} not in tou list")

    async def get_stats(self) -> Stats:
        """Get current statistics for the FHP.

        This includes instantaneous measurements for current power, as well as totals for today (in local time)

        The smart-circuit and V2L values are None if the server has refused them
        since this client was created.
        """
        tasks = [f() for f in [self.get_composite_info, self._usage_or_last]]
        info, sw_data = await asyncio.gather(*tasks)
        # The API sometimes answers with result: null. Guard before indexing;
        # upstream checks `data` one line too late and raises TypeError instead.
        data = info.get("runtimeData") if info else None
        if data is None:
            raise InvalidDataException("getDeviceCompositeInfo returned no runtimeData")

        grid_status: GridStatus = GridStatus.NORMAL
        if "offgridreason" in data:
            grid_status = GridStatus.from_offgridreason(data["offgridreason"])

        stats = Stats(
            Current(
                data["p_sun"],
                data["p_gen"],
                data["genStat"] > 1,
                data["p_fhp"],
                data["p_uti"],
                data["p_load"],
                data["soc"],
                sw_data["SW1ExpPower"],
                sw_data["SW2ExpPower"],
                sw_data["CarSWPower"],
                grid_status,
            ),
            Totals(
                data["kwh_fhp_chg"],
                data["kwh_fhp_di"],
                data["kwh_uti_in"],
                data["kwh_uti_out"],
                data["kwh_sun"],
                data["kwh_gen"],
                data["kwh_load"],
                sw_data["SW1ExpEnergy"],
                sw_data["SW2ExpEnergy"],
                sw_data["CarSWExpEnergy"],
                sw_data["CarSWImpEnergy"],
            ),
        )
        self._last_usage = sw_data  # only now: it had every field
        return stats

    def next_snno(self):
        """Get the next sequence number for API requests."""
        self.snno += 1
        return self.snno

    def _build_payload(self, ty, data):
        raw = json.dumps(data, separators=(",", ":"))
        blob = raw.encode("utf-8")
        crc = to_hex(zlib.crc32(blob))
        ts = int(time.time())

        temp = json.dumps(
            {
                "lang": "EN_US",
                "cmdType": ty,
                "equipNo": self.gateway,
                "type": 0,
                "timeStamp": ts,
                "snno": self.next_snno(),
                "len": len(blob),
                "crc": crc,
                "dataArea": "DATA",
            }
        )
        # We do it this way because without a canonical way to generate JSON we can't risk reordering breaking the CRC.
        return temp.replace('"DATA"', raw)

    async def _mqtt_send(self, payload):
        url = DEFAULT_URL_BASE + "hes-gateway/terminal/sendMqtt"

        res = await self._post(url, payload)
        if res["code"] == 102:
            raise DeviceTimeoutException(res["message"])
        if res["code"] == 136:
            raise GatewayOfflineException(res["message"])
        if res["code"] == 181:
            raise PermissionDeniedException(res["message"])
        assert res["code"] == 200, f"{res['code']}: {res['message']}"
        return res

    async def set_grid_status(self, status: GridStatus, soc: int = 5):
        """Set the grid status of the FranklinWH gateway.

        Parameters
        ----------
        status : GridStatus
            The desired grid status to set.
        """
        url = self.url_base + "hes-gateway/terminal/updateOffgrid"
        payload = {
            "gatewayId": self.gateway,
            "offgridSet": int(status != GridStatus.NORMAL),
            "offgridSoc": soc,
        }
        await self._post(url, json.dumps(payload))

    async def get_export_settings(self) -> ExportSettings:
        """Get the current grid export mode and power limit.

        Returns:
        -------
        ExportSettings
            The active export mode and optional kW cap.
        """
        url = self.url_base + "hes-gateway/terminal/tou/getPowerControlSetting"
        result = (await self._get(url))["result"]
        mode = ExportMode.from_flag(result["gridFeedMaxFlag"])
        feed_max = result.get("gridFeedMax", -1.0)
        limit_kw = None if feed_max < 0 else feed_max
        return ExportSettings(mode=mode, limit_kw=limit_kw)

    async def set_export_settings(
        self, mode: ExportMode, limit_kw: float | None = None
    ) -> None:
        """Set the grid export mode and optional power limit.

        Uses a read-modify-write pattern: the setPowerControlV2 endpoint
        requires all existing settings to be echoed back alongside the
        fields being changed.

        Parameters
        ----------
        mode : ExportMode
            The desired export mode.
        limit_kw : float | None, optional
            Export power cap in kW (0.1–10000.0). None means unlimited.
            Ignored when mode is NO_EXPORT.
        """
        get_url = self.url_base + "hes-gateway/terminal/tou/getPowerControlSetting"
        set_url = self.url_base + "hes-gateway/terminal/tou/setPowerControlV2"

        # Read current settings — endpoint requires all fields posted back
        current = (await self._get(get_url))["result"]

        if mode == ExportMode.NO_EXPORT:
            feed_max = 0.0
            discharge_max = 0.0
        elif mode == ExportMode.SOLAR_AND_APOWER:
            feed_max = -1.0 if limit_kw is None else float(limit_kw)
            discharge_max = -1.0
        else:  # SOLAR_ONLY
            feed_max = -1.0 if limit_kw is None else float(limit_kw)
            discharge_max = 0.0

        payload = {k: v for k, v in current.items() if v is not None}
        payload.update({
            "gatewayId": self.gateway,
            "lang": "EN_US",
            "gridFeedMaxFlag": mode.value,
            "gridFeedMax": feed_max,
            "globalGridDischargeMax": discharge_max,
        })

        res = await self.session.post(
            set_url,
            headers={"loginToken": self.token, "Content-Type": "application/json"},
            data=json.dumps(payload),
        )
        res.raise_for_status()
        body = res.json()
        if body.get("code") != 200:
            raise RuntimeError(f"set_export_settings failed: {body}")

    async def set_mode_reserve(self, work_mode: int, soc: int) -> None:
        """Set one mode's reserve SOC without switching to it (updateSocV2).

        From richo/franklinwh-python#37. Emergency Backup reports
        editSocFlag=false and the server rejects writes to it.
        """
        if work_mode not in WORK_MODE_TO_NAME:
            raise ValueError(f"Invalid work_mode {work_mode!r}; expected one of {sorted(WORK_MODE_TO_NAME)}")
        if not 0 <= soc <= 100:
            raise ValueError(f"Invalid soc {soc!r}; expected 0-100")
        url = self.url_base + "hes-gateway/terminal/tou/updateSocV2"
        _raise_unless_accepted(
            await self._post(
                url, "", {"workMode": str(work_mode), "electricityType": "1", "soc": str(soc)}
            )
        )

    async def get_composite_info(self):
        """Get composite information about the FranklinWH gateway."""
        url = self.url_base + "hes-gateway/terminal/getDeviceCompositeInfo"
        params = {"refreshFlag": 1}
        return (await self._get(url, params))["result"]

    async def set_generator(self, enabled: bool):
        """Enable or disable the generator on the FranklinWH gateway.

        Parameters
        ----------
        enabled : bool
            True to enable the generator, False to disable it.
        """
        url = self.url_base + "hes-gateway/terminal/updateIotGenerator"
        payload = {"manuSw": 1 + int(enabled), "gatewayId": self.gateway, "opt": 1}
        await self._post(url, json.dumps(payload))

    async def get_home_gateway_list(self):
        """Get the list of Home Gateways associated with the account.

        Returns:
        -------
        JSON payload containing the list of Home Gateway information
        - email account linked (binded), location, timezone, etc.
        - number of aGates, status (online/offline), model, firmware version, etc
        - connectivity type (4G/WiFi/Ethernet), etc
        """
        url = DEFAULT_URL_BASE + "hes-gateway/terminal/getHomeGatewayList"
        return (await self._get(url))["result"]


class UnknownMethodsClient(Client):
    """A client that also implements some methods that don't obviously work, for research purposes."""

    async def get_controllable_loads(self):
        """Get the list of controllable loads connected to the gateway."""
        url = (
            self.url_base
            + "hes-gateway/terminal/selectTerGatewayControlLoadByGatewayId"
        )
        params = {"id": self.gateway, "lang": "en_US"}
        headers = {"loginToken": self.token}
        res = await self.session.get(url, params=params, headers=headers)
        return res.json()

    async def get_accessory_list(self):
        """Get the list of accessories connected to the gateway."""
        url = self.url_base + "hes-gateway/terminal/getIotAccessoryList"
        params = {"gatewayId": self.gateway, "lang": "en_US"}
        headers = {"loginToken": self.token}
        res = await self.session.get(url, params=params, headers=headers)
        return res.json()

