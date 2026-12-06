import asyncio
from datetime import datetime, time

import pytest

from custom_components.jecod import sealight as sealight_mod
from custom_components.jecod.client import GizwitsClient
from custom_components.jecod.device import encode_clock
from custom_components.jecod.gizwits import Action, Cmd, decode_frame
from custom_components.jecod.sealight import (
    CHANNELS,
    POINT_CHANNELS,
    PRESETS,
    CloudPeriod,
    ControlType,
    CoralLight,
    EasySetup,
    LightMode,
    LightPoint,
    LightState,
    Weather,
)

from .fake_light import FRESH_LIGHT, LIGHT_SCHEMA, FakeLight

FIVE = dict.fromkeys(("blue", "sapphire_blue", "purple", "uv", "cool_white", "red", "green", "warm_white"), 5)


async def make_light(fake: FakeLight | None = None) -> tuple[CoralLight, FakeLight]:
    fake = fake or FakeLight()
    client = GizwitsClient(fake, request_timeout=0.5)
    await client.start()
    return await CoralLight.create(client), fake


def writes(fake: FakeLight) -> list[dict[str, object]]:
    """The data points each write the fake received flagged, with their values."""
    out = []
    for frame in map(decode_frame, fake.written):
        p0 = frame.payload[4:]
        if frame.cmd != Cmd.CONTROL or p0[:1] != bytes([Action.WRITE]):
            continue
        flags = int.from_bytes(p0[1 : 1 + LIGHT_SCHEMA.attr_flags_len], "big")
        block = p0[1 + LIGHT_SCHEMA.attr_flags_len :]
        out.append({n: LIGHT_SCHEMA.get(block, n) for n, bit in LIGHT_SCHEMA._flag_bit.items() if flags >> bit & 1})
    return out


# -- layout, as mapped on the real light -------------------------------------------------


def test_schema_matches_the_live_light():
    s = LIGHT_SCHEMA
    assert (s.status_len, s.writable_len, s.attr_flags_len) == (788, 786, 12)
    flag = s._flag_bit
    assert [flag[n] for n in ("Switch", "Manu_onoff", "Pause_timer_onoff", "Time_onoff", "Reset_set", "Show")] == [
        0,
        1,
        2,
        3,
        4,
        9,
    ]
    assert (flag["Color_blue"], flag["Color_moonlight"], flag["Pause_timer"], flag["Colour_Kelvin"]) == (10, 18, 19, 26)
    assert (flag["Cur_Sched_Time_00"], flag["AutoTime_00"], flag["ColorCloudTime00"]) == (27, 51, 75)
    assert (flag["Easy_Setup"], flag["YMDData"], flag["HMSData"], flag["set_brightness_time"]) == (87, 88, 89, 90)
    assert (s.by_name["AutoTime_00"].byte_offset, s.by_name["Cur_Sched_Time_00"].byte_offset) == (356, 20)


def test_fresh_light_decodes():
    from custom_components.jecod.sealight import LightState

    st = LightState.from_status(LIGHT_SCHEMA, FRESH_LIGHT)
    assert st.on and st.mode is LightMode.MANUAL
    assert st.channels == {**dict.fromkeys(FIVE, 100), "moonlight": 0}
    assert st.kelvin == 8000 and st.pause_minutes == 10
    assert st.easy_setup == EasySetup(6 * 60, 18 * 60, 0, (0,) * 9)
    assert st.points == [] and st.cloud_periods == [] and st.clock is None
    assert (st.acclimation_days, st.acclimation_start) == (50, 50)


# -- value types ------------------------------------------------------------------


def test_point_bytes_roundtrip():
    point = LightPoint.at(time(12, 30), blue=80, uv=40)
    assert point.to_bytes() == bytes([12, 30, 80, 0, 0, 40, 0, 0, 0, 0, 0, 0x1F, 0x40, 1])
    assert LightPoint.from_bytes(point.to_bytes()) == point
    ct = LightPoint.colour_temperature(time(9), 15000, 60)
    assert ct.to_bytes()[-4:] == bytes([60, 15000 >> 8, 15000 & 0xFF, ControlType.COLOUR_TEMPERATURE])
    assert LightPoint.from_bytes(b"\xee" * 14) is None
    with pytest.raises(ValueError):
        LightPoint.at(time(9), blue=101)
    with pytest.raises(ValueError):
        LightPoint.at(time(9), magenta=5)


