import asyncio
from datetime import datetime
import logging

import pytest

from custom_components.jecod.client import ClientClosedError, GizwitsClient, LoginError
from custom_components.jecod.device import decode_clock, encode_clock
from custom_components.jecod.gizwits import Action, Cmd, decode_frame
from custom_components.jecod.pump import (
    EMPTY_SLOT,
    Activity,
    JecodPump,
    Linkage,
    Pattern,
    PumpFault,
    PumpMode,
    PumpState,
    ScheduleSlot,
    SlotMode,
    pack_schedule,
    slot_at,
)

from .fake_pump import FRESH_STATUS, PASSCODE, SCHEMA, FakePump


async def make_pump(fake: FakePump) -> JecodPump:
    client = GizwitsClient(fake, request_timeout=0.5)
    await client.start()
    return await JecodPump.create(client)


def written_points(fake: FakePump, since: int = 0) -> list[set[str]]:
    """The data points each write since frame `since` set, in order."""
    out = []
    for raw in fake.written[since:]:
        frame = decode_frame(raw)
        p0 = frame.payload[4:]
        if frame.cmd == Cmd.CONTROL and p0[:1] == bytes([Action.WRITE]):
            flags = int.from_bytes(p0[1 : 1 + SCHEMA.attr_flags_len], "big")
            out.append({name for name, bit in SCHEMA._flag_bit.items() if flags >> bit & 1})
    return out


# -- patterns ---------------------------------------------------------------------


def test_patterns_are_the_controllers_m1_to_m5():
    assert [(p.display, p.mode, p.pulse_tide) for p in Pattern] == [
        ("M1", PumpMode.CLASSIC, False),
        ("M2", PumpMode.SINE, False),
        ("M3", PumpMode.CONSTANT, False),
        ("M4", PumpMode.RANDOM, False),
        ("M5", PumpMode.CLASSIC, True),
    ]
    assert Pattern.of(PumpMode.CLASSIC, True) is Pattern.CROSS_FLOW
    assert Pattern.of(PumpMode.SINE, True) is Pattern.SINE  # pulse tide only counts in classic


def test_slot_patterns():
    slot = ScheduleSlot.wave(8 * 60, 9 * 60, Pattern.CROSS_FLOW, flow=60, frequency=30)
    assert (slot.mode, slot.pulse_tide, slot.pattern) == (SlotMode.CLASSIC, True, Pattern.CROSS_FLOW)
    assert ScheduleSlot.wave(0, 60, Pattern.RANDOM).mode is SlotMode.RANDOM
    assert ScheduleSlot.feed(0, 60, 5).pattern is None


# -- schedule slots ---------------------------------------------------------------


def test_slot_bytes_roundtrip():
    slot = ScheduleSlot(8 * 60 + 30, 12 * 60, SlotMode.SINE, flow=60, frequency=40)
    assert slot.to_bytes() == bytes([8, 30, 12, 0, 2, 60, 40, 0])
    assert ScheduleSlot.from_bytes(slot.to_bytes()) == slot
    assert ScheduleSlot.from_bytes(EMPTY_SLOT) is None


def test_slot_until_midnight_and_wrapping():
    evening = ScheduleSlot(20 * 60, 24 * 60, SlotMode.CONSTANT)
    assert evening.to_bytes()[:4] == bytes([20, 0, 0, 0])  # the app writes midnight as 00:00
    assert ScheduleSlot.from_bytes(evening.to_bytes()) == evening
    assert ScheduleSlot(20 * 60, 0, SlotMode.CONSTANT) == evening
    night = ScheduleSlot(22 * 60, 6 * 60, SlotMode.RANDOM)
    assert night.covers(23 * 60) and night.covers(5 * 60) and not night.covers(12 * 60)


def test_all_day_slot():
    day = ScheduleSlot(0, 24 * 60, SlotMode.CLASSIC)
    assert day.to_bytes()[:4] == bytes([0, 0, 0, 0])
    assert ScheduleSlot.from_bytes(day.to_bytes()) == day
    assert day.covers(0) and day.covers(24 * 60 - 1)
    assert pack_schedule([day])["AutoTime00"] == day.to_bytes()


def test_feed_slot_stores_minutes_in_flow():
    slot = ScheduleSlot.feed(12 * 60, 12 * 60 + 10, minutes=5)
    assert slot.to_bytes() == bytes([12, 0, 12, 10, 5, 5, 0, 1])


