# SPDX-License-Identifier: AGPL-3.0-or-later
"""Actions for what an entity can't hold: schedules, programs, presets, clouds and the like.

Each targets one or more Jecod devices by device id; the pump actions take pumps and the
light actions lights.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import time
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
import voluptuous as vol

from .const import DOMAIN
from .coordinator import JecodCoordinator, local_now
from .device import minute_of_day
from .pump import JecodPump, Linkage, Pattern, ScheduleSlot
from .sealight import (
    CHANNELS,
    KELVIN_DEFAULT,
    KELVIN_MAX,
    KELVIN_MIN,
    MAX_PAUSE,
    POINT_CHANNELS,
    CloudPeriod,
    CoralLight,
    EasySetup,
    LightMode,
    LightPoint,
    Weather,
)

PERCENT = vol.All(vol.Coerce(int), vol.Range(min=0, max=100))
KELVIN = vol.All(vol.Coerce(int), vol.Range(min=KELVIN_MIN, max=KELVIN_MAX))
DEVICES = {vol.Required(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string])}
# the app's presets, by PRESETS index
PRESET_IDS = {"sps": 0, "lps": 1, "mixed": 2}
WEATHER = {w.name.lower(): w for w in Weather}
SLOT_MODES = [*(p.value for p in Pattern), "feed"]


def _checked[T](make: Callable[[], T]) -> T:
    """Turn the library's checks into schema errors."""
    try:
        return make()
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


def _point(d: dict[str, Any]) -> LightPoint:
    if "kelvin" in d or "power" in d:
        if any(c in d for c in POINT_CHANNELS):
            raise vol.Invalid("set a point by its channels or by colour temperature, not both")
        return _checked(
            lambda: LightPoint.colour_temperature(d["time"], d.get("kelvin", KELVIN_DEFAULT), d.get("power", 100))
        )
    return _checked(lambda: LightPoint.at(d["time"], **{c: d[c] for c in POINT_CHANNELS if c in d}))


POINT_FIELDS = {
    vol.Required("time"): cv.time,
    **{vol.Optional(c): PERCENT for c in POINT_CHANNELS},
    vol.Optional("kelvin"): KELVIN,
    vol.Optional("power"): PERCENT,
}
POINT = vol.All(vol.Schema(POINT_FIELDS), _point)


def _cloud(d: dict[str, Any]) -> CloudPeriod:
    return _checked(lambda: CloudPeriod.between(d["start"], d["end"], WEATHER[d["weather"]]))


CLOUD = vol.All(
    vol.Schema(
        {
            vol.Required("start"): cv.time,
            vol.Required("end"): cv.time,
            vol.Optional("weather", default="few_clouds"): vol.In(list(WEATHER)),
        }
    ),
    _cloud,
)


def _slot(d: dict[str, Any]) -> ScheduleSlot:
    start, end = minute_of_day(d["start"]), minute_of_day(d["end"])
    if d["mode"] == "feed":
        return _checked(lambda: ScheduleSlot.feed(start, end, d.get("feed_minutes", 1)))
    pattern = Pattern(d["mode"])
    return _checked(lambda: ScheduleSlot.wave(start, end, pattern, d.get("flow", 100), d.get("frequency", 100)))


