# SPDX-License-Identifier: AGPL-3.0-or-later
"""Gizwits local protocol: the frames a Gizwits WiFi/BLE module exchanges with a phone.

Jecod (Jebao) gear uses Gizwits modules. Over Bluetooth they expose one GATT characteristic
that carries frames both ways: the client writes without response, the module notifies.

    00 00 00 03 | length (varint) | flag | command (u16, big endian) | payload

`length` counts flag + command + payload. The varint holds 7 bits per byte, low bits first,
with bit 7 set when another byte follows.

This module has no Home Assistant or Bluetooth imports, so it works anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

HEADER = b"\x00\x00\x00\x03"
# The longest frame taken from a device, by its length field. The largest seen is the light's
# status (~800 bytes); this stops a device that claims megabytes from making us buffer them.
MAX_FRAME_LENGTH = 2048
SERVICE_UUID = "0000abf0-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000abf7-0000-1000-8000-00805f9b34fb"


class ProtocolError(Exception):
    """A frame or payload that doesn't follow the protocol."""


class Cmd(IntEnum):
    """Frame commands."""

    GET_PASSCODE = 0x0006
    PASSCODE = 0x0007
    LOGIN = 0x0008
    LOGIN_RESULT = 0x0009
    GET_HARDWARE_INFO = 0x0013
    HARDWARE_INFO = 0x0014
    # Sent by a module that has never been set up, unprompted, right after login. The vendor
    # SDK uses it to decide whether to reset the module's cloud registration. Not needed locally.
    NEED_RESET = 0x0062
    REPORT = 0x0091  # module -> client, unsolicited: p0 with action REPORT
    CONTROL = 0x0093  # client -> module: sn (u32) + p0
    CONTROL_REPLY = 0x0094  # module -> client: sn, + p0 when the request was a read


class Action(IntEnum):
    """First byte of p0, the data point payload of CONTROL / CONTROL_REPLY / REPORT."""

    WRITE = 0x01
    READ = 0x02
    READ_REPLY = 0x03
    REPORT = 0x04


@dataclass(frozen=True, slots=True)
class Frame:
    cmd: int
    payload: bytes = b""
    flag: int = 0


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("length can't be negative")
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def decode_varint(data: bytes, start: int) -> tuple[int, int] | None:
    """Return (value, index after it), or None if `data` ends mid-varint."""
    value = shift = 0
    for i in range(start, min(len(data), start + 4)):
        value |= (data[i] & 0x7F) << shift
        shift += 7
        if not data[i] & 0x80:
            return value, i + 1
    if len(data) >= start + 4:
        raise ProtocolError("length field longer than 4 bytes")
    return None


def encode_frame(cmd: int, payload: bytes = b"", flag: int = 0) -> bytes:
    body = bytes([flag]) + cmd.to_bytes(2, "big") + payload
    return HEADER + encode_varint(len(body)) + body


def decode_frame(data: bytes) -> Frame:
    """Decode exactly one whole frame."""
    if not data.startswith(HEADER):
        raise ProtocolError(f"bad header {data[:4].hex()}")
    parsed = decode_varint(data, len(HEADER))
    if parsed is None:
        raise ProtocolError("truncated length")
    length, start = parsed
    if length < 3 or len(data) != start + length:
        raise ProtocolError(f"length {length} doesn't match {len(data) - start} bytes")
    return Frame(cmd=int.from_bytes(data[start + 1 : start + 3], "big"), payload=data[start + 3 :], flag=data[start])


def _header_length(chunk: bytes) -> tuple[int, int] | None:
    """If `chunk` starts a frame, return (total frame length, header length)."""
    if not chunk.startswith(HEADER):
        return None
    try:
        parsed = decode_varint(chunk, len(HEADER))
    except ProtocolError:
        return None
    if parsed is None:
        return None
    length, start = parsed
    # flag 0 or 1, and every command so far fits in one byte (the vendor SDK checks the same)
    if not 3 <= length <= MAX_FRAME_LENGTH or len(chunk) < start + 2 or chunk[start] > 1 or chunk[start + 1] != 0:
        return None
    return start + length, start


