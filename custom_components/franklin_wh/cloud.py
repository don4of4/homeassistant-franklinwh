"""How the integration reads from and writes to the FranklinWH cloud.

One place for the rules every cloud-backed platform follows:
  - a read is tried a few times, within one overall time limit
  - a control keeps its last value through a few failed polls
  - a refused login is never repeated; Home Assistant asks for the password
  - a failed write is reported with a readable reason and never repeated
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
import logging

import httpx

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import describe_exception
from .api import CREDENTIAL_ERRORS

_LOGGER = logging.getLogger(__name__)

READ_ATTEMPTS = 3
READ_RETRY_DELAY = 2  # seconds
# Limit for one refresh, retries included. Home Assistant stops waiting for a
# platform after 60 seconds, and a hung connection must not stop the polling.
TIME_LIMIT = 45  # seconds
# Failed polls a control sits out with its last value before it goes unavailable.
KEEP_POLLS = 3


async def read_cloud[T](
    read: Callable[[], Awaitable[T]],
    *,
    attempts: int | None = None,
    delay: float | None = None,
    limit: float | None = None,
) -> T:
    """Return read(), repeating it after a transient failure.

    Everything except a refused login counts as transient: franklinwh raises a
    documented set of exceptions, but a malformed reply surfaces as a TypeError
    or KeyError (richo/homeassistant-franklinwh#82).
    """
    attempts = READ_ATTEMPTS if attempts is None else attempts
    delay = READ_RETRY_DELAY if delay is None else delay
    limit = TIME_LIMIT if limit is None else limit
    last: Exception | None = None
    try:
        async with asyncio.timeout(limit):
            for attempt in range(1, attempts + 1):
                if attempt > 1:
                    await asyncio.sleep(delay)
                try:
                    return await read()
                except CREDENTIAL_ERRORS:
                    raise
                except Exception as err:  # noqa: BLE001 - see docstring
                    last = err
                    # Routine, so debug; the caller reports the final outcome.
                    _LOGGER.debug(
                        "Attempt %d/%d failed: %s", attempt, attempts, describe_exception(err)
                    )
    except TimeoutError:
        if last is None:
            last = TimeoutError(f"no answer within {limit:.0f} seconds")
    assert last is not None
    raise last


@asynccontextmanager
async def cloud_write(action: str) -> AsyncIterator[None]:
    """Turn any failure of a write into an error a user can read.

    Writes are not repeated: after a timeout the first one may have worked.
    """
    try:
        async with asyncio.timeout(TIME_LIMIT):
            yield
    except HomeAssistantError:
        raise
    except (TimeoutError, httpx.TimeoutException) as err:
        raise HomeAssistantError(
            f"Could not {action}: FranklinWH did not answer in time "
            f"({type(err).__name__}). The change may still have been applied."
        ) from err
    except Exception as err:
        raise HomeAssistantError(f"Could not {action}: {describe_exception(err)}") from err


class CloudCoordinator[T](DataUpdateCoordinator[T]):
    """Coordinator for the cloud-backed controls."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        config_entry: ConfigEntry | None,
        name: str,
        label: str,
        read: Callable[[], Awaitable[T]],
        update_interval: timedelta,
    ) -> None:
        """Initializer. `label` names the data in error messages."""
        super().__init__(
            hass,
            logger,
            config_entry=config_entry,
            name=name,
            update_interval=update_interval,
            always_update=False,
        )
        self._label = label
        self._read = read
        self._missed = 0

    async def _async_update_data(self) -> T:
        try:
            data = await self._read()
        except ConfigEntryAuthFailed:
            raise
        except CREDENTIAL_ERRORS as err:
            raise ConfigEntryAuthFailed(describe_exception(err)) from err
        except Exception as err:  # noqa: BLE001 - any bad reply is a failed poll
            reason = (
                str(err)
                if isinstance(err, UpdateFailed)
                # Name the type: franklinwh raises bare exceptions such as
                # InvalidDataException() whose str() is empty (#82).
                else f"Error fetching {self._label}: {describe_exception(err)}"
            )
            if self.data is None or self._missed >= KEEP_POLLS:
                raise UpdateFailed(reason) from err
            self._missed += 1
            self.logger.warning(
                "%s; keeping the last value (missed poll %d of %d)",
                reason, self._missed, KEEP_POLLS,
            )
            return self.data
        self._missed = 0
        return data

    def expect_change(self) -> None:
        """Stop trusting the last value, because a write is about to go out.

        If the read after it fails, the entity becomes unavailable instead of
        showing the state from before the write.
        """
        self._missed = KEEP_POLLS

    def refresh_soon(self) -> None:
        """Refresh without making the caller wait for the cloud."""
        self.hass.async_create_task(
            self.async_request_refresh(), f"{self.name} refresh", eager_start=False
        )
