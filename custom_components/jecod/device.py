# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the wavemaker and the coral light share: a device reached through a logged-in
`GizwitsClient` (its state, raw writes and clock), and times of day as minutes after midnight.

No Home Assistant or Bluetooth imports.
"""

from __future__ import annotations

import asyncio
from collections.abc import KeysView
from datetime import datetime, time, timedelta
from typing import Any, Protocol, Self

from .client import GizwitsClient
from .datapoints import Schema
from .gizwits import ProtocolError
from .products import schema_for

MIDNIGHT = 24 * 60  # minutes in a day
CLOCK_DRIFT = timedelta(minutes=2)  # how far off a clock may be before `sync_clock` sets it


def minute_of_day(value: time | int) -> int:
    """A time of day as minutes after midnight; an int is taken as minutes already."""
    return value.hour * 60 + value.minute if isinstance(value, time) else int(value)


def hhmm(minutes: int) -> str:
    """Minutes after midnight as "HH:MM"."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def decode_clock(ymd: bytes | None, hms: bytes | None) -> datetime | None:
    """YMDData = [century, year % 100, month, day], HMSData = [0, hour, minute, second]."""
    if not ymd or not hms:
        return None
    try:
        return datetime(ymd[0] * 100 + ymd[1], ymd[2], ymd[3], hms[1], hms[2], hms[3])
    except ValueError:
        return None


def encode_clock(when: datetime) -> dict[str, bytes]:
    return {
        "YMDData": bytes((when.year // 100, when.year % 100, when.month, when.day)),
        "HMSData": bytes((0, when.hour, when.minute, when.second)),
    }


class DeviceState(Protocol):
    """What a device's decoded status has to offer here."""

    clock: datetime | None

    @classmethod
    def from_status(cls, schema: Schema, status: bytes) -> Self: ...


class GizwitsDevice[S: DeviceState]:
    """A Jecod device reached through a logged-in `GizwitsClient`. A subclass names its state
    type and kind, and says which products' schemas are its own."""

    state_type: type[S]
    kind: str  # e.g. "wavemaker", for errors

    def __init__(self, client: GizwitsClient, schema: Schema) -> None:
        self.client = client
        self.schema = schema
        self._write_lock = asyncio.Lock()
        client.status_len = schema.status_len

    @classmethod
    def supports(cls, schema: Schema) -> bool:
        """Whether `schema` is a product of this kind."""
        raise NotImplementedError

    @classmethod
    async def create(cls, client: GizwitsClient, product_key: str | None = None) -> Self:
        """Wrap a started client. Without `product_key`, the device is asked for it."""
        if product_key is None:
            product_key = (await client.hardware_info()).product_key
        schema = schema_for(product_key)
        if schema is None or not cls.supports(schema):
            raise ProtocolError(f"product {product_key} isn't a known Jecod {cls.kind}")
        device = cls(client, schema)
        await device.refresh()
        return device

    @property
    def state(self) -> S:
        if self.client.last_status is None:
            raise RuntimeError("no status yet; call refresh()")
        return self.state_type.from_status(self.schema, self.client.last_status)

    async def refresh(self) -> S:
        await self.client.read_status()
        return self.state

    async def write(self, **changes: Any) -> None:
        """Write raw data points by name, e.g. `write(Flow=60)`. Only these change.

        Until the device's next report (or `refresh()`) says what it really did, `state`
        assumes it took the write.
        """
        async with self._write_lock:
            current = self.client.last_status
            if current is None:
                current = await self.client.read_status()
            p0 = self.schema.encode_write(changes, current)
            await self._send_write(p0, changes.keys())
            # Apply the change to the status as it is now: a report may have come in while
            # waiting for the ack.
            self.client.last_status = self.schema.apply_write(p0, self.client.last_status or current)

    async def _send_write(self, p0: bytes, names: KeysView[str]) -> None:
        """Send one write and wait for its ack. A device that needs time around some writes
        overrides this."""
        await self.client.write(p0)

    # -- clock ---------------------------------------------------------------------------

    @property
    def has_clock(self) -> bool:
        return "YMDData" in self.schema.by_name

    async def set_clock(self, when: datetime | None = None) -> None:
        """Set the device's date and time (local time, as the app's Set Time does)."""
        if not self.has_clock:
            raise ProtocolError("this model has no clock")
        await self.write(**encode_clock(when or datetime.now()))

    async def sync_clock(self, now: datetime | None = None, *, max_drift: timedelta = CLOCK_DRIFT) -> bool:
        """Set the clock if it's unset or off by more than `max_drift`. Returns whether it wrote.

        The devices run their schedules by their clocks, so call this on connecting.
        """
        if not self.has_clock:
            return False
        now = now or datetime.now()
        clock = self.state.clock
        if clock is not None and abs(clock - now) <= max_drift:
            return False
        await self.set_clock(now)
        return True
