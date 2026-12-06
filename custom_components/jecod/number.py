# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sliders: pump flow and frequency; the light's channels, colour temperature and settings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DEFAULT_PAUSE_MINUTES
from .coordinator import JecodCoordinator
from .entity import JecodConfigEntry, JecodEntity
from .sealight import ACCLIMATION_DAYS, CHANNELS, KELVIN_MAX, KELVIN_MIN, MAX_PAUSE


@dataclass(frozen=True, kw_only=True)
class JecodNumberDescription(NumberEntityDescription):
    value_fn: Callable[[Any], float | None]
    set_fn: Callable[[Any, int], Awaitable[None]]


def _percent(key: str, value_fn, set_fn, **kw) -> JecodNumberDescription:
    return JecodNumberDescription(
        key=key,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        value_fn=value_fn,
        set_fn=set_fn,
        **kw,
    )


PUMP_NUMBERS = (
    _percent("flow", lambda s: s.flow, lambda p, v: p.set_flow(v), icon="mdi:waves"),
    _percent("frequency", lambda s: s.frequency, lambda p, v: p.set_frequency(v), icon="mdi:sine-wave"),
    JecodNumberDescription(
        key="feed_minutes",
        native_min_value=1,
        native_max_value=60,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:fish",
        value_fn=lambda s: s.feed_minutes,
        set_fn=lambda p, v: p.set_feed_minutes(v),
    ),
)


def _channel(name: str) -> JecodNumberDescription:
    # set_manual both switches to manual and sets the level, in one write
    return _percent(
        f"channel_{name}",
        lambda s, n=name: s.channels[n],
        lambda light, v, n=name: light.set_manual(**{n: v}),
        icon="mdi:moon-waning-crescent" if name == "moonlight" else "mdi:led-on",
    )


LIGHT_NUMBERS = (
    *(_channel(name) for name in CHANNELS),
    JecodNumberDescription(
        key="colour_temperature",
        native_min_value=KELVIN_MIN,
        native_max_value=KELVIN_MAX,
        native_step=100,
        native_unit_of_measurement=UnitOfTemperature.KELVIN,
        mode=NumberMode.SLIDER,
        icon="mdi:thermometer",
        value_fn=lambda s: s.kelvin if KELVIN_MIN <= s.kelvin <= KELVIN_MAX else None,
        set_fn=lambda light, v: light.set_manual_colour_temperature(kelvin=v),
    ),
    _percent(
        "colour_power",
        lambda s: s.power,
        lambda light, v: light.set_manual_colour_temperature(power=v),
        icon="mdi:brightness-percent",
    ),
    _percent(
        "moonlight_level",
        lambda s: s.moonlight_level,
        lambda light, v: light.set_moonlight(level=v),
        entity_category=EntityCategory.CONFIG,
        icon="mdi:weather-night",
    ),
    _percent(
        "moon_cycle_start",
        lambda s: s.moon_cycle_start,
        lambda light, v: light.set_moon_cycle(start_brightness=v),
        entity_category=EntityCategory.CONFIG,
        icon="mdi:moon-waxing-crescent",
    ),
    JecodNumberDescription(
        key="acclimation_days",
        native_min_value=ACCLIMATION_DAYS[0],
        native_max_value=ACCLIMATION_DAYS[1],
        native_step=1,
        native_unit_of_measurement=UnitOfTime.DAYS,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        icon="mdi:calendar-range",
        value_fn=lambda s: s.acclimation_days,
        set_fn=lambda light, v: light.set_acclimation(days=v),
    ),
    _percent(
        "acclimation_start",
        lambda s: s.acclimation_start,
        lambda light, v: light.set_acclimation(start_brightness=v),
        entity_category=EntityCategory.CONFIG,
        icon="mdi:brightness-4",
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    coordinator = entry.runtime_data
    if coordinator.is_light:
        entities: list[NumberEntity] = [JecodNumber(coordinator, d) for d in LIGHT_NUMBERS]
        entities.append(PauseDuration(coordinator))
    else:
        entities = [JecodNumber(coordinator, d) for d in PUMP_NUMBERS]
    async_add_entities(entities)


class JecodNumber(JecodEntity, NumberEntity):
    entity_description: JecodNumberDescription

    def __init__(self, coordinator: JecodCoordinator, description: JecodNumberDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        return self.entity_description.value_fn(self.data)

    async def async_set_native_value(self, value: float) -> None:
        await self._command(lambda device: self.entity_description.set_fn(device, round(value)))


class PauseDuration(JecodEntity, RestoreNumber):
    """How long the Pause button (and choosing "paused" as the mode) pauses the light."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-outline"
    _attr_native_min_value = 1
    _attr_native_max_value = MAX_PAUSE
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "pause_duration")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.coordinator.pause_minutes = int(min(max(last.native_value, 1), MAX_PAUSE))

    @property
    def native_value(self) -> float:
        return self.coordinator.pause_minutes or DEFAULT_PAUSE_MINUTES

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.pause_minutes = round(value)
        self.async_write_ha_state()
