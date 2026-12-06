# SPDX-License-Identifier: AGPL-3.0-or-later
"""On/off settings: pump power, feed pause and program; the light's clouds, moon,
acclimation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator, local_now
from .entity import JecodConfigEntry, JecodEntity
from .pump import JecodPump, Linkage
from .select import manual_linkage


@dataclass(frozen=True, kw_only=True)
class JecodSwitchDescription(SwitchEntityDescription):
    value_fn: Callable[[Any], bool]
    set_fn: Callable[[Any, bool], Awaitable[None]]


async def _power(pump: JecodPump, on: bool) -> None:
    await (pump.turn_on() if on else pump.turn_off())


async def _feed(pump: JecodPump, on: bool) -> None:
    await (pump.start_feed() if on else pump.stop_feed())


async def _program(pump: JecodPump, on: bool) -> None:
    linkage = manual_linkage(pump)
    if on:
        await pump.start_program(local_now(), master=linkage is Linkage.MASTER)
    else:
        await pump.set_manual(linkage=linkage)


PUMP_SWITCHES = (
    JecodSwitchDescription(key="power", icon="mdi:power", value_fn=lambda s: s.on, set_fn=_power),
    JecodSwitchDescription(key="feed", icon="mdi:fish", value_fn=lambda s: s.feeding, set_fn=_feed),
    JecodSwitchDescription(key="program", icon="mdi:calendar-clock", value_fn=lambda s: s.program, set_fn=_program),
)

LIGHT_SWITCHES = (
    JecodSwitchDescription(
        key="clouds",
        icon="mdi:weather-partly-cloudy",
        value_fn=lambda s: s.clouds_on,
        set_fn=lambda light, on: light.set_cloud_mode(on),
    ),
    JecodSwitchDescription(
        key="moonlight",
        icon="mdi:weather-night",
        value_fn=lambda s: s.moonlight_on,
        set_fn=lambda light, on: light.set_moonlight(on),
    ),
    JecodSwitchDescription(
        key="moon_cycle",
        icon="mdi:moon-waxing-gibbous",
        value_fn=lambda s: s.moon_cycle_on,
        set_fn=lambda light, on: light.set_moon_cycle(on),
    ),
    JecodSwitchDescription(
        key="acclimation",
        icon="mdi:sprout",
        value_fn=lambda s: s.acclimation_on,
        set_fn=lambda light, on: light.set_acclimation(on),
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    coordinator = entry.runtime_data
    descriptions = LIGHT_SWITCHES if coordinator.is_light else PUMP_SWITCHES
    async_add_entities(JecodSwitch(coordinator, d) for d in descriptions)


class JecodSwitch(JecodEntity, SwitchEntity):
    entity_description: JecodSwitchDescription

    def __init__(self, coordinator: JecodCoordinator, description: JecodSwitchDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.value_fn(self.data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._command(lambda device: self.entity_description.set_fn(device, True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command(lambda device: self.entity_description.set_fn(device, False))
