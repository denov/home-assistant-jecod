"""The Home Assistant integration against the fake pump and light."""

from __future__ import annotations

from datetime import timedelta
import logging
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
import voluptuous as vol

from custom_components.jecod.const import (
    CONF_STAY_CONNECTED,
    DOMAIN,
    IDLE_DISCONNECT_SECONDS,
    SCAN_INTERVAL_SECONDS,
)
from custom_components.jecod.coordinator import local_now
from custom_components.jecod.device import encode_clock
from custom_components.jecod.gizwits import Action, Cmd, decode_frame
from custom_components.jecod.light import CoralLightEntity
from custom_components.jecod.pump import JecodPump, PumpState
from custom_components.jecod.sealight import CHANNELS, LightMode, LightState

from .conftest import LIGHT_ADDRESS, PUMP_ADDRESS, entity_id, setup_device
from .fake_light import LIGHT_KEY, LIGHT_SCHEMA, FakeLight
from .fake_pump import PUMP_KEY, SCHEMA, FakePump


def pump_state(ble) -> PumpState:
    return PumpState.from_status(SCHEMA, ble.fake.status)


def light_state(ble) -> LightState:
    return LightState.from_status(LIGHT_SCHEMA, ble.fake.status)


def reads(fake) -> int:
    """How many status reads the fake device has answered."""
    return sum(
        1 for f in map(decode_frame, fake.written) if f.cmd == Cmd.CONTROL and f.payload[4:5] == bytes([Action.READ])
    )


async def later(hass, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


def device_id(hass, entry) -> str:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.id


# -- setup --------------------------------------------------------------------------------


async def test_pump_entities(hass, pump, ble):
    assert pump.state is ConfigEntryState.LOADED
    assert hass.states.get(entity_id(hass, pump, "switch", "power")).state == "on"
    # the fake starts as the pump came out of the box: classic with pulse tide, i.e. M5
    assert hass.states.get(entity_id(hass, pump, "select", "pattern")).state == "cross_flow"
    assert hass.states.get(entity_id(hass, pump, "select", "linkage")).state == "independent"
    assert hass.states.get(entity_id(hass, pump, "number", "flow")).state == "100"
    assert hass.states.get(entity_id(hass, pump, "sensor", "activity")).state == "cross_flow"
    assert hass.states.get(entity_id(hass, pump, "sensor", "fault")).state == "ok"
    assert hass.states.get(entity_id(hass, pump, "binary_sensor", "problem")).state == "off"
    assert hass.states.get(entity_id(hass, pump, "sensor", "schedule")).state == "0"
    # the first poll sets the pump's clock
    assert pump_state(ble).clock is not None


async def test_light_entities(hass, light, ble):
    state = hass.states.get(entity_id(hass, light, "light"))
    assert state.state == "on"
    assert state.attributes["brightness"] == 255
    assert state.attributes["blue"] == 100
    assert hass.states.get(entity_id(hass, light, "select", "mode")).state == "manual"
    assert hass.states.get(entity_id(hass, light, "number", "channel_uv")).state == "100"
    assert hass.states.get(entity_id(hass, light, "number", "colour_temperature")).state == "8000"
    assert hass.states.get(entity_id(hass, light, "sensor", "program")).state == "0"
    assert light_state(ble).clock is not None
    # shown, but not recorded twice: the channel numbers are in history already
    assert set(CHANNELS) <= state.attributes.keys()
    assert set(CHANNELS) <= CoralLightEntity._unrecorded_attributes


async def test_out_of_range_at_start_retries(hass, enable_custom_integrations, ble):
    ble.in_range = False
    entry = await setup_device(hass, ble, FakePump(), PUMP_KEY, PUMP_ADDRESS, "Jecod Wavemaker 3456")
    assert entry.state is ConfigEntryState.SETUP_RETRY


# -- connection ---------------------------------------------------------------------------


async def test_idle_connection_is_let_go_and_reopened_for_a_command(hass, pump, ble):
    assert ble.connected
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=IDLE_DISCONNECT_SECONDS + 1))
    await hass.async_block_till_done()
    assert not ble.connected
    await hass.services.async_call(
        "number", "set_value", {ATTR_ENTITY_ID: entity_id(hass, pump, "number", "flow"), "value": 40}, blocking=True
    )
    assert ble.connects == 2
    assert pump_state(ble).flow == 40