@pytest.mark.parametrize(
    "args",
    [(60, 60, SlotMode.CLASSIC), (0, 60, SlotMode.STOP), (0, 1500, SlotMode.CLASSIC), (60, 120, SlotMode.SINE, 101)],
)
def test_bad_slots(args):
    with pytest.raises(ValueError):
        ScheduleSlot(*args)


def test_pack_schedule_fills_empties_and_rejects_overlaps():
    slots = [ScheduleSlot(600, 720, SlotMode.CLASSIC), ScheduleSlot(60, 120, SlotMode.SINE)]
    packed = pack_schedule(slots)
    assert packed["AutoTime00"] == slots[0].to_bytes()  # app order, not time order
    assert packed["AutoTime01"] == slots[1].to_bytes()
    assert all(packed[f"AutoTime{n:02d}"] == EMPTY_SLOT for n in range(2, 48))
    with pytest.raises(ValueError):
        pack_schedule([ScheduleSlot(600, 720, SlotMode.CLASSIC), ScheduleSlot(700, 800, SlotMode.SINE)])
    with pytest.raises(ValueError):  # wraps into the first one
        pack_schedule([ScheduleSlot(30, 90, SlotMode.CLASSIC), ScheduleSlot(23 * 60, 60, SlotMode.SINE)])


def test_slot_at():
    slots = [ScheduleSlot(600, 720, SlotMode.CLASSIC), ScheduleSlot(22 * 60, 60, SlotMode.SINE)]
    assert slot_at(slots, 650) is slots[0]
    assert slot_at(slots, 30) is slots[1]
    assert slot_at(slots, 300) is None


# -- clock and state ------------------------------------------------------------


def test_clock():
    when = datetime(2026, 12, 4, 22, 5, 9)
    enc = encode_clock(when)
    assert enc == {"YMDData": bytes([20, 26, 12, 4]), "HMSData": bytes([0, 22, 5, 9])}
    assert decode_clock(enc["YMDData"], enc["HMSData"]) == when
    assert decode_clock(bytes.fromhex("14000101"), bytes.fromhex("00180100")) is None  # never set: "24:01"


def test_state_of_a_fresh_pump():
    st = PumpState.from_status(SCHEMA, FRESH_STATUS)
    assert st.on and st.mode is PumpMode.CLASSIC and st.flow == 100
    # Out of the box it's classic with pulse tide on: M5, classic cross-flow.
    assert st.pattern is Pattern.CROSS_FLOW and st.activity is Activity.CROSS_FLOW
    assert st.linkage is Linkage.INDEPENDENT
    assert st.slots == []
    assert st.faults == PumpFault(0)
    assert st.clock is None


def test_state_faults_and_activity():
    st = PumpState.from_status(SCHEMA, FRESH_STATUS[:-1] + b"\x11")
    assert st.faults == PumpFault.OVERCURRENT | PumpFault.LOCKED_ROTOR
    off = SCHEMA.apply_write(SCHEMA.encode_write({"SwitchON": False}, FRESH_STATUS), FRESH_STATUS)
    assert PumpState.from_status(SCHEMA, off).activity is Activity.OFF


# -- against the fake pump -----------------------------------------------------------


async def test_create_reads_product_and_status():
    fake = FakePump()
    pump = await make_pump(fake)
    assert pump.schema is SCHEMA
    assert pump.state.flow == 100
    assert pump.client.needs_reset is True


async def test_the_passcode_stays_out_of_the_debug_log(caplog):
    """People post debug logs in issues."""
    caplog.set_level(logging.DEBUG, logger="custom_components.jecod.client")
    await make_pump(FakePump())
    assert "<- 0007" in caplog.text and "-> 0008" in caplog.text  # the frames are logged...
    assert PASSCODE.hex() not in caplog.text  # ... without the passcode
    assert PASSCODE[2:].decode() not in caplog.text


async def test_refused_login():
    fake = FakePump()
    fake.refuse_login = True
    client = GizwitsClient(fake, request_timeout=0.5)
    with pytest.raises(LoginError):
        await client.start()


