# SPDX-License-Identifier: AGPL-3.0-or-later
"""Gizwits data points: decode a device's status bytes and build writes.

Gizwits products describe their state as a list of data points at fixed positions in one
status block ("standard", fixed-length protocol). Booleans and enums are packed into bit
fields: a run of bytes read as one big-endian integer, where bit n is `(value >> n) & 1`.
Numbers and binary fields take whole bytes.

The writable data points come first in the block. A write sends
`01 | attr flags | the whole writable part`, where attr flag bit n (same bit order) marks the
n-th writable data point *in layout order* (bit fields first, then bytes by offset) as
changed. That's the id order on products whose ids follow the layout (the pumps), but not on
the coral light, whose writable ids have gaps (confirmed live). The device applies only the
flagged points, so callers pass the current status and only the changes are edited into it.

No Home Assistant or Bluetooth imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .gizwits import Action, ProtocolError


class Kind(StrEnum):
    BOOL = "bool"
    ENUM = "enum"
    UINT = "uint"
    BINARY = "binary"


class Category(StrEnum):
    WRITABLE = "status_writable"
    READONLY = "status_readonly"
    ALERT = "alert"
    FAULT = "fault"


@dataclass(frozen=True, slots=True)
class DataPoint:
    """One data point. For BOOL/ENUM, `length` is in bits and `bit_offset` counts from the
    low bit of the bit field that starts at `byte_offset`. Otherwise `length` is in bytes."""

    id: int
    name: str
    kind: Kind
    category: Category
    byte_offset: int
    length: int
    bit_offset: int = 0
    enum: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    ratio: float = 1
    addition: float = 0

    @property
    def is_bits(self) -> bool:
        return self.kind in (Kind.BOOL, Kind.ENUM)

    @property
    def writable(self) -> bool:
        return self.category is Category.WRITABLE


@dataclass(frozen=True)
class Schema:
    """The data points of one product."""

    product_key: str
    name: str
    points: tuple[DataPoint, ...]
    by_name: dict[str, DataPoint] = field(init=False, repr=False)
    _bitfield_len: dict[int, int] = field(init=False, repr=False)
    _flag_bit: dict[str, int] = field(init=False, repr=False)
    status_len: int = field(init=False)
    writable_len: int = field(init=False)
    writable_count: int = field(init=False)

    def __post_init__(self) -> None:
        by_name = {p.name: p for p in self.points}
        if len(by_name) != len(self.points):
            raise ValueError("duplicate data point names")
        # A bit field runs up to the next byte-aligned data point (or the end).
        starts = sorted({p.byte_offset for p in self.points})
        ends: dict[int, int] = {}
        for p in self.points:
            end = p.byte_offset + ((p.bit_offset + p.length + 7) // 8 if p.is_bits else p.length)
            ends[p.byte_offset] = max(ends.get(p.byte_offset, 0), end)
        bitfield_len = {}
        for p in self.points:
            if p.is_bits and p.byte_offset not in bitfield_len:
                later = [s for s in starts if s > p.byte_offset]
                bitfield_len[p.byte_offset] = (later[0] if later else ends[p.byte_offset]) - p.byte_offset
        writable = sorted((p for p in self.points if p.writable), key=lambda p: (p.byte_offset, p.bit_offset))
        object.__setattr__(self, "_flag_bit", {p.name: n for n, p in enumerate(writable)})
        object.__setattr__(self, "by_name", by_name)
        object.__setattr__(self, "_bitfield_len", bitfield_len)
        object.__setattr__(self, "status_len", max(ends.values()))
        object.__setattr__(self, "writable_len", max((ends[p.byte_offset] for p in writable), default=0))
        object.__setattr__(self, "writable_count", len(writable))

    @property
    def attr_flags_len(self) -> int:
        return (self.writable_count + 7) // 8

    def _bits(self, status: bytes | bytearray, p: DataPoint) -> int:
        size = self._bitfield_len[p.byte_offset]
        return int.from_bytes(status[p.byte_offset : p.byte_offset + size], "big")

    def get(self, status: bytes | bytearray, name: str) -> Any:
        p = self.by_name[name]
        if p.is_bits:
            raw = (self._bits(status, p) >> p.bit_offset) & ((1 << p.length) - 1)
            return bool(raw) if p.kind is Kind.BOOL else raw
        chunk = bytes(status[p.byte_offset : p.byte_offset + p.length])
        if p.kind is Kind.BINARY:
            return chunk
        raw = int.from_bytes(chunk, "big")
        if p.ratio == 1 and p.addition == 0:
            return raw
        return raw * p.ratio + p.addition

    def decode(self, status: bytes) -> dict[str, Any]:
        if len(status) != self.status_len:
            raise ProtocolError(f"{self.name}: status is {len(status)} bytes, expected {self.status_len}")
        return {p.name: self.get(status, p.name) for p in self.points}

    def _put(self, block: bytearray, p: DataPoint, value: Any) -> None:
        if p.is_bits:
            if p.kind is Kind.BOOL:
                raw = 1 if value else 0
            else:
                raw = int(value)
                limit = len(p.enum) if p.enum else 1 << p.length
                if not 0 <= raw < limit:
                    raise ValueError(f"{p.name}: {raw} is not one of 0..{limit - 1}")
            size = self._bitfield_len[p.byte_offset]
            mask = ((1 << p.length) - 1) << p.bit_offset
            bits = (self._bits(block, p) & ~mask) | ((raw << p.bit_offset) & mask)
            block[p.byte_offset : p.byte_offset + size] = bits.to_bytes(size, "big")
        elif p.kind is Kind.BINARY:
            data = bytes(value)
            if len(data) != p.length:
                raise ValueError(f"{p.name}: needs {p.length} bytes, got {len(data)}")
            block[p.byte_offset : p.byte_offset + p.length] = data
        else:
            raw = round((value - p.addition) / p.ratio)
            if (p.minimum is not None and raw < p.minimum) or (p.maximum is not None and raw > p.maximum):
                raise ValueError(f"{p.name}: {value} is outside {p.minimum}..{p.maximum}")
            block[p.byte_offset : p.byte_offset + p.length] = raw.to_bytes(p.length, "big")

    def encode_write(self, changes: Mapping[str, Any], current: bytes) -> bytes:
        """Build the p0 of a write that changes `changes` and leaves the rest as in `current`."""
        if len(current) != self.status_len:
            raise ProtocolError(f"{self.name}: current status is {len(current)} bytes, expected {self.status_len}")
        if not changes:
            raise ValueError("nothing to write")
        block = bytearray(current[: self.writable_len])
        flags = 0
        for name, value in changes.items():
            p = self.by_name.get(name)
            if p is None:
                raise KeyError(f"{self.name} has no data point {name!r}")
            if not p.writable:
                raise ValueError(f"{name} is read-only")
            self._put(block, p, value)
            flags |= 1 << self._flag_bit[name]
        return bytes([Action.WRITE]) + flags.to_bytes(self.attr_flags_len, "big") + bytes(block)

    def apply_write(self, p0: bytes, current: bytes) -> bytes:
        """The status a device should report after accepting write `p0` (used by tests and fakes)."""
        if p0[:1] != bytes([Action.WRITE]):
            raise ProtocolError("not a write")
        flags = int.from_bytes(p0[1 : 1 + self.attr_flags_len], "big")
        block = p0[1 + self.attr_flags_len :]
        if len(block) != self.writable_len:
            raise ProtocolError(f"write block is {len(block)} bytes, expected {self.writable_len}")
        out = bytearray(current)
        for p in self.points:
            if p.writable and flags >> self._flag_bit[p.name] & 1:
                self._put(out, p, self.get(block, p.name))
        return bytes(out)
