# SPDX-License-Identifier: AGPL-3.0-or-later
"""A logged-in connection to one Gizwits module over BLE.

`GizwitsClient` wraps an already connected bleak-style client: `bleak.BleakClient`, Home
Assistant's (via bleak-retry-connector), or bleak-esphome's through an ESPHome proxy. It
needs `start_notify`, `stop_notify` and `write_gatt_char`. Connecting and disconnecting stay
with the caller.

No Home Assistant imports.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import time
from typing import Any, Protocol

from .gizwits import CHAR_UUID, Action, Cmd, Frame, FrameAssembler, HardwareInfo, ProtocolError, encode_frame

_LOGGER = logging.getLogger(__name__)
# Frames that carry the passcode: their bytes never go in the log (people post debug logs).
_SECRET_FRAMES = frozenset((Cmd.PASSCODE, Cmd.LOGIN))


def _loggable(cmd: int, data: bytes) -> str:
    return f"<{len(data)} bytes, not logged>" if cmd in _SECRET_FRAMES else data.hex()


# A whole reply arrives well within a second, so a reply that hasn't come by now lost a chunk
# on the way; giving up early leaves time to ask again.
REQUEST_TIMEOUT = 3.0
READ_ATTEMPTS = 4
LOGIN_ATTEMPTS = 2
# A light that has just stored a program can take a few seconds to ack the next write.
WRITE_ATTEMPTS = 3
MAX_WRITE_CHUNK = 512
# A changed value makes the device push one or two 400-byte reports within about a second.
# A read answered on top of them doubles the burst of notifications, which is what a busy
# Bluetooth proxy drops, so reads wait this long after a write.
QUIET_AFTER_WRITE = 2.0


class BleClient(Protocol):
    async def start_notify(self, char_specifier: Any, callback: Callable[[Any, bytearray], Any], **kwargs) -> None: ...
    async def stop_notify(self, char_specifier: Any) -> None: ...
    async def write_gatt_char(self, char_specifier: Any, data: bytes, response: bool | None = None) -> None: ...


class LoginError(Exception):
    """The module refused the login, or didn't answer."""


class ClientClosedError(ConnectionError):
    """`stop()` was called while a request was waiting for its reply."""


ReportListener = Callable[[bytes], None]