async def test_reports_update_entities(hass, pump, ble):
    status = SCHEMA.apply_write(SCHEMA.encode_write({"Flow": 55}, ble.fake.status), ble.fake.status)
    ble.report(status)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, pump, "number", "flow")).state == "55"


async def test_a_dropped_connection_reconnects_for_the_next_command(hass, pump, ble):
    ble.drop()
    await hass.async_block_till_done()
    assert ble.connects == 1  # not before it's needed: the Jecod app may want the device
    await hass.services.async_call(
        "switch", "turn_off", {ATTR_ENTITY_ID: entity_id(hass, pump, "switch", "power")}, blocking=True
    )
    assert ble.connects == 2
    assert not pump_state(ble).on
    assert hass.states.get(entity_id(hass, pump, "switch", "power")).state == "off"


async def test_a_late_disconnect_of_an_earlier_connection_leaves_the_current_one_up(hass, pump, ble):
    first = ble.connections[PUMP_ADDRESS]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=IDLE_DISCONNECT_SECONDS + 1))
    await hass.async_block_till_done()
    flow = {ATTR_ENTITY_ID: entity_id(hass, pump, "number", "flow")}
    await hass.services.async_call("number", "set_value", {**flow, "value": 40}, blocking=True)
    assert ble.connects == 2
    first._on_disconnect(first)  # the first connection's news, arriving only now
    await hass.async_block_till_done()
    assert pump.runtime_data.device is not None
    await hass.services.async_call("number", "set_value", {**flow, "value": 50}, blocking=True)
    assert ble.connects == 2  # the second connection is still in use
    assert pump_state(ble).flow == 50


async def test_an_idle_timer_that_runs_late_leaves_a_connection_a_command_used(hass, pump, ble):
    """The idle timer fires, but a command takes the connection before the timer's task runs."""
    coordinator = pump.runtime_data
    stale = coordinator._idle
    await hass.services.async_call(
        "switch", "turn_off", {ATTR_ENTITY_ID: entity_id(hass, pump, "switch", "power")}, blocking=True
    )
    await coordinator._idle_disconnect(stale)
    assert ble.connected
    # the command's own timer still lets the connection go
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=IDLE_DISCONNECT_SECONDS + 1))
    await hass.async_block_till_done()
    assert not ble.connected
    assert ble.disconnects == 1


async def test_a_failed_clock_write_keeps_the_entities_up(hass, enable_custom_integrations, ble, caplog):
    async def poll() -> None:
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SCAN_INTERVAL_SECONDS + 1))
        await hass.async_block_till_done(wait_background_tasks=True)

    caplog.set_level(logging.WARNING)
    with patch.object(JecodPump, "sync_clock", side_effect=TimeoutError) as sync_clock:
        entry = await setup_device(hass, ble, FakePump(), PUMP_KEY, PUMP_ADDRESS, "Jecod Wavemaker 3456")
        assert entry.state is ConfigEntryState.LOADED
        assert not ble.connected  # let go, in case the connection has gone bad
        await poll()
        assert sync_clock.await_count == 2
        assert ble.connects == 2
    assert hass.states.get(entity_id(hass, entry, "switch", "power")).state == "on"
    assert [r.message for r in caplog.records if "clock" in r.message] == [
        f"{PUMP_ADDRESS}: couldn't set the clock: TimeoutError"  # once, not every poll
    ]
    assert pump_state(ble).clock is None
    await poll()  # tries again
    assert pump_state(ble).clock is not None


async def test_the_sync_clock_button_sets_a_clock_that_is_only_a_little_off(hass, pump, ble):
    slow = local_now().replace(microsecond=0) - timedelta(seconds=90)  # within a routine sync's slack
    ble.report(SCHEMA.apply_write(SCHEMA.encode_write(encode_clock(slow), ble.fake.status), ble.fake.status))
    await hass.async_block_till_done()
    assert pump_state(ble).clock == slow
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, pump, "button", "sync_clock")}, blocking=True
    )
    assert abs(pump_state(ble).clock - local_now()) < timedelta(seconds=5)