def test_points_the_light_builds_decode():
    # as the light reported them: the sunrise start (type 0), and kelvin it worked out itself
    assert LightPoint.from_bytes(bytes.fromhex("0800000000000000000000000000")).control is ControlType.SUNRISE
    assert LightPoint.from_bytes(bytes.fromhex("14000000000000000000001f2101")).kelvin == 7969


def test_a_point_decodes_whatever_power_the_light_worked_out():
    """The light computes a point's power itself (0-255 on the wire); only what's sent is checked."""
    stored = bytes([12, 0, 90, 90, 90, 90, 90, 90, 90, 90, 140, 0x2E, 0xE0, ControlType.CHANNELS])
    point = LightPoint.from_bytes(stored)
    assert point is not None and point.power == 140
    assert point.to_bytes() == stored
    with pytest.raises(ValueError, match="power"):
        LightPoint.colour_temperature(time(9), 15000, 101)


async def test_add_point_keeps_a_point_with_power_over_100():
    status = bytearray(FRESH_LIGHT)
    stored = bytes([12, 0, 90, 90, 90, 90, 90, 90, 90, 90, 140, 0x2E, 0xE0, ControlType.CHANNELS])
    LIGHT_SCHEMA._put(status, LIGHT_SCHEMA.by_name["AutoTime_00"], stored)
    light, fake = await make_light(FakeLight(bytes(status)))
    await light.add_point(LightPoint.at(time(14), blue=10))
    assert [set(w) for w in writes(fake)].count({"AutoTime_01"}) == 1  # the next slot, not 00
    assert [p.time for p in (await light.refresh()).points] == ["12:00", "14:00"]


def test_cloud_and_easy_setup_bytes():
    cloud = CloudPeriod.between(time(12), time(13, 30), Weather.OVERCAST)
    assert cloud.to_bytes() == bytes([12, 0, 13, 30, 3])
    assert CloudPeriod.from_bytes(cloud.to_bytes()) == cloud
    easy = EasySetup.make(time(8), time(20), 60, blue=5, moonlight=2)
    assert easy.to_bytes() == bytes([8, 0, 20, 0, 1, 0, 5, 0, 0, 0, 0, 0, 0, 0, 2])
    assert EasySetup.from_bytes(easy.to_bytes()) == easy
    with pytest.raises(ValueError, match="half"):
        EasySetup.make(time(8), time(10), 61)
    with pytest.raises(ValueError, match="before sunset"):
        EasySetup.make(time(20), time(8))


# -- modes -------------------------------------------------------------------------


async def test_manual_with_levels_is_one_write():
    light, fake = await make_light()
    await light.set_manual(**FIVE)
    assert writes(fake)[-1] == {
        "Manu_onoff": True,
        "Pause_timer_onoff": False,
        "Time_onoff": False,
        "Pause_timer": 0,
        **{p: 5 for c, p in CHANNELS.items() if c != "moonlight"},
    }
    st = await light.refresh()
    assert st.mode is LightMode.MANUAL and st.channels["blue"] == 5


async def test_a_pause_writes_minutes_with_the_flag_and_resume_restores_the_mode():
    light, fake = await make_light()
    await light.start_schedule()
    await light.pause(10)
    assert writes(fake)[-1] == {"Pause_timer_onoff": True, "Pause_timer": 10}
    assert (await light.refresh()).mode is LightMode.PAUSED
    await light.resume()
    assert writes(fake)[-1] == {"Pause_timer": 0}
    assert (await light.refresh()).mode is LightMode.SCHEDULE


async def test_mode_change_ends_a_pause_at_once():
    light, _ = await make_light()
    await light.start_schedule()
    await light.pause(30)
    await light.set_manual(**FIVE)
    st = await light.refresh()
    assert st.mode is LightMode.MANUAL and st.channels["blue"] == 5


async def test_pause_range():
    light, _ = await make_light()
    for bad in (0, 121):
        with pytest.raises(ValueError):
            await light.pause(bad)


async def test_levels_and_colour_temperature_validate():
    light, _ = await make_light()
    with pytest.raises(ValueError):
        await light.set_levels(magenta=5)
    with pytest.raises(ValueError):
        await light.set_levels(blue=101)
    with pytest.raises(ValueError):
        await light.set_colour_temperature(kelvin=7000)
    await light.set_levels(blue=7, moonlight=3)
    st = await light.refresh()
    assert (st.channels["blue"], st.channels["moonlight"], st.channels["red"]) == (7, 3, 100)


