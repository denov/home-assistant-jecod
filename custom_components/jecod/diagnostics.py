# SPDX-License-Identifier: AGPL-3.0-or-later
"""Diagnostics: the device's decoded state and raw status, for bug reports."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from homeassistant.core import HomeAssistant

from .entity import JecodConfigEntry


def _plain(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, Enum):
        return value.name.lower() if value.name else int(value.value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if is_dataclass(value):
        return _plain(asdict(value))
    return value


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: JecodConfigEntry) -> dict[str, Any]:
    coordinator = entry.runtime_data
    state = coordinator.data
    device = coordinator.device
    status = device.client.last_status if device is not None else None
    decoded = {k: v for k, v in asdict(state).items() if k != "raw"} if state is not None else None
    return {
        "product_key": coordinator.product_key,
        "model": coordinator.schema.name,
        "connected": device is not None,
        "stay_connected": coordinator.stay_connected,
        "last_update_success": coordinator.last_update_success,
        "state": _plain(decoded),
        "data_points": _plain(state.raw) if state is not None else None,
        "status": status.hex() if status else None,
    }
