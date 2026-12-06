# SPDX-License-Identifier: AGPL-3.0-or-later
"""Jecod multi-channel marine LED ("coral light"; the app's `seaLight.multi` template).

Nine channels (blue, sapphire blue, purple, UV, cool white, red, green, warm white and a
moonlight channel), set one by one or as a colour temperature and power. Three modes, as on
the app's mode bar: manual, schedule ("auto") and a timed pause. The schedule is the "easy
setup" (sunrise, sunset, ramp time and daytime levels), from which the light builds its
program, plus up to 24 program points in all. On top of that: up to 12 cloud periods,
moonlight and a 28-day moon cycle, an acclimation period for new tanks, a light show, and the
light's clock.

How the firmware behaves (found on the real light; the app doesn't say):

- Modes: `Manu_onoff`, `Time_onoff` (schedule) and `Pause_timer_onoff` are reported by the
  light and set by writing them. A pause runs while `Pause_timer` (minutes) is above 0, even if
  only the minutes were written, and while it runs the light ignores mode writes. Writing
  `Pause_timer = 0` ends it, and the light goes back to the mode it had. So every mode change
  here also writes `Pause_timer = 0`; the app's own "Run" buttons don't, and leave the light
  paused until the time is up.
- Leaving the schedule for manual keeps the levels the schedule had at that moment, so
  `set_manual()` can send the levels in the same write.
- The program (`AutoTime_NN`) only accepts writes while the schedule runs. Writing the easy
  setup makes the light rebuild the program from it (four points: the sunrise ramp start and
  end, the sunset ramp start and end), dropping any others. When the schedule starts, the light
  copies the program to `Cur_Sched_Time_NN`.
- The light computes each point's colour temperature and power itself.
- The light reports the clock as it was last set; it doesn't tick in the reports.

No Home Assistant or Bluetooth imports.
"""

from __future__ import annotations

import asyncio
from collections.abc import KeysView, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import IntEnum, IntFlag, StrEnum
from typing import Any

from .client import GizwitsClient
from .datapoints import Schema
from .device import MIDNIGHT, GizwitsDevice, decode_clock, hhmm, minute_of_day
from .products import LIGHT_CLOUDS, LIGHT_POINTS

# Channel name -> data point. Schedule points and the easy setup keep their own byte orders.
CHANNELS: dict[str, str] = {
    "blue": "Color_blue",
    "sapphire_blue": "Color_sapphire_blue",
    "purple": "Color_purple",
    "uv": "Color_UV",
    "cool_white": "Color_cool_white",
    "red": "Color_red",
    "green": "Color_green",
    "warm_white": "Color_warm_white",
    "moonlight": "Color_moonlight",
}
POINT_CHANNELS = tuple(c for c in CHANNELS if c != "moonlight")  # a schedule point has no moonlight
KELVIN_MIN, KELVIN_MAX, KELVIN_DEFAULT = 8000, 23000, 8000
MAX_PAUSE = 120  # minutes
ACCLIMATION_DAYS = (2, 30)  # the app's range
EMPTY_POINT = b"\xee" * 14
EMPTY_CLOUD = b"\xee" * 5
# The light answers a brightness query in a report about 2.5 s later; the report right after
# the query still carries the previous answer. An answer that doesn't change is taken after
# QUERY_SETTLE.
QUERY_TIMEOUT = 8.0
QUERY_SETTLE = 3.5
QUERY_POLL = 0.5
# After storing the program the light acks writes late (or drops them) for a moment.
PROGRAM_SETTLE = 2.0


def _check_level(name: str, value: int, low: int = 0, top: int = 100) -> int:
    value = int(value)
    if not low <= value <= top:
        raise ValueError(f"{name} is {low}-{top}, not {value}")
    return value


def _levels(names: Sequence[str], levels: Mapping[str, int]) -> tuple[int, ...]:
    unknown = set(levels) - set(names)
    if unknown:
        raise ValueError(f"unknown channels {sorted(unknown)}; one of {', '.join(names)}")
    return tuple(_check_level(c, levels.get(c, 0)) for c in names)