# -- schedule -------------------------------------------------------------------------


async def test_easy_setup_rebuilds_the_program():
    light, _ = await make_light()
    await light.set_easy_setup(EasySetup.make(time(8), time(20), 60, **FIVE))
    st = await light.refresh()
    assert [p.time for p in st.points] == ["08:00", "09:00", "19:00", "20:00"]


async def test_add_point_runs_the_schedule_and_can_go_back_to_manual():
    light, fake = await make_light()
    await light.set_manual(**FIVE)
    await light.add_point(LightPoint.at(time(12), **dict.fromkeys(FIVE, 8)), run=False)
    st = await light.refresh()
    assert [p.time for p in st.points] == ["12:00"]
    assert st.mode is LightMode.MANUAL and st.channels["blue"] == 5  # back with its levels
    assert [set(w) for w in writes(fake)[-3:]][1] == {"AutoTime_00"}


async def test_add_point_must_lie_between_sunrise_and_sunset():
    light, _ = await make_light()
    with pytest.raises(ValueError, match="sunrise"):
        await light.add_point(LightPoint.at(time(5)))


async def test_add_point_replaces_one_at_the_same_time_and_remove_point():
    light, _ = await make_light()
    await light.add_point(LightPoint.at(time(12), blue=8))
    await light.add_point(LightPoint.at(time(15), blue=9))
    await light.add_point(LightPoint.at(time(12), blue=10))
    st = await light.refresh()
    assert [(p.time, p.channels["blue"]) for p in st.points] == [("12:00", 10), ("15:00", 9)]
    assert st.mode is LightMode.SCHEDULE
    await light.remove_point(time(12))
    assert [p.time for p in (await light.refresh()).points] == ["15:00"]
    with pytest.raises(ValueError):
        await light.remove_point(time(12))


async def test_set_program_sorts_and_clears_the_rest():
    light, _ = await make_light()
    await light.set_program([LightPoint.at(time(15), red=4), LightPoint.at(time(9), red=2)])
    st = await light.refresh()
    assert [p.time for p in st.program[:3] if p] == ["09:00", "15:00"]
    assert st.program[2] is None
    with pytest.raises(ValueError):
        await light.set_program([LightPoint.at(time(9)), LightPoint.at(time(9))])


async def test_apply_preset_merges_its_points_into_the_built_program():
    light, _ = await make_light()
    await light.apply_preset(0, levels=FIVE)
    st = await light.refresh()
    assert st.preset == 0 and st.mode is LightMode.SCHEDULE
    assert st.easy_setup == EasySetup.make(time(6), time(18), 180, **FIVE)
    assert [p.time for p in st.points] == ["06:00", "08:00", "09:00", "12:00", "15:00", "16:00", "18:00"]
    assert st.points[1].channels == PRESETS[0].points[0].channels


async def test_apply_preset_drops_points_when_the_easy_setup_is_already_the_presets():
    """The light ignores an easy setup like the one it has, and keeps its program: the preset
    mustn't keep the old points (or overflow the 24 slots with them)."""
    light, _ = await make_light()
    await light.set_easy_setup(EasySetup.make(time(6), time(18), 180, **FIVE))
    custom = [LightPoint.at(6 * 60 + 30 + 20 * n, blue=n) for n in range(22)]  # 06:30, 06:50, ...
    await light.set_program(custom)
    await light.apply_preset(0, levels=FIVE)
    st = await light.refresh()
    assert [p.time for p in st.points] == ["06:00", "08:00", "09:00", "12:00", "15:00", "16:00", "18:00"]
    assert st.mode is LightMode.SCHEDULE


async def test_apply_preset_again_sends_only_the_program():
    """An easy setup and preset index the light already has aren't sent again."""
    light, fake = await make_light()
    await light.apply_preset(0, levels=FIVE)
    before = len(writes(fake))
    await light.apply_preset(0, levels=FIVE)
    sent = set().union(*writes(fake)[before:])
    assert not sent & {"Easy_Setup", "Exec_Prog_Cmd"}
    assert [p.time for p in (await light.refresh()).points] == [
        "06:00",
        "08:00",
        "09:00",
        "12:00",
        "15:00",
        "16:00",
        "18:00",
    ]
    before = len(writes(fake))
    await light.apply_preset(1, levels=FIVE)
    assert writes(fake)[before] == {"Exec_Prog_Cmd": 1}  # only what changed


