"""The file behind "Download diagnostics": what a problem report needs.

It is meant for a public issue, so nothing in it may identify the owner or the
gateway. See journal.py for the record, and api/debug_log.py for what is hidden.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import DEFAULT_PREFIX, DOMAIN, entry_gateway, entry_prefix
from .journal import Journal


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the settings, the states and the record of an entry."""
    data = hass.data.get(DOMAIN, {})
    gateway = entry_gateway(entry)
    client = data.get(f"client_{gateway}")
    journal: Journal | None = data.get("journals", {}).get(gateway)
    return {
        "connection_type": entry.data.get("connection_type", "cloud"),
        "model": entry.data.get("model"),
        "firmware": entry.data.get("firmware"),
        "own_prefix": entry_prefix(entry) != DEFAULT_PREFIX,
        "options": dict(entry.options),
        "newer_circuit_command": getattr(client, "_newer_circuits", None),
        "states": _states(hass, entry),
        "record": journal.dump() if journal else None,
    }


def _states(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Return the state of each entity, by what it is and not by its name.

    Entity IDs can hold the prefix and the circuit names, which the owner chose.
    """
    ids = [i for i in (entry.data.get("serial"), entry.data.get("gateway_id")) if i]
    states = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        name = entity.unique_id
        for owner in ids:
            name = name.removeprefix(owner)
        state = hass.states.get(entity.entity_id)
        states[name.lstrip("_")] = state.state if state else "disabled"
    return dict(sorted(states.items()))