class FrameAssembler:
    """Turn BLE notifications into frames.

    Modules cut long frames into notifications of a fixed size (20 bytes on the gear tested),
    the last one shorter. Chunks carry no sequence number, and they do get lost: an ESPHome
    Bluetooth proxy drops notifications when its TCP send buffer is full, and a 400-byte
    status is 21 of them. So a chunk that starts a frame drops any partial one (as the vendor
    SDK does), and a chunk of the wrong size for where the frame is drops it too. Dropped
    frames are counted in `dropped`; the caller retries reads, and reports come again.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._total = 0
        self._chunk = 0
        self.dropped = 0

    def _drop(self) -> None:
        if self._buf:
            self.dropped += 1
        self._buf.clear()
        self._total = self._chunk = 0

    def feed(self, chunk: bytes) -> list[Frame]:
        frames: list[Frame] = []
        chunk = bytes(chunk)
        notification_len = len(chunk)  # the module's chunk size, even if a frame starts mid-way
        while chunk:
            head = _header_length(chunk)
            if head is not None:
                self._drop()
                self._total, _ = head
                self._chunk = notification_len
                take = min(len(chunk), self._total)
            elif not self._buf:
                self.dropped += 1  # a stray piece of a frame whose start was lost
                return frames
            else:
                remaining = self._total - len(self._buf)
                if len(chunk) != remaining and (len(chunk) != self._chunk or len(chunk) > remaining):
                    self._drop()  # chunks of two frames got mixed
                    return frames
                take = len(chunk)
            self._buf += chunk[:take]
            chunk = chunk[take:]
            if len(self._buf) == self._total:
                frames.append(decode_frame(bytes(self._buf)))
                self._buf.clear()
                self._total = self._chunk = 0
        return frames


@dataclass(frozen=True, slots=True)
class HardwareInfo:
    """Payload of HARDWARE_INFO, split the way the vendor SDK does.

    0-7 module hardware, 8-15 module software, 16-23 MCU hardware, 24-31 MCU software
    (8 ASCII chars each), 48-49 length of a block that follows (empty on the gear tested),
    then a u16 length and the product key, then free-form module info.
    """

    module_hardware: str  # pump: "0ESP32C3"
    module_software: str  # pump: "04X3JB0S"
    mcu_hardware: str
    mcu_software: str
    product_key: str
    module_info: str
    raw: bytes

    @classmethod
    def parse(cls, payload: bytes) -> HardwareInfo:
        if len(payload) < 52:
            raise ProtocolError(f"hardware info too short ({len(payload)} bytes)")

        def text(b: bytes) -> str:
            # printable ASCII only: this comes from the device, and ends up in logs and terminals
            raw = b.decode("ascii", "replace").rstrip("\x00")
            return "".join(c if c.isprintable() else "\ufffd" for c in raw)

        skip = int.from_bytes(payload[48:50], "big")
        key_len = int.from_bytes(payload[50 + skip : 52 + skip], "big")
        key_start = 52 + skip
        return cls(
            module_hardware=text(payload[0:8]),
            module_software=text(payload[8:16]),
            mcu_hardware=text(payload[16:24]),
            mcu_software=text(payload[24:32]),
            product_key=text(payload[key_start : key_start + key_len]),
            module_info=text(payload[key_start + key_len :]),
            raw=payload,
        )


@dataclass(frozen=True, slots=True)
class Advert:
    """What a Gizwits module's BLE advert tells before connecting."""

    wifi_mac: str
    product_key: str
    flags: bytes


def parse_advert(manufacturer_data: dict[int, bytes]) -> Advert | None:
    """Parse bleak/HA `manufacturer_data`.

    The module puts two records in the advert, and BLE reads each record's first two bytes
    as a company id. Rebuilt, they are `06 + WiFi MAC (6)` and `10 + product key (16) + 2 bytes`.
    """
    mac = key = None
    flags = b""
    for company, rest in manufacturer_data.items():
        b = company.to_bytes(2, "little") + bytes(rest)
        if len(b) == 7 and b[0] == 0x06:
            mac = ":".join(f"{x:02X}" for x in b[1:7])
        elif len(b) >= 17 and b[0] == 0x10:
            key = b[1:17].hex()
            flags = b[17:]
    if mac is None or key is None:
        return None
    return Advert(wifi_mac=mac, product_key=key, flags=flags)