async def test_set_manual_like_the_app():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_manual(Pattern.SINE, flow=60)
    st = PumpState.from_status(SCHEMA, fake.status)
    assert (st.mode, st.flow, st.frequency, st.pattern) == (PumpMode.SINE, 60, 5, Pattern.SINE)
    assert not st.pulse_tide
    assert not st.program and st.linkage is Linkage.INDEPENDENT and not st.feeding
    assert pump.state == st


async def test_cross_flow_is_classic_with_pulse_tide():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_manual(Pattern.CROSS_FLOW, flow=70)
    st = PumpState.from_status(SCHEMA, fake.status)
    assert (st.mode, st.pulse_tide, st.pattern, st.activity) == (
        PumpMode.CLASSIC,
        True,
        Pattern.CROSS_FLOW,
        Activity.CROSS_FLOW,
    )
    await pump.set_manual(flow=40)  # keeps M5
    assert PumpState.from_status(SCHEMA, fake.status).pattern is Pattern.CROSS_FLOW


async def test_leaving_cross_flow_turns_pulse_tide_off_first():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_manual(Pattern.CROSS_FLOW, flow=70)
    mark = len(fake.written)
    await pump.set_manual(Pattern.CLASSIC, flow=39)
    first, second = written_points(fake, mark)
    assert first == {"PulseTide"}
    assert {"Mode", "Flow", "PulseTide", "TimerON"} <= second
    st = PumpState.from_status(SCHEMA, fake.status)
    assert (st.pattern, st.flow) == (Pattern.CLASSIC, 39)
    mark = len(fake.written)
    await pump.set_manual(Pattern.SINE)  # not in M5: one write
    assert len(written_points(fake, mark)) == 1


async def test_feed_keeps_the_mode():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.start_feed(5)
    st = PumpState.from_status(SCHEMA, fake.status)
    assert st.feeding and st.feed_minutes == 5 and st.mode is PumpMode.CLASSIC
    assert st.activity is Activity.FEED
    await pump.stop_feed()
    assert not PumpState.from_status(SCHEMA, fake.status).feeding


async def test_schedule_then_program():
    fake = FakePump()
    pump = await make_pump(fake)
    slots = [ScheduleSlot(8 * 60, 20 * 60, SlotMode.RANDOM, flow=70, frequency=30)]
    await pump.set_schedule(slots)
    await pump.start_program(datetime(2026, 12, 4, 9, 0))
    st = PumpState.from_status(SCHEMA, fake.status)
    assert st.slots == slots
    assert st.program and st.slot_mode is SlotMode.RANDOM and st.slot_flow == 70
    assert st.activity is Activity.RANDOM and st.current_flow == 70
    await pump.set_schedule(
        [ScheduleSlot.wave(8 * 60, 20 * 60, Pattern.CROSS_FLOW, flow=50)], now=datetime(2026, 12, 4, 9, 30)
    )
    assert PumpState.from_status(SCHEMA, fake.status).activity is Activity.CROSS_FLOW
    await pump.start_program(datetime(2026, 12, 4, 21, 0))  # in a gap
    assert PumpState.from_status(SCHEMA, fake.status).activity is Activity.STOP


async def test_new_schedule_updates_the_running_program():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_schedule([ScheduleSlot(8 * 60, 20 * 60, SlotMode.RANDOM, flow=70)])
    await pump.start_program(datetime(2026, 12, 4, 9, 0))
    await pump.set_schedule([ScheduleSlot(8 * 60, 20 * 60, SlotMode.SINE, flow=40)], now=datetime(2026, 12, 4, 9, 30))
    st = PumpState.from_status(SCHEMA, fake.status)
    assert st.program and st.slot_mode is SlotMode.SINE and st.slot_flow == 40


async def test_master_and_slave():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_master(Pattern.CONSTANT, flow=80)
    st = PumpState.from_status(SCHEMA, fake.status)
    assert st.linkage is Linkage.MASTER and st.mode is PumpMode.CONSTANT
    await pump.set_slave(flow=50)
    st = PumpState.from_status(SCHEMA, fake.status)
    assert st.linkage is Linkage.SLAVE and st.flow == 50


async def test_set_clock():
    fake = FakePump()
    pump = await make_pump(fake)
    when = datetime(2026, 12, 4, 22, 5, 9)
    await pump.set_clock(when)
    assert PumpState.from_status(SCHEMA, fake.status).clock == when


