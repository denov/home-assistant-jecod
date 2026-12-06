# SPDX-License-Identifier: AGPL-3.0-or-later
"""Jecod wavemaker: typed state and the phone app's actions, on top of `GizwitsClient`.

The pump runs in one of these ways, as the app shows it:
- off (`SwitchON` false)
- feed pause (`FeedSwitch`): stopped for `FeedTime` minutes so fish can eat
- manual (`TimerON` false): `Mode` with `Flow`, `Frequency` and, in classic mode, `PulseTide`.
  The controller's display numbers these M1-M5; `Pattern` is that list.
- program (`TimerON` true): follows the 48-slot schedule; `AutoMode`/`AutoFlow`/... hold the
  current slot. A time no slot covers means stop.
`Linkage` makes the pump a master (others follow it) or a slave (follows a master, only Flow
is its own); independent otherwise.

The pump changes slots by its own clock. On WiFi the module keeps it set from the network ("AP
time calibration"), but a pump only ever used over Bluetooth starts at 2000-01-01, so set it on
connecting. Reports refresh the time every 30 s.

No Home Assistant or Bluetooth imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum, IntFlag, StrEnum
from itertools import pairwise
from typing import Any

from .datapoints import Schema
from .device import MIDNIGHT, GizwitsDevice, decode_clock, minute_of_day
from .products import SCHEDULE_SLOTS

EMPTY_SLOT = b"\xee" * 8


class PumpMode(IntEnum):
    """`Mode`: the manual wave pattern."""

    CLASSIC = 0
    SINE = 1
    RANDOM = 2
    CONSTANT = 3


class Pattern(StrEnum):
    """The wave patterns as the controller's display numbers them (M1-M5) and its manual names
    them. M5, classic cross-flow, is classic mode with `PulseTide` on (checked on the display)."""

    CLASSIC = "classic"  # M1
    SINE = "sine"  # M2
    CONSTANT = "constant"  # M3
    RANDOM = "random"  # M4
    CROSS_FLOW = "cross_flow"  # M5

    @property
    def display(self) -> str:
        """What the controller shows for it: M1-M5."""
        return f"M{list(Pattern).index(self) + 1}"

    @property
    def mode(self) -> PumpMode:
        return PumpMode.CLASSIC if self is Pattern.CROSS_FLOW else PumpMode[self.name]

    @property
    def pulse_tide(self) -> bool:
        return self is Pattern.CROSS_FLOW

    @classmethod
    def of(cls, mode: PumpMode, pulse_tide: bool) -> Pattern:
        if mode == PumpMode.CLASSIC and pulse_tide:
            return cls.CROSS_FLOW
        return cls(PumpMode(mode).name.lower())


class SlotMode(IntEnum):
    """`AutoMode` and the mode byte of a schedule slot. One more than PumpMode, plus stop and feed."""

    STOP = 0
    CLASSIC = 1
    SINE = 2
    RANDOM = 3
    CONSTANT = 4
    FEED = 5

    @classmethod
    def from_pump_mode(cls, mode: PumpMode) -> SlotMode:
        return cls(mode + 1)

    def pattern(self, pulse_tide: bool) -> Pattern | None:
        """The wave pattern a slot in this mode runs; None for stop and feed."""
        if self in (SlotMode.STOP, SlotMode.FEED):
            return None
        return Pattern.of(PumpMode(self - 1), pulse_tide)


class Linkage(IntEnum):
    INDEPENDENT = 0
    MASTER = 1
    SLAVE = 2


class PumpFault(IntFlag):
    """The fault bit field.

    The controller's display shows "ErNN", but NN isn't simply the bit number: seen so far,
    Er01 = OVERCURRENT (bit 0), Er03 = NO_LOAD (bit 5), Er04 = LOCKED_ROTOR (bit 4) and
    Er05 = UNDERVOLTAGE (bit 3). See `DISPLAY_CODES`.
    """

    OVERCURRENT = 1 << 0
    OVERVOLTAGE = 1 << 1
    OVER_TEMPERATURE = 1 << 2
    UNDERVOLTAGE = 1 << 3
    LOCKED_ROTOR = 1 << 4  # also raised when the dry side runs without its wet side
    NO_LOAD = 1 << 5
    UART = 1 << 6  # the WiFi/BLE module lost its serial link to the motor controller


# What the controller's display shows for a fault, where seen on the real pump.
DISPLAY_CODES: dict[PumpFault, str] = {
    PumpFault.OVERCURRENT: "Er01",
    PumpFault.NO_LOAD: "Er03",
    PumpFault.LOCKED_ROTOR: "Er04",
    PumpFault.UNDERVOLTAGE: "Er05",  # on the display during M5 (cross-flow) restarts, 2026-12-05
}


_FAULT_POINTS = (
    "Fault_Overcurrent",
    "Fault_Overvoltage",
    "Fault_OverTemp",
    "Fault_Undervoltage",
    "Fault_Lockedrotor",
    "Fault_no_liveload",
    "Fault_UART",
)


class Activity(StrEnum):
    """What the pump is doing, as the app's ring shows it."""

    OFF = "off"
    FEED = "feed"
    STOP = "stop"  # program mode, in a gap between slots
    CLASSIC = "classic"
    SINE = "sine"
    CONSTANT = "constant"
    RANDOM = "random"
    CROSS_FLOW = "cross_flow"