class GizwitsClient:
    def __init__(
        self,
        ble: BleClient,
        *,
        status_len: int | None = None,
        request_timeout: float = REQUEST_TIMEOUT,
        write_chunk: int | None = None,
    ) -> None:
        self._ble = ble
        self.status_len = status_len  # when set, reads and reports of any other size are dropped
        self._timeout = request_timeout
        # Frames longer than one ATT write are sent in pieces, which the module joins up by the
        # frame's length (as the vendor SDK does): MTU - 3 bytes each, at most 512, else 20.
        mtu = getattr(ble, "mtu_size", None)
        self.write_chunk = write_chunk or (min(mtu - 3, MAX_WRITE_CHUNK) if isinstance(mtu, int) and mtu > 23 else 20)
        self._assembler = FrameAssembler()
        self._lock = asyncio.Lock()
        self._waiting: dict[tuple[int, int | None], asyncio.Future[bytes]] = {}
        self._listeners: list[ReportListener] = []
        self._sn = 0
        self._last_write = 0.0
        self.passcode: bytes | None = None
        self.last_status: bytes | None = None
        self.needs_reset: bool | None = None

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        """Subscribe to notifications and log in."""
        await self._ble.start_notify(CHAR_UUID, self._on_notify)
        # The reply can be lost while another device on the same proxy pushes a big report.
        for attempt in range(LOGIN_ATTEMPTS):
            try:
                passcode = await self._request(Cmd.GET_PASSCODE, b"", Cmd.PASSCODE)
                break
            except TimeoutError:
                if attempt + 1 == LOGIN_ATTEMPTS:
                    raise
                _LOGGER.debug("no passcode reply, asking again")
        if len(passcode) < 2:
            raise LoginError(f"bad passcode reply {passcode.hex()}")
        result = await self._request(Cmd.LOGIN, passcode, Cmd.LOGIN_RESULT)
        if result[:1] != b"\x00":
            raise LoginError(f"login refused ({result.hex()})")
        self.passcode = passcode
        _LOGGER.debug("logged in")

    async def stop(self) -> None:
        # Fail waiting requests with an error rather than cancelling them: a CancelledError in a
        # task nobody cancelled slips past `except Exception` and looks like a cancellation.
        for fut in self._waiting.values():
            if not fut.done():
                fut.set_exception(ClientClosedError("connection closed"))
        self._waiting.clear()
        try:
            await self._ble.stop_notify(CHAR_UUID)
        except Exception as err:
            _LOGGER.debug("stop_notify failed: %s", err)

    @property
    def dropped_frames(self) -> int:
        return self._assembler.dropped

    # -- requests --------------------------------------------------------------

    async def hardware_info(self) -> HardwareInfo:
        return HardwareInfo.parse(await self._request(Cmd.GET_HARDWARE_INFO, b"", Cmd.HARDWARE_INFO))

    async def read_status(self, *, attempts: int = READ_ATTEMPTS) -> bytes:
        """Ask for the full status. Retries when the reply is lost, cut short or the wrong size."""
        expected_len = self.status_len
        wait = self._last_write + QUIET_AFTER_WRITE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        error: Exception | None = None
        for _ in range(attempts):
            try:
                p0 = await self._control(bytes([Action.READ]))
            except TimeoutError as err:
                error = err
                continue
            if p0[:1] != bytes([Action.READ_REPLY]) or (expected_len is not None and len(p0) - 1 != expected_len):
                error = ProtocolError(f"unexpected read reply ({len(p0)} bytes, action {p0[:1].hex()})")
                continue
            self.last_status = p0[1:]
            return self.last_status
        raise error or TimeoutError("no reply")

    async def write(self, p0: bytes, *, attempts: int = WRITE_ATTEMPTS) -> None:
        """Send a write (p0 starting with Action.WRITE) and wait for the ack.

        A write carries absolute values, so sending it again after a lost ack is harmless.
        """
        if p0[:1] != bytes([Action.WRITE]):
            raise ValueError("p0 must start with Action.WRITE")
        error: Exception | None = None
        for _ in range(attempts):
            try:
                await self._control(p0)
                self._last_write = time.monotonic()
                return
            except TimeoutError as err:
                error = err
        raise error or TimeoutError("no ack")

    def add_report_listener(self, listener: ReportListener) -> Callable[[], None]:
        """Call `listener(status)` for every status the device pushes. Returns a remover."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    # -- plumbing --------------------------------------------------------------

    async def _send(self, cmd: int, payload: bytes) -> None:
        frame = encode_frame(cmd, payload)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("-> %04x %s", cmd, _loggable(cmd, frame))
        for i in range(0, len(frame), self.write_chunk):
            await self._ble.write_gatt_char(CHAR_UUID, frame[i : i + self.write_chunk], response=False)

    async def _request(self, cmd: int, payload: bytes, reply: int, sn: int | None = None) -> bytes:
        async with self._lock:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[bytes] = loop.create_future()
            key = (reply, sn)
            self._waiting[key] = fut
            try:
                await self._send(cmd, payload)
                return await asyncio.wait_for(fut, self._timeout)
            finally:
                self._waiting.pop(key, None)

    async def _control(self, p0: bytes) -> bytes:
        self._sn = (self._sn + 1) & 0xFFFFFFFF
        sn = self._sn
        return await self._request(Cmd.CONTROL, sn.to_bytes(4, "big") + p0, Cmd.CONTROL_REPLY, sn)

    def _on_notify(self, _char: Any, data: bytearray) -> None:
        try:
            frames = self._assembler.feed(bytes(data))
        except ProtocolError as err:
            _LOGGER.debug("bad frame: %s", err)
            return
        for frame in frames:
            self._on_frame(frame)

    def _resolve(self, key: tuple[int, int | None], payload: bytes) -> None:
        fut = self._waiting.get(key)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    def _on_frame(self, frame: Frame) -> None:
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("<- %04x %s", frame.cmd, _loggable(frame.cmd, frame.payload))
        if frame.cmd == Cmd.CONTROL_REPLY:
            if len(frame.payload) >= 4:
                self._resolve((Cmd.CONTROL_REPLY, int.from_bytes(frame.payload[:4], "big")), frame.payload[4:])
        elif frame.cmd == Cmd.REPORT:
            if frame.payload[:1] == bytes([Action.REPORT]):
                status = frame.payload[1:]
                if self.status_len is None or len(status) == self.status_len:
                    self.last_status = status
                    for listener in list(self._listeners):
                        try:
                            listener(status)
                        except Exception:
                            _LOGGER.exception("report listener failed")
        elif frame.cmd == Cmd.NEED_RESET:
            self.needs_reset = frame.payload[:1] == b"\x01"
        else:
            self._resolve((frame.cmd, None), frame.payload)