async def test_stay_connected_holds_the_connection(hass, enable_custom_integrations, ble):
    entry = await setup_device(
        hass, ble, FakePump(), PUMP_KEY, PUMP_ADDRESS, "Jecod Wavemaker 3456", options={CONF_STAY_CONNECTED: True}
    )
    first = reads(ble.fake)
    await later(hass, SCAN_INTERVAL_SECONDS + 1)  # past the idle time, and a poll
    assert ble.connected and (ble.connects, ble.disconnects) == (1, 0)
    assert reads(ble.fake) == first + 1  # the poll read over the same connection
    await hass.services.async_call(
        "switch", "turn_off", {ATTR_ENTITY_ID: entity_id(hass, entry, "switch", "power")}, blocking=True
    )
    assert ble.connects == 1
    assert not pump_state(ble).on


async def test_stay_connected_connects_again_after_a_drop(hass, enable_custom_integrations, ble):
    await setup_device(
        hass, ble, FakePump(), PUMP_KEY, PUMP_ADDRESS, "Jecod Wavemaker 3456", options={CONF_STAY_CONNECTED: True}
    )
    ble.drop()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ble.connected and ble.connects == 2


async def test_the_stay_connected_option_reloads_the_device(hass, pump, ble):
    result = await hass.config_entries.options.async_init(pump.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_STAY_CONNECTED: True})
    await hass.async_block_till_done()
    assert pump.options == {CONF_STAY_CONNECTED: True}
    assert pump.runtime_data.stay_connected
    await later(hass, IDLE_DISCONNECT_SECONDS + 1)
    assert ble.connected
    # the form shows what's set
    result = await hass.config_entries.options.async_init(pump.entry_id)
    (key,) = result["data_schema"].schema
    assert key.description == {"suggested_value": True}


# -- pump entities ------------------------------------------------------------------------


async def test_pump_program_switch_and_pattern(hass, pump, ble):
    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: entity_id(hass, pump, "switch", "program")}, blocking=True
    )
    assert pump_state(ble).program
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, pump, "select", "pattern"), "option": "random"},
        blocking=True,
    )
    st = pump_state(ble)
    assert not st.program
    assert st.mode.name == "RANDOM"
    assert hass.states.get(entity_id(hass, pump, "sensor", "activity")).state == "random"
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, pump, "select", "pattern"), "option": "cross_flow"},
        blocking=True,
    )
    st = pump_state(ble)
    assert (st.mode.name, st.pulse_tide) == ("CLASSIC", True)
    assert hass.states.get(entity_id(hass, pump, "select", "pattern")).state == "cross_flow"


async def test_pump_linkage_keeps_master_through_a_pattern_change(hass, pump, ble):
    select = entity_id(hass, pump, "select", "linkage")
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: select, "option": "master"}, blocking=True
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, pump, "select", "pattern"), "option": "sine"},
        blocking=True,
    )
    assert pump_state(ble).linkage.name == "MASTER"
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: select, "option": "slave"}, blocking=True
    )
    assert hass.states.get(select).state == "slave"


async def test_pump_feed_switch(hass, pump, ble):
    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: entity_id(hass, pump, "switch", "feed")}, blocking=True
    )
    assert pump_state(ble).feeding
    assert hass.states.get(entity_id(hass, pump, "sensor", "activity")).state == "feed"


async def test_pump_fault_shows_the_display_code(hass, pump, ble):
    status = bytearray(ble.fake.status)
    SCHEMA._put(status, SCHEMA.by_name["Fault_Overcurrent"], True)
    ble.report(bytes(status))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass, pump, "sensor", "fault")).state == "er01"
    problem = hass.states.get(entity_id(hass, pump, "binary_sensor", "problem"))
    assert problem.state == "on"
    assert problem.attributes["display"] == ["Er01"]


# -- pump actions -------------------------------------------------------------------------


