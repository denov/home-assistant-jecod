# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only state: what the pump is doing and its flow; the light's mode and program; faults."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator
from .device import MIDNIGHT, hhmm
from .entity import JecodConfigEntry, JecodEntity
from .pump import DISPLAY_CODES, Activity, PumpFault, PumpState, ScheduleSlot
from .sealight import ControlType, LightFault, LightPoint, LightState


def pump_fault(state: PumpState) -> str:
    """`ok`, the display code the controller shows (Er01, Er04), or the fault's name."""
    if not state.faults:
        return "ok"
    for fault in PumpFault:
        if fault in state.faults:
            return DISPLAY_CODES.get(fault, fault.name.lower()).lower()
    return "unknown"


def light_fault(state: LightState) -> str:
    if not state.faults:
        return "ok"
    return next(f.name.lower() for f in LightFault if f in state.faults)


def point_dict(point: LightPoint) -> dict[str, Any]:
    """A program point as the set_light_program action takes it."""
    if point.control is ControlType.COLOUR_TEMPERATURE:
        return {"time": point.time, "kelvin": point.kelvin, "power": point.power}
    return {"time": point.time, **point.channels}


def slot_dict(slot: ScheduleSlot) -> dict[str, Any]:
    """A pump schedule slot as the set_pump_schedule action takes it."""
    times = {"start": hhmm(slot.start), "end": hhmm(slot.end % MIDNIGHT)}
    if slot.pattern is None:
        return {**times, "mode": "feed", "feed_minutes": slot.flow}
    return {**times, "mode": slot.pattern.value, "flow": slot.flow, "frequency": slot.frequency}


def program_attributes(state: LightState) -> dict[str, Any]:
    easy = state.easy_setup
    return {
        "points": [point_dict(p) for p in state.points],
        "sunrise": hhmm(easy.sunrise) if easy else None,
        "sunset": hhmm(easy.sunset) if easy else None,
        "ramp_minutes": easy.ramp if easy else None,
        "daytime_levels": easy.channels if easy else None,
        "clouds": [
            {"start": hhmm(c.start), "end": hhmm(c.end), "weather": c.weather.name.lower()} for c in state.cloud_periods
        ],
    }


@dataclass(frozen=True, kw_only=True)
class JecodSensorDescription(SensorEntityDescription):
    value_fn: Callable[[Any], Any]
    attrs_fn: Callable[[Any], dict[str, Any]] | None = None


PUMP_FAULT_OPTIONS = ["ok", *sorted({DISPLAY_CODES.get(f, f.name).lower() for f in PumpFault}), "unknown"]

PUMP_SENSORS = (
    JecodSensorDescription(
        key="activity",
        icon="mdi:pump",
        device_class=SensorDeviceClass.ENUM,
        options=[a.value for a in Activity],
        value_fn=lambda s: s.activity.value,
    ),
    JecodSensorDescription(
        key="current_flow",
        icon="mdi:waves-arrow-right",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.current_flow if s.on else 0,
    ),
    JecodSensorDescription(
        key="fault",
        icon="mdi:alert-circle-outline",
        device_class=SensorDeviceClass.ENUM,
        options=PUMP_FAULT_OPTIONS,
        value_fn=pump_fault,
    ),
    JecodSensorDescription(
        key="schedule",
        icon="mdi:calendar-clock",
        value_fn=lambda s: len(s.slots),
        attrs_fn=lambda s: {"slots": [slot_dict(x) for x in sorted(s.slots, key=lambda x: x.start)]},
    ),
)

LIGHT_SENSORS = (
    JecodSensorDescription(
        key="program",
        icon="mdi:chart-bell-curve",
        value_fn=lambda s: len(s.points),
        attrs_fn=program_attributes,
    ),
    JecodSensorDescription(
        key="light_fault",
        icon="mdi:alert-circle-outline",
        device_class=SensorDeviceClass.ENUM,
        options=["ok", *(f.name.lower() for f in LightFault)],
        value_fn=light_fault,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    coordinator = entry.runtime_data
    descriptions = LIGHT_SENSORS if coordinator.is_light else PUMP_SENSORS
    async_add_entities(JecodSensor(coordinator, d) for d in descriptions)


class JecodSensor(JecodEntity, SensorEntity):
    entity_description: JecodSensorDescription

    def __init__(self, coordinator: JecodCoordinator, description: JecodSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.data) if fn else None