def test_easy_setup_program_is_what_the_light_builds():
    for setup in (EasySetup.make(time(8), time(20), 60, **FIVE), EasySetup.make(time(6), time(18), 120, blue=9)):
        assert setup.program() == FakeLight.build_program(setup)
    # no ramp: the day levels from sunrise to sunset
    flat = EasySetup.make(time(8), time(20), 0, blue=9).program()
    assert [(p.time, p.channels["blue"]) for p in flat] == [("08:00", 9), ("20:00", 9)]


async def test_scheduled_brightness_waits_for_the_lights_answer():
    light, fake = await make_light()
    await light.add_point(LightPoint.at(time(12), **dict.fromkeys(FIVE, 8)))
    fake.answer_delay = 0.1  # the report right after the query still has the old answer
    assert (await light.scheduled_brightness(time(12)))["blue"] == 8
    assert (await light.scheduled_brightness(time(11)))["blue"] == 0
    assert (await light.scheduled_brightness(time(13)))["blue"] == 8
    # the same answer as before is taken once it has had time to change
    assert (await light.scheduled_brightness(time(14)))["blue"] == 8


def _two_point_light(t1: int, t2: int) -> LightState:
    """The fresh light (easy setup 06:00-18:00) with points of 11..18 at t1 and 31..38 at t2."""
    status = bytearray(FRESH_LIGHT)
    low = LightPoint(t1, tuple(range(11, 19)))
    high = LightPoint(t2, tuple(range(31, 39)))
    LIGHT_SCHEMA._put(status, LIGHT_SCHEMA.by_name["AutoTime_00"], low.to_bytes())
    LIGHT_SCHEMA._put(status, LIGHT_SCHEMA.by_name["AutoTime_01"], high.to_bytes())
    return LightState.from_status(LIGHT_SCHEMA, bytes(status))


# What the real light answered (2026-12-05) for a program of 11..18 at t1 and 31..38 at t2.
LIVE_ANSWERS = [
    (8 * 60 + 28, 10 * 60 + 28, time(9, 28), [21, 22, 23, 24, 25, 26, 27, 28]),
    (8 * 60 + 28, 10 * 60 + 28, time(8, 58), [16, 17, 18, 19, 20, 21, 22, 23]),
    (8 * 60 + 38, 10 * 60 + 38, time(7, 38), [7, 8, 8, 9, 9, 10, 11, 11]),
    (8 * 60 + 38, 10 * 60 + 38, time(8, 37), [11, 12, 13, 14, 15, 16, 17, 18]),
    (8 * 60 + 38, 10 * 60 + 38, time(10, 39), [31, 32, 33, 34, 35, 36, 37, 38]),
    (8 * 60 + 38, 10 * 60 + 38, time(11, 38), [27, 28, 29, 29, 30, 31, 32, 33]),
    (8 * 60 + 38, 10 * 60 + 38, time(8, 45), [12, 13, 14, 15, 16, 17, 18, 19]),
    (8 * 60 + 38, 10 * 60 + 38, time(0, 30), [0] * 8),
    (8 * 60 + 38, 10 * 60 + 38, time(23, 30), [0] * 8),
]


@pytest.mark.parametrize(("t1", "t2", "when", "answer"), LIVE_ANSWERS)
def test_program_levels_match_the_light(t1, t2, when, answer):
    levels = _two_point_light(t1, t2).program_levels(when)
    got = [levels[c] for c in POINT_CHANNELS]
    assert all(abs(g - a) <= 1 for g, a in zip(got, answer, strict=True)), (got, answer)
    assert levels["moonlight"] == 0


async def test_preview_in_manual_mode_is_worked_out_without_asking():
    light, fake = await make_light()
    await light.set_program([LightPoint.at(time(9), blue=20), LightPoint.at(time(13), blue=40, uv=10)], run=False)
    assert light.state.mode is LightMode.MANUAL
    before = len(writes(fake))
    levels = await light.scheduled_brightness(time(11))
    assert (levels["blue"], levels["uv"]) == (30, 5)
    assert len(writes(fake)) == before  # no query: the light doesn't answer in manual mode