async def test_sync_clock_sets_an_unset_clock_only():
    fake = FakePump()  # a pump fresh out of the box: clock reads 2000-01-01 "24:01"
    pump = await make_pump(fake)
    assert pump.state.clock is None
    now = datetime(2026, 12, 4, 22, 35, 13)
    assert await pump.sync_clock(now) is True
    assert PumpState.from_status(SCHEMA, fake.status).clock == now
    writes = len(fake.written)
    assert await pump.sync_clock(datetime(2026, 12, 4, 22, 36, 0)) is False  # within the slack
    assert len(fake.written) == writes
    assert await pump.sync_clock(datetime(2026, 12, 4, 23, 0, 0)) is True


async def test_program_start_sets_the_clock_it_runs_on():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_schedule([ScheduleSlot(8 * 60, 20 * 60, SlotMode.RANDOM, flow=70)])
    when = datetime(2026, 12, 4, 9, 0)
    await pump.start_program(when)
    assert PumpState.from_status(SCHEMA, fake.status).clock == when


@pytest.mark.parametrize("mtu", [23, 256, 517])
async def test_long_writes_go_in_mtu_sized_pieces(mtu):
    """The light's writes (~810 bytes) don't fit one ATT write even at MTU 517; the pump's
    (~420) don't at the default 23. Pieces are MTU - 3 bytes, and the module joins them."""
    fake = FakePump(mtu_size=mtu)
    pump = await make_pump(fake)
    await pump.set_flow(42)
    assert PumpState.from_status(SCHEMA, fake.status).flow == 42
    assert max(len(c) for c in fake.chunks_written) <= mtu - 3


async def test_read_retries_a_lost_reply():
    fake = FakePump()
    pump = await make_pump(fake)
    fake.drop_replies = 1
    fake.status = SCHEMA.apply_write(SCHEMA.encode_write({"Flow": 33}, fake.status), fake.status)
    assert (await pump.refresh()).flow == 33


@pytest.mark.parametrize("lost", [{3}, {17, 18, 19, 20}])
async def test_read_retries_when_a_proxy_loses_chunks(lost):
    fake = FakePump()
    pump = await make_pump(fake)
    fake.lose_chunks_of_next_read = lost
    assert (await pump.refresh()).flow == 100


async def test_stop_fails_a_waiting_read_with_an_error():
    fake = FakePump()
    pump = await make_pump(fake)
    fake.drop_replies = 10
    read = asyncio.ensure_future(pump.client.read_status())
    await asyncio.sleep(0.05)
    await pump.client.stop()
    with pytest.raises(ClientClosedError):
        await read


async def test_concurrent_writes_both_stay_in_the_cached_state():
    fake = FakePump()
    fake.reports_per_write = 0  # the cache alone has to carry both changes
    pump = await make_pump(fake)
    await asyncio.gather(pump.set_flow(60), pump.turn_off())
    st = pump.state
    assert st.flow == 60 and not st.on


async def test_report_during_a_write_is_kept():
    fake = FakePump()
    fake.reports_per_write = 0
    pump = await make_pump(fake)
    fake.push_before_ack = SCHEMA.apply_write(SCHEMA.encode_write({"Frequency": 7}, fake.status), fake.status)
    await pump.set_flow(60)
    st = pump.state
    assert st.flow == 60 and st.frequency == 7


async def test_read_survives_an_interleaved_report():
    fake = FakePump()
    pump = await make_pump(fake)
    fake.interleave_next_read = True
    st = await pump.refresh()
    assert st.flow == 100
    assert pump.client.dropped_frames >= 1


async def test_reports_reach_listeners():
    fake = FakePump()
    pump = await make_pump(fake)
    seen = []
    pump.client.add_report_listener(seen.append)
    await pump.set_flow(55)
    await pump.client.read_status()  # lets the report arrive first
    assert seen and PumpState.from_status(SCHEMA, seen[-1]).flow == 55


async def test_write_frames_are_what_the_pump_accepted():
    fake = FakePump()
    pump = await make_pump(fake)
    await pump.set_flow(50)
    frame = decode_frame(fake.written[-1])
    assert frame.cmd == Cmd.CONTROL
    assert frame.payload[4:22] == bytes.fromhex("010000000000000100000332050a640501ee")


async def test_a_lost_passcode_reply_is_asked_again():
    fake = FakePump()
    fake.drop_passcode_requests = 1
    client = GizwitsClient(fake, request_timeout=0.2)
    await client.start()
    assert client.passcode
