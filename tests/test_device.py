"""What the pump and the light share (device.py)."""

from __future__ import annotations

from datetime import datetime, time

import pytest

from custom_components.jecod.client import GizwitsClient
from custom_components.jecod.device import hhmm, minute_of_day
from custom_components.jecod.gizwits import ProtocolError
from custom_components.jecod.products import schema_for
from custom_components.jecod.pump import JecodPump
from custom_components.jecod.sealight import CoralLight

from .fake_light import FakeLight
from .fake_pump import FakePump

NO_CLOCK_PUMP_KEY = "f0d844ab0d4947ac9527a286160bc705"


def test_times_of_day():
    assert minute_of_day(time(8, 30)) == minute_of_day(510) == 510
    assert (hhmm(510), hhmm(0), hhmm(24 * 60)) == ("08:30", "00:00", "24:00")


async def started(fake: FakePump) -> GizwitsClient:
    client = GizwitsClient(fake, request_timeout=0.5)
    await client.start()
    return client


async def test_create_refuses_the_other_kind_of_device():
    with pytest.raises(ProtocolError, match="isn't a known Jecod coral light"):
        await CoralLight.create(await started(FakePump()))
    with pytest.raises(ProtocolError, match="isn't a known Jecod wavemaker"):
        await JecodPump.create(await started(FakeLight()))


async def test_a_model_without_a_clock():
    fake = FakePump()
    pump = JecodPump(GizwitsClient(fake), schema_for(NO_CLOCK_PUMP_KEY))
    assert not pump.has_clock
    assert await pump.sync_clock(datetime(2026, 12, 5, 12)) is False
    with pytest.raises(ProtocolError, match="no clock"):
        await pump.set_clock(datetime(2026, 12, 5, 12))
    assert fake.written == []  # nothing was sent