SLOT = vol.All(
    vol.Schema(
        {
            vol.Required("start"): cv.time,
            vol.Required("end"): cv.time,
            vol.Required("mode"): vol.In(SLOT_MODES),
            vol.Optional("flow"): PERCENT,
            vol.Optional("frequency"): PERCENT,
            vol.Optional("feed_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=60)),
        }
    ),
    _slot,
)

# -- pump -------------------------------------------------------------------------------

SET_PUMP_MANUAL = vol.Schema(
    {
        **DEVICES,
        vol.Optional("mode"): vol.In([p.value for p in Pattern]),
        vol.Optional("flow"): PERCENT,
        vol.Optional("frequency"): PERCENT,
        vol.Optional("master", default=False): cv.boolean,
    }
)
SET_PUMP_SLAVE = vol.Schema({**DEVICES, vol.Optional("flow"): PERCENT})
START_PUMP_PROGRAM = vol.Schema({**DEVICES, vol.Optional("master", default=False): cv.boolean})
FEED = vol.Schema({**DEVICES, vol.Optional("minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=60))})
SET_PUMP_SCHEDULE = vol.Schema({**DEVICES, vol.Required("slots"): vol.All(cv.ensure_list, [SLOT])})

# -- light ------------------------------------------------------------------------------

SET_LIGHT_LEVELS = vol.Schema({**DEVICES, vol.Optional("all"): PERCENT, **{vol.Optional(c): PERCENT for c in CHANNELS}})
SET_LIGHT_COLOUR_TEMPERATURE = vol.Schema({**DEVICES, vol.Optional("kelvin"): KELVIN, vol.Optional("power"): PERCENT})
PAUSE_LIGHT = vol.Schema(
    {**DEVICES, vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_PAUSE))}
)
SET_LIGHT_EASY_SETUP = vol.Schema(
    {
        **DEVICES,
        vol.Optional("sunrise"): cv.time,
        vol.Optional("sunset"): cv.time,
        vol.Optional("ramp"): vol.All(vol.Coerce(int), vol.Range(min=0, max=12 * 60)),
        **{vol.Optional(c): PERCENT for c in CHANNELS},
    }
)
SET_LIGHT_PROGRAM = vol.Schema(
    {**DEVICES, vol.Required("points"): vol.All(cv.ensure_list, [POINT]), vol.Optional("run", default=True): cv.boolean}
)
ADD_LIGHT_POINT = vol.All(
    vol.Schema({**DEVICES, **POINT_FIELDS, vol.Optional("run", default=True): cv.boolean}),
    lambda d: {**d, "point": _point(d)},
)
REMOVE_LIGHT_POINT = vol.Schema(
    {**DEVICES, vol.Required("time"): cv.time, vol.Optional("run", default=True): cv.boolean}
)
APPLY_LIGHT_PRESET = vol.Schema(
    {**DEVICES, vol.Required("preset"): vol.In(list(PRESET_IDS)), **{vol.Optional(c): PERCENT for c in CHANNELS}}
)
SET_LIGHT_CLOUDS = vol.Schema(
    {**DEVICES, vol.Required("periods"): vol.All(cv.ensure_list, [CLOUD]), vol.Optional("enabled"): cv.boolean}
)
PREVIEW_LIGHT = vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string, vol.Required("time"): cv.time})


def _channels(data: dict[str, Any]) -> dict[str, int]:
    return {c: data[c] for c in CHANNELS if c in data}


def coordinators(hass: HomeAssistant, device_ids: list[str], *, light: bool) -> list[JecodCoordinator]:
    """The coordinators of the devices named, which must all be lights (or all pumps)."""
    devices = dr.async_get(hass)
    found = []
    for device_id in device_ids:
        device = devices.async_get(device_id)
        if device is None:
            raise ServiceValidationError(f"Unknown device {device_id}")
        entry = hass.config_entries.async_get_entry(device.config_entry_id) if device.config_entry_id else None
        loaded = entry is not None and entry.domain == DOMAIN and entry.state is ConfigEntryState.LOADED
        coordinator = entry.runtime_data if loaded else None
        if coordinator is None:
            raise ServiceValidationError(f"{device.name} isn't a Jecod device that's loaded")
        if coordinator.is_light != light:
            raise ServiceValidationError(f"{device.name} isn't a {'light' if light else 'pump'}")
        found.append(coordinator)
    return found