class ControlType(IntEnum):
    """How a schedule point sets the light (last byte of the point)."""

    SUNRISE = 0  # the start of the easy setup's sunrise ramp, made by the light
    CHANNELS = 1  # the channel levels
    COLOUR_TEMPERATURE = 2  # the colour temperature and power


class Weather(IntEnum):
    FEW_CLOUDS = 1  # 少云
    CLOUDY = 2  # 多云
    OVERCAST = 3  # 阴天


@dataclass(frozen=True, slots=True)
class LightPoint:
    """One program point (14 bytes); the light ramps between points.

    `[hour, minute, blue, sapphire, purple, UV, cool white, red, green, warm white,
    power, kelvin (u16 BE), control type]`, as the app's encoder writes it. For a channel
    point the light fills in power and kelvin itself.
    """

    minute: int  # minutes after midnight
    levels: tuple[int, ...] = (0,) * len(POINT_CHANNELS)  # POINT_CHANNELS order, 0-100
    power: int = 0  # colour-temperature power, 0-100
    kelvin: int = KELVIN_DEFAULT
    control: ControlType = ControlType.CHANNELS

    def __post_init__(self) -> None:
        """Only that it fits the 14 bytes: the light works power and kelvin out itself, and a
        point it reports is taken as it is. `at()` and `colour_temperature()` check the app's
        ranges on what is sent."""
        if not 0 <= self.minute < MIDNIGHT:
            raise ValueError(f"point time out of range: {self.minute}")
        if len(self.levels) != len(POINT_CHANNELS):
            raise ValueError(f"a point has {len(POINT_CHANNELS)} channel levels")
        for name, level in (*zip(POINT_CHANNELS, self.levels, strict=True), ("power", self.power)):
            _check_level(name, level, 0, 0xFF)
        _check_level("kelvin", self.kelvin, 0, 0xFFFF)

    @classmethod
    def at(cls, when: time | int, **levels: int) -> LightPoint:
        """A channel point, e.g. `LightPoint.at(time(12), blue=80, uv=40)`; unset channels are 0."""
        return cls(minute_of_day(when), _levels(POINT_CHANNELS, levels))

    @classmethod
    def colour_temperature(cls, when: time | int, kelvin: int, power: int) -> LightPoint:
        _check_level("kelvin", kelvin, KELVIN_MIN, KELVIN_MAX)
        _check_level("power", power)
        return cls(minute_of_day(when), power=power, kelvin=kelvin, control=ControlType.COLOUR_TEMPERATURE)

    @property
    def time(self) -> str:
        return hhmm(self.minute)

    @property
    def channels(self) -> dict[str, int]:
        return dict(zip(POINT_CHANNELS, self.levels, strict=True))

    def to_bytes(self) -> bytes:
        kelvin = min(KELVIN_MAX, max(KELVIN_MIN, int(self.kelvin) or KELVIN_DEFAULT))  # as the app clamps
        h, m = divmod(self.minute, 60)
        return bytes((h, m, *self.levels, self.power, kelvin >> 8, kelvin & 0xFF, self.control))

    @classmethod
    def from_bytes(cls, data: bytes) -> LightPoint | None:
        """None for an empty slot (all 0xEE) or one that doesn't decode."""
        if len(data) != 14 or data == EMPTY_POINT:
            return None
        try:
            control = ControlType(data[13])
            return cls(data[0] * 60 + data[1], tuple(data[2:10]), data[10], data[11] << 8 | data[12], control)
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class CloudPeriod:
    """One cloud period (`ColorCloudTimeNN`, 5 bytes): `[start h, start m, end h, end m, weather]`."""

    start: int  # minutes after midnight
    end: int
    weather: Weather = Weather.FEW_CLOUDS

    def __post_init__(self) -> None:
        if not 0 <= self.start < MIDNIGHT or not 0 < self.end <= MIDNIGHT or self.start == self.end:
            raise ValueError(f"bad cloud period {self.start}-{self.end}")

    @classmethod
    def between(cls, start: time | int, end: time | int, weather: Weather = Weather.FEW_CLOUDS) -> CloudPeriod:
        return cls(minute_of_day(start), minute_of_day(end) or MIDNIGHT, Weather(weather))

    def to_bytes(self) -> bytes:
        return bytes((*divmod(self.start, 60), *divmod(self.end % MIDNIGHT, 60), self.weather))

    @classmethod
    def from_bytes(cls, data: bytes) -> CloudPeriod | None:
        if len(data) != 5 or data == EMPTY_CLOUD:
            return None
        try:
            end = data[2] * 60 + data[3]
            return cls(data[0] * 60 + data[1], end or MIDNIGHT, Weather(data[4]))
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class EasySetup:
    """The app's quick schedule (`Easy_Setup`, 15 bytes): sunrise, sunset, the ramp time at
    each end, and the daytime level of each channel (moonlight is the night level).

    `[sunrise h, m, sunset h, m, ramp h, m, blue, sapphire, purple, UV, cool white, red,
    green, warm white, moonlight]`. As in the app, the ramp can be at most half the day.
    """

    sunrise: int = 6 * 60
    sunset: int = 18 * 60
    ramp: int = 3 * 60  # minutes
    levels: tuple[int, ...] = (0,) * len(CHANNELS)  # CHANNELS order, 0-100

    def __post_init__(self) -> None:
        if not 0 <= self.sunrise < self.sunset < MIDNIGHT:
            raise ValueError(f"sunrise {self.sunrise} must come before sunset {self.sunset} on the same day")
        if not 0 <= self.ramp * 2 <= self.sunset - self.sunrise:
            raise ValueError("the ramp time must be at most half of sunrise to sunset")
        if len(self.levels) != len(CHANNELS):
            raise ValueError(f"the easy setup has {len(CHANNELS)} channel levels")
        for name, level in zip(CHANNELS, self.levels, strict=True):
            _check_level(name, level)

    @classmethod
    def make(cls, sunrise: time | int, sunset: time | int, ramp: int = 180, **levels: int) -> EasySetup:
        return cls(minute_of_day(sunrise), minute_of_day(sunset), int(ramp), _levels(tuple(CHANNELS), levels))

    @property
    def channels(self) -> dict[str, int]:
        return dict(zip(CHANNELS, self.levels, strict=True))

    def program(self) -> list[LightPoint]:
        """The program the light builds from this easy setup: the sunrise point, the day levels
        at sunrise + ramp and at sunset - ramp, and 0 at sunset (moonlight isn't in a point).
        With no ramp (not seen on the light) that's the day levels from sunrise to sunset."""
        day = self.levels[: len(POINT_CHANNELS)]
        points = (
            LightPoint(self.sunrise, control=ControlType.SUNRISE),
            LightPoint(self.sunset),
            LightPoint(self.sunrise + self.ramp, day),  # these two win where the times coincide
            LightPoint(self.sunset - self.ramp, day),
        )
        return sorted({p.minute: p for p in points}.values(), key=lambda p: p.minute)

    def to_bytes(self) -> bytes:
        return bytes((*divmod(self.sunrise, 60), *divmod(self.sunset, 60), *divmod(self.ramp, 60), *self.levels))

    @classmethod
    def from_bytes(cls, data: bytes) -> EasySetup | None:
        if len(data) != 15 or data == b"\xee" * 15:
            return None
        try:
            return cls(data[0] * 60 + data[1], data[2] * 60 + data[3], data[4] * 60 + data[5], tuple(data[6:15]))
        except ValueError:
            return None