async def test_schedule_output_reports_blue_and_sapphire_the_right_way_round():
    fake = FakeLight()
    fake.now_minute = 10 * 60
    light, fake = await make_light(fake)
    await light.set_program([LightPoint.at(time(7), blue=30, sapphire_blue=10, uv=5)], run=False)
    await light.start_schedule()
    assert fake.status[2:6] == bytes([10, 30, 0, 5])  # as the light reports it
    assert light.state.channels | {"moonlight": 0} == {
        **dict.fromkeys(POINT_CHANNELS, 0),
        "blue": 30,
        "sapphire_blue": 10,
        "uv": 5,
        "moonlight": 0,
    }
    await light.set_manual(blue=40)
    assert light.state.channels["blue"] == 40  # manual levels are reported as they are


async def test_a_program_edit_restarts_the_running_schedule():
    fake = FakeLight()
    fake.now_minute = 10 * 60
    light, fake = await make_light(fake)
    await light.start_schedule()
    assert light.state.channels["blue"] == 0
    await light.set_program([LightPoint.at(time(7), blue=30)])
    assert light.state.channels["blue"] == 30  # without a restart the light keeps the old output
    await light.add_point(LightPoint.at(time(9), blue=40))
    assert light.state.channels["blue"] == 40
    await light.set_easy_setup(EasySetup.make(time(6), time(18), 60, blue=20))
    assert light.state.channels["blue"] == 20  # the rebuilt program: 20 from 07:00 to 17:00


async def test_the_next_write_after_a_program_write_waits(monkeypatch):
    monkeypatch.setattr(sealight_mod, "PROGRAM_SETTLE", 0.3)
    light, _ = await make_light()
    loop = asyncio.get_running_loop()
    await light.start_schedule()
    await light.write(AutoTime_00=LightPoint.at(time(12), blue=10).to_bytes())
    start = loop.time()
    await light.set_manual(blue=5)
    assert loop.time() - start >= 0.3
    start = loop.time()
    await light.set_manual(blue=6)  # nothing stored since: no wait
    assert loop.time() - start < 0.3


# -- the rest ---------------------------------------------------------------------------


async def test_clouds_moon_acclimation():
    light, _ = await make_light()
    periods = [CloudPeriod.between(time(13), time(14)), CloudPeriod.between(time(11), time(12))]
    await light.set_clouds(periods, enabled=True)
    await light.set_moonlight(True, 10)
    await light.set_moon_cycle(True, 20)
    await light.set_acclimation(True, days=14, start_brightness=30)
    st = await light.refresh()
    assert st.clouds_on and [c.start for c in st.cloud_periods] == [660, 780]
    assert (st.moonlight_on, st.moonlight_level, st.moon_cycle_on, st.moon_cycle_start) == (True, 10, True, 20)
    assert (st.acclimation_on, st.acclimation_days, st.acclimation_start) == (True, 14, 30)
    with pytest.raises(ValueError):
        await light.set_acclimation(days=1)
    with pytest.raises(ValueError):
        await light.set_clouds([CloudPeriod.between(time(h), time(h, 30)) for h in range(13)])


async def test_clock_sync():
    light, fake = await make_light()
    now = datetime(2026, 12, 5, 0, 14, 35)
    assert await light.sync_clock(now) is True
    assert writes(fake)[-1] == encode_clock(now)
    assert (await light.refresh()).clock == now
    assert await light.sync_clock(datetime(2026, 12, 5, 0, 15)) is False


async def test_turn_off_and_on():
    light, _ = await make_light()
    await light.turn_off()
    assert (await light.refresh()).on is False
    assert light.state.brightness == 0
    await light.turn_on()
    assert light.state.brightness == 100


async def test_brightness_is_the_brightest_colour_channel():
    light, _ = await make_light()
    await light.set_manual(**{**dict.fromkeys(FIVE, 0), "blue": 20, "moonlight": 100})
    assert light.state.brightness == 20  # moonlight, the night light, doesn't count


async def test_light_show_needs_the_schedule_and_starts_afresh():
    light, fake = await make_light()
    with pytest.raises(ValueError, match="schedule"):
        await light.play_show()  # manual: the show would play nothing
    await light.start_schedule()
    before = len(writes(fake))
    await light.play_show()
    assert light.state.show
    await light.play_show()  # the light leaves Show on after a show: off, then on again
    assert writes(fake)[before:] == [{"Show": False}, {"Show": True}] * 2
    await light.stop_show()
    assert not (await light.refresh()).show