def async_setup_services(hass: HomeAssistant) -> None:
    def register(name: str, schema: vol.Schema, *, light: bool, action: Callable[[dict], Callable[[Any], Awaitable]]):
        async def handle(call: ServiceCall) -> None:
            run = action(call.data)
            targets = coordinators(hass, call.data[ATTR_DEVICE_ID], light=light)
            await asyncio.gather(*(c.async_command(run) for c in targets))

        hass.services.async_register(DOMAIN, name, handle, schema)

    # -- pump ---------------------------------------------------------------------------

    def pump_manual(d: dict) -> Callable[[JecodPump], Awaitable]:
        pattern = Pattern(d["mode"]) if "mode" in d else None
        linkage = Linkage.MASTER if d["master"] else Linkage.INDEPENDENT
        return lambda pump: pump.set_manual(pattern, flow=d.get("flow"), frequency=d.get("frequency"), linkage=linkage)

    register("set_pump_manual", SET_PUMP_MANUAL, light=False, action=pump_manual)
    register("set_pump_slave", SET_PUMP_SLAVE, light=False, action=lambda d: lambda p: p.set_slave(d.get("flow")))
    register(
        "start_pump_program",
        START_PUMP_PROGRAM,
        light=False,
        action=lambda d: lambda p: p.start_program(local_now(), master=d["master"]),
    )
    register("feed_pump", FEED, light=False, action=lambda d: lambda p: p.start_feed(d.get("minutes")))
    register(
        "set_pump_schedule",
        SET_PUMP_SCHEDULE,
        light=False,
        action=lambda d: lambda p: p.set_schedule(d["slots"], local_now()),
    )

    # -- light --------------------------------------------------------------------------

    def light_levels(d: dict) -> Callable[[CoralLight], Awaitable]:
        levels = dict.fromkeys(POINT_CHANNELS, d["all"]) if "all" in d else {}
        levels.update(_channels(d))
        return lambda light: light.set_manual(**levels)

    def light_easy_setup(d: dict) -> Callable[[CoralLight], Awaitable]:
        async def run(light: CoralLight) -> None:
            current = light.state.easy_setup or EasySetup()
            levels = {**current.channels, **_channels(d)}
            sunrise = minute_of_day(d["sunrise"]) if "sunrise" in d else current.sunrise
            sunset = minute_of_day(d["sunset"]) if "sunset" in d else current.sunset
            ramp = d.get("ramp", current.ramp)
            await light.set_easy_setup(EasySetup.make(sunrise, sunset, ramp, **levels))

        return run

    def light_preset(d: dict) -> Callable[[CoralLight], Awaitable]:
        return lambda light: light.apply_preset(PRESET_IDS[d["preset"]], _channels(d) or None)

    register("set_light_levels", SET_LIGHT_LEVELS, light=True, action=light_levels)
    register(
        "set_light_colour_temperature",
        SET_LIGHT_COLOUR_TEMPERATURE,
        light=True,
        action=lambda d: lambda light: light.set_manual_colour_temperature(d.get("kelvin"), d.get("power")),
    )
    register("pause_light", PAUSE_LIGHT, light=True, action=lambda d: lambda light: light.pause(d["minutes"]))
    register("set_light_easy_setup", SET_LIGHT_EASY_SETUP, light=True, action=light_easy_setup)
    register(
        "set_light_program",
        SET_LIGHT_PROGRAM,
        light=True,
        action=lambda d: lambda light: light.set_program(d["points"], run=d["run"]),
    )
    register(
        "add_light_point",
        ADD_LIGHT_POINT,
        light=True,
        action=lambda d: lambda light: light.add_point(d["point"], run=d["run"]),
    )
    register(
        "remove_light_point",
        REMOVE_LIGHT_POINT,
        light=True,
        action=lambda d: lambda light: light.remove_point(d["time"], run=d["run"]),
    )
    register("apply_light_preset", APPLY_LIGHT_PRESET, light=True, action=light_preset)
    register(
        "set_light_clouds",
        SET_LIGHT_CLOUDS,
        light=True,
        action=lambda d: lambda light: light.set_clouds(d["periods"], enabled=d.get("enabled")),
    )

    async def preview(call: ServiceCall) -> ServiceResponse:
        (coordinator,) = coordinators(hass, [call.data[ATTR_DEVICE_ID]], light=True)
        when: time = call.data["time"]

        async def ask(light: CoralLight) -> tuple[dict[str, int], str]:
            source = "light" if light.state.mode is LightMode.SCHEDULE else "computed"
            return await light.scheduled_brightness(when), source

        levels, source = await coordinator.async_command(ask)
        return {"time": f"{when.hour:02d}:{when.minute:02d}", "levels": levels, "source": source}

    hass.services.async_register(
        DOMAIN, "preview_light_program", preview, PREVIEW_LIGHT, supports_response=SupportsResponse.ONLY
    )