class LightMode(StrEnum):
    """The app's mode bar."""

    MANUAL = "manual"  # the channel levels as set
    SCHEDULE = "schedule"  # the program ("auto")
    PAUSED = "paused"  # a timed pause (feeding, maintenance)
    NONE = "none"  # none of the above (e.g. a pause started by writing only its minutes)


class LightFault(IntFlag):
    OVER_TEMPERATURE = 1 << 0  # alert
    OVER_CURRENT = 1 << 1  # alert
    FAN = 1 << 2  # fault
    UART = 1 << 3  # fault: the WiFi/BLE module lost its serial link to the driver board


_FAULTS = (
    ("OverTemp", LightFault.OVER_TEMPERATURE),
    ("OverCurrent", LightFault.OVER_CURRENT),
    ("Fault_Fan", LightFault.FAN),
    ("Fault_UART", LightFault.UART),
)


def _slots(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{n:02d}" for n in range(count)]


PROGRAM = _slots("AutoTime_", LIGHT_POINTS)
SNAPSHOT = _slots("Cur_Sched_Time_", LIGHT_POINTS)
CLOUDS = _slots("ColorCloudTime", LIGHT_CLOUDS)
# Writes that make the light store its program (the easy setup rebuilds it).
_STORED = frozenset((*PROGRAM, *SNAPSHOT, "Easy_Setup"))


@dataclass(frozen=True, slots=True)
class LightState:
    on: bool
    mode: LightMode
    channels: dict[str, int]  # 0-100, CHANNELS order; while the schedule runs, its current output
    power: int  # colour-temperature power the light works out for the current mix
    kelvin: int  # colour temperature the light works out for the current mix
    pause_minutes: int  # the length of the current or last pause
    program: list[LightPoint | None]  # AutoTime_00..23 by slot
    snapshot: list[LightPoint | None]  # Cur_Sched_Time_00..23: the program when the schedule last started
    easy_setup: EasySetup | None
    clouds_on: bool
    clouds: list[CloudPeriod | None]
    acclimation_on: bool
    acclimation_days: int
    acclimation_start: int  # starting brightness, %
    moon_cycle_on: bool
    moon_cycle_start: int  # starting brightness, %
    moonlight_on: bool
    moonlight_level: int  # %
    show: bool  # the light show's flag; the light leaves it on after a show
    preset: int  # Exec_Prog_Cmd: index of the last preset applied
    reset_flag: bool  # Reset_set; the app never writes it and the light keeps what it's given
    clock: datetime | None  # as last set (the light doesn't update it in reports)
    brightness_query_time: int | None  # minutes; set_brightness_time
    scheduled_brightness: dict[str, int]  # get_scheduled_brightness, CHANNELS order
    faults: LightFault
    raw: dict[str, Any] = field(repr=False)

    @classmethod
    def from_status(cls, schema: Schema, status: bytes) -> LightState:
        d = schema.decode(status)
        if d["Pause_timer_onoff"]:
            mode = LightMode.PAUSED
        elif d["Time_onoff"]:
            mode = LightMode.SCHEDULE
        elif d["Manu_onoff"]:
            mode = LightMode.MANUAL
        else:
            mode = LightMode.NONE
        faults = LightFault(0)
        for name, flag in _FAULTS:
            if d[name]:
                faults |= flag
        bt = d["set_brightness_time"]
        sched = d["get_scheduled_brightness"]
        channels = {c: d[p] for c, p in CHANNELS.items()}
        if mode is LightMode.SCHEDULE:
            # While the schedule runs the light reports blue in the sapphire byte and sapphire in
            # the blue byte; the LEDs themselves follow the program (checked by eye, 2026-12-05).
            channels["blue"], channels["sapphire_blue"] = channels["sapphire_blue"], channels["blue"]
        return cls(
            on=d["Switch"],
            mode=mode,
            channels=channels,
            power=d["Colour_Temp_Power"],
            kelvin=d["Colour_Kelvin"],
            pause_minutes=d["Pause_timer"],
            program=[LightPoint.from_bytes(d[n]) for n in PROGRAM],
            snapshot=[LightPoint.from_bytes(d[n]) for n in SNAPSHOT],
            easy_setup=EasySetup.from_bytes(d["Easy_Setup"]),
            clouds_on=d["ColorCloudTime_onoff"],
            clouds=[CloudPeriod.from_bytes(d[n]) for n in CLOUDS],
            acclimation_on=d["Adt_onoff"],
            acclimation_days=d["Dut_time"],
            acclimation_start=d["Init_brg"],
            moon_cycle_on=d["Moon_onoff"],
            moon_cycle_start=d["Start_data"],
            moonlight_on=d["Moonlight_onoff"],
            moonlight_level=d["Moonlight_data"],
            show=d["Show"],
            preset=d["Exec_Prog_Cmd"],
            reset_flag=d["Reset_set"],
            clock=decode_clock(d["YMDData"], d["HMSData"]),
            brightness_query_time=None if 0xEE in bt else bt[0] * 60 + bt[1],
            scheduled_brightness={} if sched == b"\xee" * 9 else dict(zip(CHANNELS, sched, strict=True)),
            faults=faults,
            raw=d,
        )

    @property
    def points(self) -> list[LightPoint]:
        """The program, in time order."""
        return sorted((p for p in self.program if p is not None), key=lambda p: p.minute)

    @property
    def cloud_periods(self) -> list[CloudPeriod]:
        return sorted((c for c in self.clouds if c is not None), key=lambda c: c.start)

    @property
    def brightness(self) -> int:
        """The brightest colour channel, 0-100: one number for "how bright is it". Moonlight,
        the night light, doesn't count."""
        return max(self.channels[c] for c in POINT_CHANNELS) if self.on else 0

    def program_levels(self, when: time | int) -> dict[str, int]:
        """What the program gives at `when`, worked out as the light does (checked against its
        answers, to within 1): straight lines from 0 at the easy setup's sunrise through the
        points to 0 at its sunset, rounded; 0 before sunrise and after sunset. Colour-temperature
        points count with the channel levels stored in them."""
        minute = minute_of_day(when) % MIDNIGHT
        zero = (0,) * len(POINT_CHANNELS)
        anchors = {p.minute: p.levels for p in self.points}
        if (easy := self.easy_setup) is not None:
            anchors.setdefault(easy.sunrise, zero)
            anchors.setdefault(easy.sunset, zero)
        times = sorted(anchors)
        levels = zero
        if times and times[0] <= minute <= times[-1]:
            after = next(t for t in times if t >= minute)
            before = max(t for t in times if t <= minute)
            if after == before:
                levels = anchors[before]
            else:
                f = (minute - before) / (after - before)
                levels = tuple(int(a + (b - a) * f + 0.5) for a, b in zip(anchors[before], anchors[after], strict=True))
        return {**dict(zip(POINT_CHANNELS, levels, strict=True)), "moonlight": 0}


@dataclass(frozen=True, slots=True)
class Preset:
    """A schedule the app applies in one go: the easy setup's sun times and ramp, plus points."""

    name: str
    points: tuple[LightPoint, ...]
    sunrise: int = 6 * 60
    sunset: int = 18 * 60
    ramp: int = 3 * 60


_PRESET_LEVELS = {
    "uv": 0,
    "purple": 20,
    "sapphire_blue": 30,
    "blue": 40,
    "green": 50,
    "red": 60,
    "warm_white": 70,
    "cool_white": 80,
}
# The app's built-in presets (all three identical in app 3.4.57). Index = Exec_Prog_Cmd.
PRESETS: tuple[Preset, ...] = tuple(
    Preset(name, tuple(LightPoint.at(time(h), **_PRESET_LEVELS) for h in (8, 12, 16)))
    for name in ("SPS", "LPS", "SPS/LPS mixed")
)


class CoralLight(GizwitsDevice[LightState]):
    """A Jecod coral light reached through a logged-in `GizwitsClient`."""

    state_type = LightState
    kind = "coral light"

    def __init__(self, client: GizwitsClient, schema: Schema) -> None:
        super().__init__(client, schema)
        self._settle_until = 0.0  # loop time before which the light is still storing a program

    @classmethod
    def supports(cls, schema: Schema) -> bool:
        return "Color_blue" in schema.by_name

    async def _send_write(self, p0: bytes, names: KeysView[str]) -> None:
        """After storing a program the light acks late, or drops writes, for a moment: wait
        that out."""
        loop = asyncio.get_running_loop()
        if (wait := self._settle_until - loop.time()) > 0:
            await asyncio.sleep(wait)
        await super()._send_write(p0, names)
        if _STORED & names:
            self._settle_until = loop.time() + PROGRAM_SETTLE

    # -- power and modes (the app's switch and mode bar) ---------------------------

    async def turn_on(self) -> None:
        await self.write(Switch=True)

    async def turn_off(self) -> None:
        await self.write(Switch=False)

    async def set_manual(self, **levels: int) -> None:
        """Manual mode (the app's "手动" Run), ending any pause, optionally with new levels (0-100).

        Coming from the schedule, the light keeps the levels the schedule had; pass levels to
        choose them instead.
        """
        await self.write(
            Manu_onoff=True, Time_onoff=False, Pause_timer_onoff=False, Pause_timer=0, **self._channel_points(levels)
        )

    async def set_levels(self, **levels: int) -> None:
        """Change channel levels (0-100), e.g. `set_levels(blue=60, uv=30)`. Others are kept."""
        if not levels:
            raise ValueError("no channel levels given")
        await self.write(**self._channel_points(levels))

    async def set_all(self, level: int) -> None:
        """Every channel but moonlight to one level (0-100)."""
        await self.set_levels(**dict.fromkeys(POINT_CHANNELS, level))

    async def set_colour_temperature(self, kelvin: int | None = None, power: int | None = None) -> None:
        """Manual colour by temperature (8000-23000 K) and power (0-100), as the app's sliders."""
        changes: dict[str, int] = {}
        if kelvin is not None:
            changes["Colour_Kelvin"] = _check_level("kelvin", kelvin, KELVIN_MIN, KELVIN_MAX)
        if power is not None:
            changes["Colour_Temp_Power"] = _check_level("power", power)
        if not changes:
            raise ValueError("give kelvin and/or power")
        await self.write(**changes)

    async def set_manual_colour_temperature(self, kelvin: int | None = None, power: int | None = None) -> None:
        """Switch to manual if needed, then set the colour temperature: the light works the
        channels out from it only in manual mode."""
        if kelvin is None and power is None:
            raise ValueError("give kelvin and/or power")
        if self.state.mode is not LightMode.MANUAL:
            await self.set_manual()
        await self.set_colour_temperature(kelvin, power)

    async def start_schedule(self) -> None:
        """Run the program (the app's "自动" Run), ending any pause."""
        await self.write(Manu_onoff=False, Time_onoff=True, Pause_timer_onoff=False, Pause_timer=0)

    async def pause(self, minutes: int) -> None:
        """Pause for `minutes` (1-120; the app's "暂停"). The light then goes back to its mode."""
        await self.write(Pause_timer=_check_level("pause", minutes, 1, MAX_PAUSE), Pause_timer_onoff=True)

    async def resume(self) -> None:
        """End a pause now; the light goes back to the mode it had."""
        await self.write(Pause_timer=0)

    @staticmethod
    def _channel_points(levels: Mapping[str, int]) -> dict[str, int]:
        _levels(tuple(CHANNELS), levels)  # names and ranges
        return {CHANNELS[c]: int(v) for c, v in levels.items()}

    # -- schedule --------------------------------------------------------------------

    async def _program_writable(self) -> None:
        if self.state.mode is not LightMode.SCHEDULE:
            await self.start_schedule()

    async def _after_program_edit(self, before: LightState, run: bool) -> None:
        if not run and before.mode is LightMode.MANUAL:
            await self.set_manual(**before.channels)
        else:
            # A running schedule keeps its output until it's started again (checked over 90 s).
            await self.start_schedule()

    async def set_easy_setup(self, setup: EasySetup) -> None:
        """The app's quick schedule. The light rebuilds the program from it (four points),
        which drops any other points. A running schedule is started again so it follows the
        new program."""
        await self.write(Easy_Setup=setup.to_bytes())
        if self.state.mode is LightMode.SCHEDULE:
            await self.start_schedule()

    async def set_program(self, points: Sequence[LightPoint], *, run: bool = True) -> None:
        """Replace the whole program (up to 24 points; unused slots are cleared).

        The light takes program writes only while the schedule runs, so this starts it. With
        `run=False` a light that was in manual goes back to manual with the levels it had.
        """
        if len(points) > LIGHT_POINTS:
            raise ValueError(f"at most {LIGHT_POINTS} points")
        minutes = [p.minute for p in points]
        if len(set(minutes)) != len(minutes):
            raise ValueError("two points at the same time")
        values = dict.fromkeys(PROGRAM, EMPTY_POINT)
        for name, point in zip(PROGRAM, sorted(points, key=lambda p: p.minute), strict=False):
            values[name] = point.to_bytes()
        before = self.state
        await self._program_writable()
        await self.write(**values)
        await self._after_program_edit(before, run)

    async def add_point(self, point: LightPoint, *, run: bool = True) -> None:
        """Add a point (or replace the one at the same time), as the app does: it has to lie
        between sunrise and sunset, and goes in the first free slot."""
        before = self.state
        easy = before.easy_setup
        if easy is not None and not easy.sunrise <= point.minute <= easy.sunset:
            raise ValueError(f"points must lie between sunrise {hhmm(easy.sunrise)} and sunset {hhmm(easy.sunset)}")
        slot = next((PROGRAM[n] for n, p in enumerate(before.program) if p and p.minute == point.minute), None)
        slot = slot or next((PROGRAM[n] for n, p in enumerate(before.program) if p is None), None)
        if slot is None:
            raise ValueError(f"the program is full ({LIGHT_POINTS} points)")
        await self._program_writable()
        await self.write(**{slot: point.to_bytes()})
        await self._after_program_edit(before, run)

    async def remove_point(self, when: time | int, *, run: bool = True) -> None:
        minute = minute_of_day(when)
        before = self.state
        slots = [PROGRAM[n] for n, p in enumerate(before.program) if p and p.minute == minute]
        if not slots:
            raise ValueError(f"no point at {hhmm(minute)}")
        await self._program_writable()
        await self.write(**dict.fromkeys(slots, EMPTY_POINT))
        await self._after_program_edit(before, run)

    async def apply_preset(self, preset: Preset | int, levels: Mapping[str, int] | None = None) -> None:
        """Apply a preset as the app does: the easy setup's sun times and ramp (with the current
        easy-setup levels unless `levels` is given) and the preset index, then a program of the
        points the light builds from that easy setup with the preset's points on top. Any other
        points go. Leaves the schedule running.

        The program is built here, not read back: the light ignores an easy setup that's the
        same as the one it has, and then keeps the program it had. For the same reason an
        unchanged easy setup isn't sent at all (it would cost a store and PROGRAM_SETTLE)."""
        index = preset if isinstance(preset, int) else next((n for n, p in enumerate(PRESETS) if p == preset), 0)
        chosen = PRESETS[preset] if isinstance(preset, int) else preset
        before = self.state
        current = before.easy_setup
        base = dict(current.channels) if current else dict.fromkeys(CHANNELS, 0)
        base.update(levels or {})
        setup = EasySetup.make(chosen.sunrise, chosen.sunset, chosen.ramp, **base)
        changes: dict[str, Any] = {}
        if setup != current:
            changes["Easy_Setup"] = setup.to_bytes()
        if index != before.preset:
            changes["Exec_Prog_Cmd"] = index
        if changes:
            await self.write(**changes)
        points = {p.minute: p for p in (*setup.program(), *chosen.points)}
        await self.set_program(list(points.values()))

    async def scheduled_brightness(self, when: time | int, *, timeout: float = QUERY_TIMEOUT) -> dict[str, int]:
        """What the program gives at `when` (the app's schedule preview), per channel. Like the
        light's own answer, this is the program itself: acclimation isn't applied.

        The light answers only while its schedule runs; otherwise `get_scheduled_brightness`
        keeps the output it worked out when the program was last written. So while the schedule
        runs this asks the light, and otherwise works it out (`LightState.program_levels`).
        """
        if self.state.mode is not LightMode.SCHEDULE:
            return self.state.program_levels(when)
        return await self._query(minute_of_day(when) % MIDNIGHT, timeout)

    async def _query(self, minute: int, timeout: float) -> dict[str, int]:
        """The light writes its answer about 2.5 s after the query; until then it still holds
        the previous one. So take the answer once it changes, or after QUERY_SETTLE when it's
        the same as before."""
        before = self.state.scheduled_brightness
        await self.write(set_brightness_time=bytes(divmod(minute, 60)))
        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            await asyncio.sleep(QUERY_POLL)
            st = await self.refresh()
            elapsed = loop.time() - start
            answered = st.brightness_query_time == minute and st.scheduled_brightness
            if answered and (st.scheduled_brightness != before or elapsed >= QUERY_SETTLE):
                return st.scheduled_brightness
            if elapsed > timeout:
                raise TimeoutError("the light didn't answer the brightness query")

    # -- clouds, moon, acclimation, light show -----------------------------------------

    async def set_clouds(self, periods: Sequence[CloudPeriod], *, enabled: bool | None = None) -> None:
        """Replace the cloud periods (up to 12); optionally switch cloud mode on or off."""
        if len(periods) > LIGHT_CLOUDS:
            raise ValueError(f"at most {LIGHT_CLOUDS} cloud periods")
        values: dict[str, Any] = dict.fromkeys(CLOUDS, EMPTY_CLOUD)
        for name, period in zip(CLOUDS, sorted(periods, key=lambda c: c.start), strict=False):
            values[name] = period.to_bytes()
        if enabled is not None:
            values["ColorCloudTime_onoff"] = enabled
        await self.write(**values)

    async def set_cloud_mode(self, enabled: bool) -> None:
        await self.write(ColorCloudTime_onoff=enabled)

    async def set_moonlight(self, enabled: bool | None = None, level: int | None = None) -> None:
        """Moonlight at night ("月光灯"), with its brightness (0-100 %)."""
        changes: dict[str, Any] = {}
        if enabled is not None:
            changes["Moonlight_onoff"] = enabled
        if level is not None:
            changes["Moonlight_data"] = _check_level("moonlight", level)
        await self.write(**changes)

    async def set_moon_cycle(self, enabled: bool | None = None, start_brightness: int | None = None) -> None:
        """The 28-day moon cycle ("月相周期"), from `start_brightness` (0-100 %). The app shows
        it under moonlight, and fixes the moonlight level while it runs."""
        changes: dict[str, Any] = {}
        if enabled is not None:
            changes["Moon_onoff"] = enabled
        if start_brightness is not None:
            changes["Start_data"] = _check_level("moon cycle start", start_brightness)
        await self.write(**changes)

    async def set_acclimation(
        self, enabled: bool | None = None, days: int | None = None, start_brightness: int | None = None
    ) -> None:
        """Acclimation for new corals: the schedule's output is scaled, from `start_brightness` %
        up to the full program over `days` (2-30).

        It applies at once, with no restart. Turning it on starts at day 0. The light counts a day
        each time the date on its clock changes: at its midnight, or when a clock write changes
        the date (writes on the same date don't count). It's at the full program after
        `days - 1` day changes.
        """
        changes: dict[str, Any] = {}
        if enabled is not None:
            changes["Adt_onoff"] = enabled
        if days is not None:
            changes["Dut_time"] = _check_level("days", days, *ACCLIMATION_DAYS)
        if start_brightness is not None:
            changes["Init_brg"] = _check_level("start brightness", start_brightness)
        await self.write(**changes)

    async def play_show(self) -> None:
        """The app's light show: the light plays its program over a whole day in about
        3 minutes, then carries on with its schedule. It only runs while the schedule does.

        The light leaves `Show` on after a show ends, so this switches it off first: each call
        starts a new show. The light's reports keep giving the schedule's output meanwhile.
        """
        if self.state.mode is not LightMode.SCHEDULE:
            raise ValueError("the light show plays the program, so it only runs while the schedule does")
        await self.write(Show=False)
        await self.write(Show=True)

    async def stop_show(self) -> None:
        """End a light show early; the light goes back to its schedule."""
        await self.write(Show=False)