async def test_set_pump_schedule_and_start_program(hass, pump, ble):
    dev = device_id(hass, pump)
    await hass.services.async_call(
        DOMAIN,
        "set_pump_schedule",
        {
            "device_id": dev,
            "slots": [
                {"start": "08:00", "end": "12:00", "mode": "random", "flow": 60, "frequency": 50},
                {"start": "18:00", "end": "18:30", "mode": "feed", "feed_minutes": 10},
                {"start": "20:00", "end": "22:00", "mode": "cross_flow", "flow": 70, "frequency": 30},
            ],
        },
        blocking=True,
    )
    await hass.services.async_call(DOMAIN, "start_pump_program", {"device_id": dev}, blocking=True)
    st = pump_state(ble)
    assert st.program
    assert [(s.start, s.end, s.mode.name, s.flow, s.pulse_tide) for s in st.slots] == [
        (480, 720, "RANDOM", 60, False),
        (1080, 1110, "FEED", 10, True),
        (1200, 1320, "CLASSIC", 70, True),
    ]
    sensor = hass.states.get(entity_id(hass, pump, "sensor", "schedule"))
    assert sensor.state == "3"
    assert sensor.attributes["slots"][1] == {"start": "18:00", "end": "18:30", "mode": "feed", "feed_minutes": 10}
    assert sensor.attributes["slots"][2] == {
        "start": "20:00",
        "end": "22:00",
        "mode": "cross_flow",
        "flow": 70,
        "frequency": 30,
    }


async def test_pump_manual_slave_and_feed_actions(hass, pump, ble):
    dev = device_id(hass, pump)
    await hass.services.async_call(
        DOMAIN, "set_pump_manual", {"device_id": dev, "mode": "constant", "flow": 30, "master": True}, blocking=True
    )
    st = pump_state(ble)
    assert (st.mode.name, st.flow, st.linkage.name, st.pulse_tide) == ("CONSTANT", 30, "MASTER", False)
    await hass.services.async_call(DOMAIN, "set_pump_slave", {"device_id": dev, "flow": 70}, blocking=True)
    assert (pump_state(ble).linkage.name, pump_state(ble).flow) == ("SLAVE", 70)
    await hass.services.async_call(DOMAIN, "feed_pump", {"device_id": dev, "minutes": 5}, blocking=True)
    assert pump_state(ble).feeding
    assert pump_state(ble).feed_minutes == 5


async def test_bad_slots_are_refused(hass, pump, ble):
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "set_pump_schedule",
            {"device_id": device_id(hass, pump), "slots": [{"start": "08:00", "end": "08:00", "mode": "sine"}]},
            blocking=True,
        )


async def test_a_light_action_refuses_a_pump(hass, pump, ble):
    with pytest.raises(ServiceValidationError, match="isn't a light"):
        await hass.services.async_call(
            DOMAIN, "pause_light", {"device_id": device_id(hass, pump), "minutes": 5}, blocking=True
        )


# -- light entities -----------------------------------------------------------------------


async def test_light_brightness_scales_the_mix(hass, light, ble):
    await hass.services.async_call(
        DOMAIN, "set_light_levels", {"device_id": device_id(hass, light), "blue": 80, "uv": 40, "all": 0}, blocking=True
    )
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: entity_id(hass, light, "light"), "brightness_pct": 40}, blocking=True
    )
    ch = light_state(ble).channels
    assert (ch["blue"], ch["uv"], ch["red"]) == (40, 20, 0)
    assert hass.states.get(entity_id(hass, light, "light")).attributes["brightness"] == 102


async def test_light_brightness_leaves_out_moonlight(hass, light, ble):
    """Moonlight isn't scaled by the brightness, so it doesn't count in it either."""
    await hass.services.async_call(
        DOMAIN,
        "set_light_levels",
        {"device_id": device_id(hass, light), "all": 0, "blue": 20, "moonlight": 100},
        blocking=True,
    )
    target = entity_id(hass, light, "light")
    assert hass.states.get(target).attributes["brightness"] == 51  # blue's 20 %
    await hass.services.async_call("light", "turn_on", {ATTR_ENTITY_ID: target, "brightness_pct": 50}, blocking=True)
    ch = light_state(ble).channels
    assert (ch["blue"], ch["moonlight"]) == (50, 100)
    assert hass.states.get(target).attributes["brightness"] == 128  # what was asked for


async def test_light_off_and_on(hass, light, ble):
    target = {ATTR_ENTITY_ID: entity_id(hass, light, "light")}
    await hass.services.async_call("light", "turn_off", target, blocking=True)
    assert not light_state(ble).on
    await hass.services.async_call("light", "turn_on", target, blocking=True)
    assert light_state(ble).on
    assert light_state(ble).channels["blue"] == 100  # on alone keeps the levels


