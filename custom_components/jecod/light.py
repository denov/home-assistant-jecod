# SPDX-License-Identifier: AGPL-3.0-or-later
"""The coral light as a Home Assistant light: on/off, and brightness that keeps the colour mix."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator
from .entity import JecodConfigEntry, JecodEntity
from .sealight import CHANNELS, POINT_CHANNELS, CoralLight


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    if entry.runtime_data.is_light:
        async_add_entities([CoralLightEntity(entry.runtime_data)])


def scaled(channels: dict[str, int], percent: int) -> dict[str, int]:
    """The colour channels with the brightest at `percent` and the rest in proportion (moonlight
    left alone). All off: every colour channel at `percent`."""
    top = max(channels[c] for c in POINT_CHANNELS)
    if top == 0:
        return dict.fromkeys(POINT_CHANNELS, percent)
    return {c: min(100, round(channels[c] * percent / top)) for c in POINT_CHANNELS}


class CoralLightEntity(JecodEntity, LightEntity):
    """Brightness is the brightest colour channel; moonlight doesn't count, as setting the
    brightness leaves it alone. Setting it switches to manual mode with the current mix scaled;
    while the schedule runs, the current mix is the schedule's."""

    _attr_name = None
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    # the channels have number entities of their own, which history records already
    _unrecorded_attributes = frozenset(CHANNELS)

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, None)

    @property
    def is_on(self) -> bool:
        return self.data.on

    @property
    def brightness(self) -> int:
        return round(self.data.brightness * 255 / 100)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"mode": str(self.data.mode), **self.data.channels}

    async def async_turn_on(self, **kwargs: Any) -> None:
        percent = None
        if (value := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            percent = max(1, round(value * 100 / 255))

        async def action(light: CoralLight) -> None:
            if not light.state.on:
                await light.turn_on()
            if percent is not None:
                await light.set_manual(**scaled(light.state.channels, percent))

        await self._command(action)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._command(CoralLight.turn_off)
