# SPDX-License-Identifier: AGPL-3.0-or-later
"""A problem flag for each device, with the faults it reports."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator
from .entity import JecodConfigEntry, JecodEntity
from .pump import DISPLAY_CODES, PumpFault
from .sealight import LightFault


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    async_add_entities([Problem(entry.runtime_data)])


class Problem(JecodEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "problem")

    @property
    def is_on(self) -> bool:
        return bool(self.data.faults)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        flags = LightFault if self.coordinator.is_light else PumpFault
        faults = [f for f in flags if f in self.data.faults]
        attrs: dict[str, Any] = {"faults": [f.name.lower() for f in faults]}
        if not self.coordinator.is_light:
            attrs["display"] = [DISPLAY_CODES[f] for f in faults if f in DISPLAY_CODES]
        return attrs