@dataclass(frozen=True, slots=True)
class ScheduleSlot:
    """One schedule slot: [start h, start m, end h, end m, mode, flow, frequency, pulse tide].

    Times are minutes after midnight. An end of midnight is 1440 here (an `end` of 0 is turned
    into 1440); on the wire it's 00:00, as the app writes it, so 00:00-00:00 is all day.
    `end < start` wraps past midnight. In a FEED slot the app stores the pause length in
    minutes in `flow` and a feed flag (1) in `pulse_tide`; use `ScheduleSlot.feed()`.
    """

    start: int
    end: int
    mode: SlotMode
    flow: int = 100
    frequency: int = 100
    pulse_tide: bool = False

    def __post_init__(self) -> None:
        if not 0 <= self.start < MIDNIGHT or not 0 <= self.end <= MIDNIGHT:
            raise ValueError(f"slot times out of range: {self.start}-{self.end}")
        if self.end == 0:
            object.__setattr__(self, "end", MIDNIGHT)
        if self.start == self.end:
            raise ValueError("a slot can't start and end at the same time")
        if self.mode is SlotMode.STOP:
            raise ValueError("leave a gap to stop; the app never writes STOP slots")
        if not 0 <= self.flow <= 100 or not 0 <= self.frequency <= 100:
            raise ValueError("flow and frequency are 0-100")

    @classmethod
    def wave(cls, start: int, end: int, pattern: Pattern, flow: int = 100, frequency: int = 100) -> ScheduleSlot:
        """A slot that runs a wave pattern (M1-M5)."""
        pattern = Pattern(pattern)
        return cls(start, end, SlotMode.from_pump_mode(pattern.mode), flow, frequency, pattern.pulse_tide)

    @property
    def pattern(self) -> Pattern | None:
        """The slot's wave pattern; None for a feed slot."""
        return self.mode.pattern(self.pulse_tide)

    @classmethod
    def feed(cls, start: int, end: int, minutes: int = 1) -> ScheduleSlot:
        if not 1 <= minutes <= 60:
            raise ValueError("feed pause is 1-60 minutes")
        return cls(start, end, SlotMode.FEED, flow=minutes, frequency=0, pulse_tide=True)

    def covers(self, minute: int) -> bool:
        if self.start < self.end:
            return self.start <= minute < self.end
        return minute >= self.start or minute < self.end  # wraps past midnight

    def to_bytes(self) -> bytes:
        return bytes(
            (
                *divmod(self.start, 60),
                *divmod(self.end % MIDNIGHT, 60),
                self.mode,
                self.flow,
                self.frequency,
                1 if self.pulse_tide else 0,
            )
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> ScheduleSlot | None:
        """None for an empty slot (all 0xEE) or bytes that don't make a valid slot."""
        if len(data) != 8 or data == EMPTY_SLOT:
            return None
        sh, sm, eh, em, mode, flow, freq, pulse = data
        try:
            return cls(sh * 60 + sm, eh * 60 + em, SlotMode(mode), flow, freq, bool(pulse))
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class PumpState:
    on: bool
    mode: PumpMode
    flow: int
    frequency: int
    pulse_tide: bool
    feeding: bool
    feed_minutes: int
    program: bool
    linkage: Linkage
    slot_mode: SlotMode
    slot_flow: int
    slot_frequency: int
    slot_pulse_tide: bool
    slot_feed_minutes: int
    schedule: tuple[ScheduleSlot | None, ...]
    clock: datetime | None
    faults: PumpFault
    raw: dict[str, Any] = field(repr=False)

    @classmethod
    def from_status(cls, schema: Schema, status: bytes) -> PumpState:
        v = schema.decode(status)
        faults = PumpFault(0)
        for i, name in enumerate(_FAULT_POINTS):
            if v.get(name):
                faults |= PumpFault(1 << i)
        return cls(
            on=v["SwitchON"],
            mode=PumpMode(v["Mode"]),
            flow=v["Flow"],
            frequency=v["Frequency"],
            pulse_tide=v["PulseTide"],
            feeding=v["FeedSwitch"],
            feed_minutes=v["FeedTime"],
            program=v["TimerON"],
            linkage=Linkage(min(v["Linkage"], 2)),
            slot_mode=SlotMode(min(v["AutoMode"], 5)),
            slot_flow=v["AutoFlow"],
            slot_frequency=v["AutoFreq"],
            slot_pulse_tide=v["AutoPulseTide"],
            slot_feed_minutes=v["AutoFeedTime"],
            schedule=tuple(ScheduleSlot.from_bytes(v[f"AutoTime{n:02d}"]) for n in range(SCHEDULE_SLOTS)),
            clock=decode_clock(v.get("YMDData"), v.get("HMSData")),
            faults=faults,
            raw=v,
        )

    @property
    def slots(self) -> list[ScheduleSlot]:
        return [s for s in self.schedule if s is not None]

    @property
    def pattern(self) -> Pattern:
        """The manual wave pattern (M1-M5)."""
        return Pattern.of(self.mode, self.pulse_tide)

    @property
    def activity(self) -> Activity:
        if not self.on:
            return Activity.OFF
        if self.feeding or (self.program and self.slot_mode is SlotMode.FEED):
            return Activity.FEED
        if not self.program:
            return Activity(self.pattern.value)
        pattern = self.slot_mode.pattern(self.slot_pulse_tide)
        return Activity.STOP if pattern is None else Activity(pattern.value)

    @property
    def current_flow(self) -> int:
        """The flow the pump runs at now, as the app shows it."""
        return self.slot_flow if self.program else self.flow


def pack_schedule(slots: Sequence[ScheduleSlot]) -> dict[str, bytes]:
    """All 48 AutoTime values: `slots` from AutoTime00 on, the rest empty (as the app does)."""
    if len(slots) > SCHEDULE_SLOTS:
        raise ValueError(f"at most {SCHEDULE_SLOTS} slots")
    minutes: list[tuple[int, int]] = []
    for s in slots:
        if s.start < s.end:
            minutes.append((s.start, s.end))
        else:
            minutes += [(s.start, MIDNIGHT), (0, s.end)]
    minutes.sort()
    for (_, a_end), (b_start, _) in pairwise(minutes):
        if b_start < a_end:
            raise ValueError("schedule slots overlap")
    out = {f"AutoTime{n:02d}": EMPTY_SLOT for n in range(SCHEDULE_SLOTS)}
    for n, s in enumerate(slots):
        out[f"AutoTime{n:02d}"] = s.to_bytes()
    return out


def slot_at(slots: Sequence[ScheduleSlot], minute: int) -> ScheduleSlot | None:
    return next((s for s in slots if s.covers(minute)), None)


class JecodPump(GizwitsDevice[PumpState]):
    """A Jecod wavemaker controller reached through a logged-in `GizwitsClient`."""

    state_type = PumpState
    kind = "wavemaker"

    @classmethod
    def supports(cls, schema: Schema) -> bool:
        return "SwitchON" in schema.by_name and "AutoTime00" in schema.by_name

    # -- the app's actions -----------------------------------------------------

    async def turn_on(self) -> None:
        await self.write(SwitchON=True)

    async def turn_off(self) -> None:
        await self.write(SwitchON=False)

    async def set_manual(
        self,
        pattern: Pattern | None = None,
        *,
        flow: int | None = None,
        frequency: int | None = None,
        linkage: Linkage = Linkage.INDEPENDENT,
    ) -> None:
        """Run a wave pattern by hand (the app's Manual button / mode carousel).

        Leaves program, feed and slave mode, and sets `linkage`. Unset values keep their
        current setting.

        Leaving M5 (cross-flow), pulse tide is turned off on its own first. Once, one write that
        left M5 during one of its pauses and also changed the flow left the controller stopped
        on M5 while it reported M1; turning pulse tide off alone has always worked.
        """
        st = self.state
        pattern = st.pattern if pattern is None else Pattern(pattern)
        if st.pulse_tide and not pattern.pulse_tide:
            await self.write(PulseTide=False)
        await self.write(
            TimerON=False,
            Linkage=linkage,
            FeedSwitch=False,
            Mode=pattern.mode,
            Flow=st.flow if flow is None else flow,
            Frequency=st.frequency if frequency is None else frequency,
            PulseTide=pattern.pulse_tide,
        )

    async def set_flow(self, flow: int) -> None:
        """Change the manual flow only (the app's settings dialog)."""
        await self.write(Flow=flow)

    async def set_frequency(self, frequency: int) -> None:
        await self.write(Frequency=frequency)

    async def start_feed(self, minutes: int | None = None) -> None:
        """Pause the pump for feeding (`FeedTime` minutes, 1-60). The mode to return to is kept."""
        changes: dict[str, Any] = {"FeedSwitch": True}
        if minutes is not None:
            changes["FeedTime"] = minutes
        await self.write(**changes)

    async def stop_feed(self) -> None:
        await self.write(FeedSwitch=False)

    async def set_feed_minutes(self, minutes: int) -> None:
        await self.write(FeedTime=minutes)

    async def set_schedule(self, slots: Sequence[ScheduleSlot], now: datetime | None = None) -> None:
        """Replace the whole schedule. If program mode is on, also refresh the current slot
        (`now` as for `start_program`)."""
        await self.write(**pack_schedule(slots))
        if self.state.program:
            await self._write_program(Linkage(self.state.linkage), now or datetime.now())

    async def start_program(self, now: datetime | None = None, *, master: bool = False) -> None:
        """Follow the schedule (the app's Program button).

        The pump is told which slot it's in right now, and `now` (local wall-clock time,
        default `datetime.now()`) picks that slot. The app uses the phone's time here, not
        the pump's clock, so this does too; Home Assistant passes its own local time. From
        then on the pump changes slots by its own clock, so that's synced first if it's off.
        """
        now = now or datetime.now()
        await self.sync_clock(now)  # the pump moves between slots by its own clock
        await self._write_program(Linkage.MASTER if master else Linkage.INDEPENDENT, now)

    async def _write_program(self, linkage: Linkage, when: datetime) -> None:
        # As the app: a FEED slot's minutes go into AutoFlow and AutoFeedTime isn't written.
        current = slot_at(self.state.slots, minute_of_day(when.time()))
        await self.write(
            TimerON=True,
            FeedSwitch=False,
            Linkage=linkage,
            AutoMode=current.mode if current else SlotMode.STOP,
            AutoFlow=current.flow if current else 0,
            AutoFreq=current.frequency if current else 0,
            AutoPulseTide=bool(current and current.pulse_tide),
        )

    async def set_master(self, pattern: Pattern | None = None, **kwargs: Any) -> None:
        """Manual mode as the master of linked pumps (the app's Linkage > Master > Manual)."""
        await self.set_manual(pattern, linkage=Linkage.MASTER, **kwargs)

    async def set_slave(self, flow: int | None = None) -> None:
        """Follow a master pump; only the flow is this pump's own (Linkage > Slave)."""
        st = self.state
        await self.write(
            TimerON=False,
            FeedSwitch=False,
            Linkage=Linkage.SLAVE,
            Flow=st.flow if flow is None else flow,
            PulseTide=st.mode is PumpMode.CLASSIC,
        )
