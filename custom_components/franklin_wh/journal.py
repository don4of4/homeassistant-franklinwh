"""A short record of what was said to and by FranklinWH, for problem reports.

A fault is usually noticed after it happened, when it is too late to switch on
debug logging. So the last exchanges are always kept in memory, for the
diagnostics download. What identifies the owner is taken out before anything is
stored, not when the file is made.

Failures and changes are kept longer than plain reads: they are few, and they are
what a report is about.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import logging
import re
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN, entry_gateway
from .api.debug_log import HIDDEN, scrub, scrub_text

OPTION_LONG = "long_record"

SHORT = timedelta(hours=1)
LONG = timedelta(hours=24)
# Characters of JSON. GitHub takes attachments of up to 25 MB.
SHORT_SIZE = 1_000_000
LONG_SIZE = 8_000_000
IMPORTANT = 100  # failures and changes, however old
SAVE_DELAY = 1800  # seconds; the long record is also written when Home Assistant stops

_PACKAGE = __name__.rpartition(".")[0]


class Journal:
    """The record of one gateway."""

    def __init__(self, private: list[str] | None = None) -> None:
        """`private` are texts to hide wherever they turn up, such as the address."""
        self.long = False
        self._hide(private or [])
        self._recent: deque[tuple[dict, int]] = deque()
        self._size = 0
        self._important: deque[dict] = deque(maxlen=IMPORTANT)
        self.on_change = lambda: None

    def _hide(self, private: list[str]) -> None:
        words = sorted({p for p in private if len(p) > 3}, key=len, reverse=True)
        self._private = re.compile("|".join(map(re.escape, words)), re.I) if words else None

    def text(self, value: str) -> str:
        """Return a message without what identifies the owner."""
        if self._private is not None:
            value = self._private.sub(HIDDEN, value)
        return scrub_text(value)

    def add(self, important: bool = False, **event: Any) -> None:
        """Store an event. Everything in it has to be scrubbed already."""
        event = {"at": dt_util.utcnow().isoformat(timespec="milliseconds"), **event}
        if important:
            self._important.append(event)
        else:
            size = len(json.dumps(event, default=str))
            self._recent.append((event, size))
            self._size += size
        self._trim()
        self.on_change()

    def _trim(self) -> None:
        oldest = (dt_util.utcnow() - (LONG if self.long else SHORT)).isoformat()
        limit = LONG_SIZE if self.long else SHORT_SIZE
        while self._recent and (self._size > limit or self._recent[0][0]["at"] < oldest):
            self._size -= self._recent.popleft()[1]

    @contextmanager
    def exchange(self, via: str, call: str, sent: Any = None, *, change: bool = False):
        """Record what happens inside: yields a dict to put the answer into.

        Set "got" to the answer (it is scrubbed here), "status" and so on.
        """
        started = time.monotonic()
        result: dict[str, Any] = {}
        event: dict[str, Any] = {"via": via, "call": call}
        if sent is not None:
            event["sent"] = scrub(sent)
        failed = False
        try:
            yield result
        except BaseException as err:  # also a cancelled request: it was sent
            failed = True
            event["error"] = self.text(f"{type(err).__name__}: {err}".removesuffix(": "))
            raise
        finally:
            if "got" in result:
                result["got"] = scrub(result["got"])
            failed = failed or bool(result.pop("failed", False))
            event["ms"] = round((time.monotonic() - started) * 1000)
            self.add(important=failed or change, **event, **result)

    def dump(self) -> dict[str, Any]:
        """Return the record, oldest event first."""
        self._trim()
        return {
            "failures_and_changes": list(self._important),
            "reads": [event for event, _ in self._recent],
        }

    def load(self, data: dict[str, Any]) -> None:
        """Put an earlier record in front of this one."""
        new = self.dump()
        self._recent.clear()
        self._size = 0
        for event in [*data.get("reads", []), *new["reads"]]:
            size = len(json.dumps(event, default=str))
            self._recent.append((event, size))
            self._size += size
        self._important = deque(
            [*data.get("failures_and_changes", []), *new["failures_and_changes"]],
            maxlen=IMPORTANT,
        )
        self._trim()

    def last_errors(self, count: int) -> list[str]:
        """Return the most recent failures and log messages, one line each."""
        lines = []
        for event in reversed(self._important):
            if what := event.get("log") or event.get("error"):
                lines.append(f"{event['at']} {event.get('call', '')} {what}".replace("  ", " "))
            if len(lines) == count:
                break
        return lines[::-1]


class _LogHandler(logging.Handler):
    """Adds this integration's warnings and errors to the records."""

    def __init__(self, journals: dict[str, Journal]) -> None:
        super().__init__(logging.WARNING)
        self._journals = journals

    def emit(self, record: logging.LogRecord) -> None:
        try:
            where = record.name.removeprefix(_PACKAGE).lstrip(".")
            message = record.getMessage()
            if record.exc_info and record.exc_info[0] is not None:
                message += f" [{record.exc_info[0].__name__}]"
            for journal in list(self._journals.values()):
                journal.add(True, log=f"{record.levelname} {where}: {journal.text(message)}")
        except Exception:  # noqa: BLE001 - never let the record break the integration
            self.handleError(record)


def get_journal(hass: HomeAssistant, gateway: str) -> Journal:
    """Return the record for a gateway, starting one if there is none."""
    journals: dict[str, Journal] = hass.data.setdefault(DOMAIN, {}).setdefault("journals", {})
    if gateway not in journals:
        journals[gateway] = Journal([gateway])
        if len(journals) == 1:
            handler = hass.data[DOMAIN]["journal_handler"] = _LogHandler(journals)
            logging.getLogger(_PACKAGE).addHandler(handler)
    return journals[gateway]


def _store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.record.{entry.entry_id}", private=True)


async def start_journal(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Start the record of an entry, or go on with the stored one."""
    journal = get_journal(hass, entry_gateway(entry))
    journal._hide([
        str(entry.data[key])
        for key in ("host", "username", "password", "gateway_id", "serial")
        if entry.data.get(key)
    ])
    store = _store(hass, entry)
    waiting = False

    @callback
    def data() -> dict[str, Any]:
        nonlocal waiting
        waiting = False
        return journal.dump()

    @callback
    def changed() -> None:
        nonlocal waiting
        if journal.long and not waiting:
            waiting = True
            store.async_delay_save(data, SAVE_DELAY)

    async def options_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
        journal.long = entry.options.get(OPTION_LONG, False)
        if not journal.long:
            await store.async_remove()
        changed()

    async def stop() -> None:
        journal.on_change = lambda: None
        if journal.long:
            await store.async_save(journal.dump())
        journals = hass.data[DOMAIN]["journals"]
        journals.pop(entry_gateway(entry), None)
        if not journals:
            logging.getLogger(_PACKAGE).removeHandler(hass.data[DOMAIN].pop("journal_handler"))

    journal.long = entry.options.get(OPTION_LONG, False)
    if journal.long and (stored := await store.async_load()):
        journal.load(stored)
    journal.on_change = changed
    entry.async_on_unload(entry.add_update_listener(options_changed))
    entry.async_on_unload(stop)


async def remove_journal(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored record of an entry that was removed."""
    await _store(hass, entry).async_remove()