async def test_light_mode_select_and_pause_buttons(hass, light, ble):
    select = entity_id(hass, light, "select", "mode")
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: select, "option": "schedule"}, blocking=True
    )
    assert light_state(ble).mode is LightMode.SCHEDULE
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: entity_id(hass, light, "number", "pause_duration"), "value": 7},
        blocking=True,
    )
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, light, "button", "pause")}, blocking=True
    )
    st = light_state(ble)
    assert (st.mode, st.pause_minutes) == (LightMode.PAUSED, 7)
    assert hass.states.get(select).state == "paused"
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, light, "button", "resume")}, blocking=True
    )
    assert light_state(ble).mode is LightMode.SCHEDULE


async def test_light_show_buttons(hass, light, ble):
    play = entity_id(hass, light, "button", "play_show")
    with pytest.raises(ServiceValidationError, match="schedule"):  # manual: the show would play nothing
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: play}, blocking=True)
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, light, "select", "mode"), "option": "schedule"},
        blocking=True,
    )
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: play}, blocking=True)
    assert light_state(ble).show
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, light, "button", "stop_show")}, blocking=True
    )
    assert not light_state(ble).show


async def test_a_channel_slider_switches_to_manual(hass, light, ble):
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, light, "select", "mode"), "option": "schedule"},
        blocking=True,
    )
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: entity_id(hass, light, "number", "channel_red"), "value": 25},
        blocking=True,
    )
    st = light_state(ble)
    assert st.mode is LightMode.MANUAL
    assert st.channels["red"] == 25


async def test_light_switches(hass, light, ble):
    for key, attr in (("clouds", "clouds_on"), ("moonlight", "moonlight_on"), ("moon_cycle", "moon_cycle_on")):
        await hass.services.async_call(
            "switch", "turn_on", {ATTR_ENTITY_ID: entity_id(hass, light, "switch", key)}, blocking=True
        )
        assert getattr(light_state(ble), attr), key
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: entity_id(hass, light, "number", "acclimation_days"), "value": 14},
        blocking=True,
    )
    assert light_state(ble).acclimation_days == 14


async def test_an_out_of_range_value_is_a_validation_error(hass, light, ble):
    # acclimation days are 2-30 in the app; the number entity has the range, so go past it via the library
    coordinator = light.runtime_data
    with pytest.raises(ServiceValidationError):
        await coordinator.async_command(lambda lt: lt.set_acclimation(days=1))


# -- light actions ------------------------------------------------------------------------


async def test_set_light_program_and_preview(hass, light, ble):
    dev = device_id(hass, light)
    await hass.services.async_call(
        DOMAIN,
        "set_light_program",
        {
            "device_id": dev,
            "points": [
                {"time": "09:00", "blue": 30, "uv": 10},
                {"time": "13:00", "blue": 80},
                {"time": "17:00", "kelvin": 12000, "power": 40},
            ],
            "run": False,
        },
        blocking=True,
    )
    st = light_state(ble)
    assert [p.time for p in st.points] == ["09:00", "13:00", "17:00"]
    assert st.mode is LightMode.MANUAL  # run: False went back to manual
    sensor = hass.states.get(entity_id(hass, light, "sensor", "program"))
    assert sensor.state == "3"
    assert sensor.attributes["points"][2] == {"time": "17:00", "kelvin": 12000, "power": 40}
    assert sensor.attributes["points"][0]["blue"] == 30

    result = await hass.services.async_call(
        DOMAIN, "preview_light_program", {"device_id": dev, "time": "13:30"}, blocking=True, return_response=True
    )
    assert result["time"] == "13:30"
    assert result["source"] == "computed"  # in manual the light doesn't answer
    assert result["levels"]["blue"] == 70  # from 80 at 13:00 towards the 17:00 point


async def test_add_and_remove_a_point(hass, light, ble):
    dev = device_id(hass, light)
    await hass.services.async_call(
        DOMAIN, "add_light_point", {"device_id": dev, "time": "12:00", "blue": 50}, blocking=True
    )
    assert [p.time for p in light_state(ble).points] == ["12:00"]
    assert light_state(ble).mode is LightMode.SCHEDULE
    await hass.services.async_call(DOMAIN, "remove_light_point", {"device_id": dev, "time": "12:00"}, blocking=True)
    assert light_state(ble).points == []


