# SPDX-License-Identifier: AGPL-3.0-or-later
"""The base of every Jecod entity: one device per config entry."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import JecodCoordinator

type JecodConfigEntry = ConfigEntry[JecodCoordinator]


class JecodEntity(CoordinatorEntity[JecodCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: JecodCoordinator, key: str | None) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.unique_id}_{key or 'main'}"
        if key is not None:
            self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model=coordinator.schema.name,
            model_id=coordinator.product_key,
        )

    @property
    def data(self) -> Any:
        """The device's state (`PumpState` or `LightState`) as last read or reported."""
        return self.coordinator.data

    async def _command(self, action) -> Any:
        return await self.coordinator.async_command(action)
