"""Helpers for interacting with the FranklinWH API."""

from typing import Final

import httpx

DEFAULT_URL_BASE: Final[str] = "https://energy.franklinwh.com/"

# Many calls are relayed to the gateway and usually take 2 to 7 seconds, so
# httpx's own default of 5 seconds gives up on requests that would succeed.
DEFAULT_TIMEOUT: Final = httpx.Timeout(20, connect=10)
