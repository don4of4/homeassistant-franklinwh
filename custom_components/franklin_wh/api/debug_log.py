"""Debug logging of cloud requests that is safe to paste into a public issue.

Text is hidden unless it is known to be harmless, so a field nobody thought of
stays private. Numbers stay readable, because they are what a report needs:
circuit states, profile ids, result codes. Headers are never logged; they carry
the login token.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import parse_qsl

import httpx

HIDDEN = "<hidden>"

# Numbers and strings under these keys identify a person, a place or a device.
_PRIVATE_KEY = re.compile(
    r"(?i:token|passw|account|mail|phone|mobile|address|zip|postc|province|latitude|longitude)"
    r"|^(?i:lat|lng|lon|sn)$|(?:S[nN]|serialNo|SerialNo|equipNo|userId|gatewayId)$"
)
_MODE_NAMES = {"tou", "time of use", "self consumption", "emergency backup"}
# Times, dates, versions and small numbers sent as text.
_PLAIN = re.compile(r"[\d:.,/ +-]{0,10}")
# Serial numbers and e-mail addresses inside a server message.
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b(?:[0-9a-fA-F]{1,4}:+){3,}[0-9a-fA-F]{0,4}")
_IDENTIFIER = re.compile(r"\S+@\S+|\b(?=\w*\d)\w{10,}\b")


def scrub(value: Any, key: str = "") -> Any:
    """Return a copy of `value` without anything that identifies the owner."""
    if isinstance(value, dict):
        return {k: scrub(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, key) for v in value]
    if value is None or isinstance(value, bool):
        return value
    if _PRIVATE_KEY.search(key):
        return HIDDEN
    if isinstance(value, float):
        return value
    if isinstance(value, int):
        return value if abs(value) < 10**11 else HIDDEN
    if not isinstance(value, str):
        return HIDDEN
    if value[:1] in ("{", "["):
        # The gateway's own reply travels as JSON inside a string.
        try:
            return scrub(json.loads(value), key)
        except ValueError:
            return HIDDEN
    if key == "message":
        return scrub_text(value)
    if _PLAIN.fullmatch(value) or value.lower() in _MODE_NAMES:
        return value
    return HIDDEN


def scrub_text(text: str) -> str:
    """Return a message without addresses, serial numbers and e-mail addresses."""
    return _IDENTIFIER.sub(HIDDEN, _IP.sub(HIDDEN, text))


def _body(content: bytes, content_type: str) -> Any:
    if not content:
        return None
    if content_type.startswith("application/x-www-form-urlencoded"):
        return scrub(dict(parse_qsl(content.decode("utf-8", "replace"))))
    try:
        return scrub(json.loads(content))
    except ValueError:
        # Such as the HTML page of a 502.
        return f"<{len(content)} bytes of {content_type or 'unknown type'}>"


def record(session: httpx.AsyncClient, journal: Any) -> None:
    """Put each request on `session`, answered or not, into `journal`."""
    send = session.send

    async def recorded(request: httpx.Request, **options: Any) -> httpx.Response:
        call = request.url.path.rsplit("/", 1)[-1]
        sent = _body(request.content, request.headers.get("Content-Type", ""))
        sent = {
            k: v
            for k, v in {**dict(request.url.params), **(sent if isinstance(sent, dict) else {})}.items()
            if k != "lang"
        }
        area = sent.get("dataArea")
        if command := sent.get("cmdType"):
            call += f" {command}"
        change = "/update" in request.url.path or call.startswith("set") or (
            isinstance(area, dict) and area.get("opt") == 1 and command != 203
        )
        with journal.exchange("cloud", call, sent, change=change) as result:
            response = await send(request, **options)
            await response.aread()
            result["status"] = response.status_code
            try:
                result["got"] = got = json.loads(response.content)
            except ValueError:  # such as the HTML page of a 502
                got = None
                result["bytes"] = len(response.content)
            # 401 is routine: the FranklinWH app took over the login.
            result["failed"] = response.status_code != 200 or (
                isinstance(got, dict) and got.get("code") not in (200, 401)
            )
        return response

    session.send = recorded


def attach(session: httpx.AsyncClient, logger: logging.Logger) -> None:
    """Log each request and reply on `session` while `logger` is at debug.

    The level is checked per request, so Home Assistant's "Enable debug
    logging" button works without a restart.
    """

    async def log_request(request: httpx.Request) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Request: %s %s %s %s",
                request.method,
                request.url.path,
                scrub(dict(request.url.params)),
                _body(request.content, request.headers.get("Content-Type", "")),
            )

    async def log_response(response: httpx.Response) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            await response.aread()
            logger.debug(
                "Response: %s %s %s",
                response.status_code,
                response.url.path,
                _body(response.content, response.headers.get("Content-Type", "")),
            )

    session.event_hooks["request"].append(log_request)
    session.event_hooks["response"].append(log_response)
