"""A fake Jecod coral light: the pump fake's transport with the light's firmware rules, as found
on the real light (2026-12-04/05)."""

from __future__ import annotations

import asyncio

from custom_components.jecod.gizwits import Action, Cmd, encode_frame
from custom_components.jecod.products import schema_for
from custom_components.jecod.sealight import (
    CHANNELS,
    EMPTY_POINT,
    PROGRAM,
    SNAPSHOT,
    EasySetup,
    LightPoint,
)

from .fake_pump import HARDWARE_INFO, FakePump

LIGHT_KEY = "b9abf138966f4c2fb444820bf5e8318c"
LIGHT_SCHEMA = schema_for(LIGHT_KEY)
LIGHT_HARDWARE_INFO = HARDWARE_INFO[: -len(LIGHT_KEY)] + LIGHT_KEY.encode()
# The light as first read: on, manual, every channel at 100 %, the easy setup's sunrise 06:00
# and sunset 18:00 with nothing else set, an empty program and no clock.
FRESH_LIGHT = (
    bytes.fromhex("0003" + "64" * 8 + "00" + "0a" + "00" + "00" + "3232" + "0000" + "1f40")
    + b"\xee" * (336 + 336 + 60)
    + bytes.fromhex("060012000000000000000000000000")
    + bytes(8 + 2 + 9 + 2)
)
assert len(FRESH_LIGHT) == 788


class FakeLight(FakePump):
    def __init__(self, status: bytes = FRESH_LIGHT, **kwargs) -> None:
        super().__init__(status, schema=LIGHT_SCHEMA, hardware_info=LIGHT_HARDWARE_INFO, mtu_size=256, **kwargs)
        self.paused_from: tuple[bool, bool] | None = None  # (manual, schedule) when the pause began
        # the light answers a brightness query (or recomputes after a program change) this much
        # later, in a report of its own; 0 answers in the write's own status
        self.answer_delay = 0.0
        # the time of day the schedule runs at, in minutes; None = night (all channels 0)
        self.now_minute: int | None = None

    def _get(self, status: bytes, name: str):
        return self.schema.get(status, name)

    def apply_write(self, p0: bytes) -> bytes:
        s = self.schema
        before = self.status
        flags = int.from_bytes(p0[1 : 1 + s.attr_flags_len], "big")
        flagged = {name for name, bit in s._flag_bit.items() if flags >> bit & 1}
        out = bytearray(s.apply_write(p0, before))

        def put(name: str, value) -> None:
            s._put(out, s.by_name[name], value)

        def keep(*names: str) -> None:
            for name in names:
                put(name, self._get(before, name))

        # Mode bits first (the firmware takes the bit field before the bytes).
        if "Pause_timer" in flagged:
            if self._get(out, "Pause_timer") == 0:
                if self.paused_from is not None and not {"Manu_onoff", "Time_onoff"} & flagged:
                    put("Manu_onoff", self.paused_from[0])
                    put("Time_onoff", self.paused_from[1])
                self.paused_from = None
                put("Pause_timer_onoff", False)
            elif self.paused_from is None:
                # any minutes start a pause, with or without Pause_timer_onoff
                self.paused_from = (self._get(before, "Manu_onoff"), self._get(before, "Time_onoff"))
                put("Manu_onoff", False)
                put("Time_onoff", False)
        elif self.paused_from is not None:
            put("Manu_onoff", False)  # ignored while paused
            put("Time_onoff", False)

        running = bool(self._get(out, "Time_onoff"))
        if not running:
            keep(*PROGRAM)  # the program takes writes only while the schedule runs
        elif self._get(before, "Time_onoff"):
            keep(*CHANNELS.values())  # channel writes do nothing while the schedule runs
        if running and ("Time_onoff" in flagged or not self._get(before, "Time_onoff")):
            # (re)starting the schedule takes the program as it is now; nothing else does
            for prog, snap in zip(PROGRAM, SNAPSHOT, strict=True):
                put(snap, self._get(out, prog))
            output = bytearray(9 if self.now_minute is None else self.brightness_at(bytes(out), self.now_minute))
            output[0], output[1] = output[1], output[0]  # the light reports blue and sapphire swapped
            for name, level in zip(CHANNELS.values(), output, strict=True):
                put(name, level)

        if "Easy_Setup" in flagged and self._get(out, "Easy_Setup") != self._get(before, "Easy_Setup"):
            easy = EasySetup.from_bytes(self._get(out, "Easy_Setup"))
            built = self.build_program(easy) if easy else []
            for n, name in enumerate(PROGRAM):
                put(name, built[n].to_bytes() if n < len(built) else EMPTY_POINT)

        if "set_brightness_time" in flagged or set(PROGRAM) & flagged:
            if self.answer_delay:
                asyncio.get_running_loop().call_later(self.answer_delay, self._answer)
            else:
                query = self._get(out, "set_brightness_time")
                put("get_scheduled_brightness", self.brightness_at(bytes(out), query[0] * 60 + query[1]))
        return bytes(out)

    def _answer(self) -> None:
        """The answer to the brightness query, in a report of its own (as the light sends it)."""
        query = self._get(self.status, "set_brightness_time")
        out = bytearray(self.status)
        answer = self.brightness_at(self.status, query[0] * 60 + query[1])
        self.schema._put(out, self.schema.by_name["get_scheduled_brightness"], answer)
        if bytes(out) != self.status:
            self.status = bytes(out)
            if self.callback is not None:
                self._send(encode_frame(Cmd.REPORT, bytes([Action.REPORT]) + self.status))

    @staticmethod
    def build_program(easy: EasySetup) -> list[LightPoint]:
        day = easy.levels[:8]
        return [
            LightPoint(easy.sunrise, control=0),
            LightPoint(easy.sunrise + easy.ramp, day),
            LightPoint(easy.sunset - easy.ramp, day),
            LightPoint(easy.sunset),
        ]

    def brightness_at(self, status: bytes, minute: int) -> bytes:
        """A step version of the light's answer: the levels of the last point at or before `minute`."""
        points = [p for name in PROGRAM if (p := LightPoint.from_bytes(self._get(status, name))) is not None]
        earlier = [p for p in points if p.minute <= minute]
        best = max(earlier, key=lambda p: p.minute) if earlier else None
        return bytes([*(best.levels if best else (0,) * 8), 0])
