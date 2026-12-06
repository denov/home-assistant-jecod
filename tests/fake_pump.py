"""A fake Jecod wavemaker behind a bleak-style client, built from frames captured on the real pump."""

from __future__ import annotations

import asyncio

from custom_components.jecod.gizwits import Action, Cmd, FrameAssembler, encode_frame
from custom_components.jecod.products import schema_for

PUMP_KEY = "54114ccdac1e41c0bb17e222887c07ba"
SCHEMA = schema_for(PUMP_KEY)
PASSCODE = bytes.fromhex("000a4142434445464748494a")  # b"\x00\nABCDEFGHIJ"
HARDWARE_INFO = bytes.fromhex(
    "3045535033324333303458334a4230533030303030303031303030303030303130303030303030320000000000000000000000"
    "203534313134636364616331653431633062623137653232323838376330376261"
)
# The status the pump read back when it was first powered up (fresh from the box).
FRESH_STATUS = bytes.fromhex("000364050a640501") + b"\xee" * 384 + bytes.fromhex("140001010018010000")


def chunks(frame: bytes, size: int = 20) -> list[bytes]:
    return [frame[i : i + size] for i in range(0, len(frame), size)]


class FakePump:
    def __init__(
        self,
        status: bytes = FRESH_STATUS,
        *,
        chunk: int = 20,
        mtu_size: int = 517,
        schema=SCHEMA,
        hardware_info: bytes = HARDWARE_INFO,
    ) -> None:
        self.status = status
        self.schema = schema
        self.hardware_info = hardware_info
        self.chunk = chunk
        self.callback = None
        self.written: list[bytes] = []  # every frame the client sent
        self.chunks_written: list[bytes] = []  # ... as the pieces it was written in
        self.mtu_size = mtu_size
        self._incoming = FrameAssembler()
        self.drop_replies = 0  # swallow the next N control replies
        self.interleave_next_read = False  # mix the next read reply with a report, chunk by chunk
        self.lose_chunks_of_next_read: set[int] = set()  # chunk numbers a busy proxy "drops"
        self.push_before_ack: bytes | None = None  # a report the device sends before its next ack
        self.reports_per_write = 1
        self.refuse_login = False
        self.drop_passcode_requests = 0  # ignore the next N passcode requests

    # bleak-style client ------------------------------------------------------

    async def start_notify(self, _char, callback) -> None:
        self.callback = callback

    async def stop_notify(self, _char) -> None:
        self.callback = None

    async def write_gatt_char(self, _char, data: bytes, response=None) -> None:
        if len(data) > self.mtu_size - 3:
            raise ValueError(f"write of {len(data)} bytes is over the MTU")
        self.chunks_written.append(bytes(data))
        for frame in self._incoming.feed(bytes(data)):
            self.written.append(encode_frame(frame.cmd, frame.payload, frame.flag))
            asyncio.get_running_loop().call_soon(self._handle, frame)

    # device ----------------------------------------------------------------

    def _send(self, *frames: bytes) -> None:
        for frame in frames:
            for c in chunks(frame, self.chunk):
                self.callback(None, bytearray(c))

    def _handle(self, frame) -> None:
        if frame.cmd == Cmd.GET_PASSCODE:
            if self.drop_passcode_requests:
                self.drop_passcode_requests -= 1
                return
            self._send(encode_frame(Cmd.PASSCODE, PASSCODE))
        elif frame.cmd == Cmd.LOGIN:
            ok = frame.payload == PASSCODE and not self.refuse_login
            self._send(encode_frame(Cmd.LOGIN_RESULT, b"\x00" if ok else b"\x01"))
            if ok:
                self._send(encode_frame(Cmd.NEED_RESET, b"\x01"))
        elif frame.cmd == Cmd.GET_HARDWARE_INFO:
            self._send(encode_frame(Cmd.HARDWARE_INFO, self.hardware_info))
        elif frame.cmd == Cmd.CONTROL:
            sn, p0 = frame.payload[:4], frame.payload[4:]
            if self.drop_replies:
                self.drop_replies -= 1
                return
            if p0[:1] == bytes([Action.READ]):
                reply = encode_frame(Cmd.CONTROL_REPLY, sn + bytes([Action.READ_REPLY]) + self.status)
                if self.interleave_next_read:
                    self.interleave_next_read = False
                    report = encode_frame(Cmd.REPORT, bytes([Action.REPORT]) + self.status)
                    mixed = [c for pair in zip(chunks(report), chunks(reply), strict=False) for c in pair]
                    for c in mixed:
                        self.callback(None, bytearray(c))
                    return
                if self.lose_chunks_of_next_read:
                    lost, self.lose_chunks_of_next_read = self.lose_chunks_of_next_read, set()
                    for n, c in enumerate(chunks(reply, self.chunk)):
                        if n not in lost:
                            self.callback(None, bytearray(c))
                    return
                self._send(reply)
            elif p0[:1] == bytes([Action.WRITE]):
                if self.push_before_ack is not None:
                    self.status, self.push_before_ack = self.push_before_ack, None
                    self._send(encode_frame(Cmd.REPORT, bytes([Action.REPORT]) + self.status))
                before = self.status
                self.status = self.apply_write(p0)
                self._send(encode_frame(Cmd.CONTROL_REPLY, sn))
                if self.status != before:
                    for _ in range(self.reports_per_write):
                        self._send(encode_frame(Cmd.REPORT, bytes([Action.REPORT]) + self.status))

    def apply_write(self, p0: bytes) -> bytes:
        """The status after a write; devices with firmware rules override this."""
        return self.schema.apply_write(p0, self.status)