async def test_a_point_outside_the_day_is_refused(hass, light, ble):
    with pytest.raises(ServiceValidationError, match="sunrise"):
        await hass.services.async_call(
            DOMAIN, "add_light_point", {"device_id": device_id(hass, light), "time": "22:00", "blue": 50}, blocking=True
        )


async def test_a_point_with_channels_and_kelvin_is_refused(hass, light, ble):
    with pytest.raises(vol.Invalid, match="not both"):
        await hass.services.async_call(
            DOMAIN,
            "set_light_program",
            {"device_id": device_id(hass, light), "points": [{"time": "12:00", "blue": 5, "kelvin": 9000}]},
            blocking=True,
        )


async def test_easy_setup_keeps_what_isnt_given(hass, light, ble):
    await hass.services.async_call(
        DOMAIN,
        "set_light_easy_setup",
        {"device_id": device_id(hass, light), "sunset": "20:00", "blue": 70},
        blocking=True,
    )
    easy = light_state(ble).easy_setup
    assert (easy.sunrise, easy.sunset, easy.channels["blue"]) == (6 * 60, 20 * 60, 70)
    attrs = hass.states.get(entity_id(hass, light, "sensor", "program")).attributes
    assert (attrs["sunrise"], attrs["sunset"]) == ("06:00", "20:00")


async def test_apply_preset(hass, light, ble):
    await hass.services.async_call(
        DOMAIN, "apply_light_preset", {"device_id": device_id(hass, light), "preset": "lps", "blue": 60}, blocking=True
    )
    st = light_state(ble)
    assert st.preset == 1
    assert {"08:00", "12:00", "16:00"} <= {p.time for p in st.points}
    assert st.mode is LightMode.SCHEDULE


async def test_clouds_action(hass, light, ble):
    await hass.services.async_call(
        DOMAIN,
        "set_light_clouds",
        {
            "device_id": device_id(hass, light),
            "periods": [{"start": "15:00", "end": "15:30", "weather": "overcast"}, {"start": "11:00", "end": "12:00"}],
            "enabled": True,
        },
        blocking=True,
    )
    st = light_state(ble)
    assert st.clouds_on
    assert [(c.start, c.weather.name) for c in st.cloud_periods] == [(660, "FEW_CLOUDS"), (900, "OVERCAST")]


async def test_colour_temperature_action_switches_to_manual(hass, light, ble):
    dev = device_id(hass, light)
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: entity_id(hass, light, "select", "mode"), "option": "schedule"},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, "set_light_colour_temperature", {"device_id": dev, "kelvin": 15000, "power": 50}, blocking=True
    )
    st = light_state(ble)
    assert (st.mode, st.kelvin, st.power) == (LightMode.MANUAL, 15000, 50)


async def test_one_action_for_two_devices(hass, enable_custom_integrations, ble):
    """Two lights get the same action, each over its own connection."""
    first = await setup_device(hass, ble, FakeLight(), LIGHT_KEY, LIGHT_ADDRESS, "Jecod Coral light 4321")
    second = await setup_device(hass, ble, FakeLight(), LIGHT_KEY, "14:C1:9F:65:43:24", "Jecod Coral light B3D6")
    await hass.services.async_call(
        DOMAIN,
        "pause_light",
        {"device_id": [device_id(hass, first), device_id(hass, second)], "minutes": 3},
        blocking=True,
    )
    for fake in ble.fakes.values():
        assert LightState.from_status(LIGHT_SCHEMA, fake.status).pause_minutes == 3


async def test_diagnostics(hass, light, ble):
    from custom_components.jecod.diagnostics import async_get_config_entry_diagnostics

    diag = await async_get_config_entry_diagnostics(hass, light)
    assert diag["product_key"] == LIGHT_KEY
    assert diag["stay_connected"] is False
    assert diag["state"]["mode"] == "manual"
    assert diag["state"]["channels"]["blue"] == 100
    assert len(bytes.fromhex(diag["status"])) == 788
    import json

    json.dumps(diag)  # all plain values
