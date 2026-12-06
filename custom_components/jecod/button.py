# SPDX-License-Identifier: AGPL-3.0-or-later
"""Buttons: set the device's clock now; pause and resume the light; play and stop its light show."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator
from .entity import JecodConfigEntry, JecodEntity
from .sealight import CoralLight


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    coordinator = entry.runtime_data
    entities: list[ButtonEntity] = [SyncClock(coordinator)]
    if coordinator.is_light:
        entities += [Pause(coordinator), Resume(coordinator), PlayShow(coordinator), StopShow(coordinator)]
    async_add_entities(entities)


class SyncClock(JecodEntity, ButtonEntity):
    """The device runs its schedule by its own clock; this sets it to Home Assistant's time.
    (It's also set when the integration starts, and every few hours.)"""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "sync_clock")

    async def async_press(self) -> None:
        await self.coordinator.async_sync_clock()


class Pause(JecodEntity, ButtonEntity):
    """Pause the light for its Pause duration (feeding, maintenance)."""

    _attr_icon = "mdi:pause-circle-outline"

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "pause")

    async def async_press(self) -> None:
        minutes = self.coordinator.pause_minutes
        await self._command(lambda light: CoralLight.pause(light, minutes))


class Resume(JecodEntity, ButtonEntity):
    """End a pause now; the light goes back to the mode it had."""

    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "resume")

    async def async_press(self) -> None:
        await self._command(CoralLight.resume)


class PlayShow(JecodEntity, ButtonEntity):
    """The app's light show: the program over a whole day in about 3 minutes. It only runs
    while the schedule does."""

    _attr_icon = "mdi:play-box-outline"

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "play_show")

    async def async_press(self) -> None:
        await self._command(CoralLight.play_show)


class StopShow(JecodEntity, ButtonEntity):
    """End a light show early."""

    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "stop_show")

    async def async_press(self) -> None:
        await self._command(CoralLight.stop_show)
