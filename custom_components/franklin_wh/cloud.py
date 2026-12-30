"""How the integration reads from and writes to the FranklinWH cloud.

One place for the rules every cloud-backed platform follows:
  - a read is tried a few times, within one overall time limit
  - a control keeps its last value through a few failed polls
  - a refused login is never repeated; Home Assistant asks for the password
  - a failed write is reported with a readable reason and never repeated
  - a poll that a write overlapped is discarded, because it may be out of date
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
import logging
from typing import Any

import httpx

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import describe_exception
from .api import CREDENTIAL_ERRORS, ChangeQueuedException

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


def one_at_a_time(client: Any, settings: str) -> asyncio.Lock:
    """Return the lock for changes to one group of settings on a gateway.

    For settings that FranklinWH only takes as a whole block: a change reads the
    block, edits it and sends it back, so a second one must not start from a
    block read before the first was stored. Home Assistant does not prevent
    that, because two entities can share a block.
    """
    return client.__dict__.setdefault("_change_locks", {}).setdefault(settings, asyncio.Lock())


@asynccontextmanager
async def _readable_errors(action: str) -> AsyncIterator[None]:
    """Turn any failure of a write into an error a user can read."""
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
    except ChangeQueuedException as err:
        raise HomeAssistantError(
            f"Could not {action} yet: the gateway is offline. FranklinWH has queued "
            f"the change and may apply it later ({err})."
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
        self._writes = 0  # finished writes, successful or not
        self._refresh_waiting = False

    async def _async_update_data(self) -> T:
        self._refresh_waiting = False
        writes = self._writes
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
        if writes != self._writes:
            self.logger.debug("Discarding %s read during a write", self._label)
            if self._missed >= KEEP_POLLS:
                self.refresh_soon()
            # Otherwise the write's own value is shown until the next poll. An
            # immediate read may still return the old one.
            return self.data
        self._missed = 0
        return data

    @asynccontextmanager
    async def write(self, action: str, **values: Any) -> AsyncIterator[None]:
        """Wrap a cloud write. `action` completes the sentence "Could not ...".

        `values` go into the data once the write has succeeded. Without them,
        or after a failure, the last value is no longer trusted: if the next
        read fails too, the entity becomes unavailable instead of showing the
        state from before the write. A failure also asks for that read.

        Writes are not repeated: after a timeout the first one may have worked.
        """
        known = False
        try:
            async with _readable_errors(action):
                yield
            known = bool(values) and self.data is not None
        except HomeAssistantError:
            self.refresh_soon()
            raise
        finally:
            if known:
                self.applied(**values)
            else:
                self._writes += 1
                self._missed = KEEP_POLLS

    def applied(self, **values: Any) -> None:
        """Take over values that a write is known to have set."""
        self._writes += 1
        if self.data is not None:
            self.data.update(values)

    def confirmed(self, data: T) -> None:
        """Take over a complete state that was read back during a write()."""
        self._missed = 0
        self.async_set_updated_data(data)

    def refresh_soon(self) -> None:
        """Refresh without making the caller wait for the cloud.

        Not async_request_refresh: its debouncer drops the request when a poll
        is still running ten seconds later. This one waits for that poll.
        """
        if self._refresh_waiting:
            return
        self._refresh_waiting = True
        self.hass.async_create_task(
            self.async_refresh(), f"{self.name} refresh", eager_start=False
        )
