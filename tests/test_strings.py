"""strings.json covers every entity, state and action field, and the English translation matches it."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from custom_components.jecod import number, select, sensor, switch
from custom_components.jecod.const import CONF_STAY_CONNECTED
from custom_components.jecod.pump import Activity
from custom_components.jecod.sealight import LightMode

ROOT = Path(__file__).parent.parent / "custom_components" / "jecod"
STRINGS = json.loads((ROOT / "strings.json").read_text())


def test_english_matches_strings():
    assert json.loads((ROOT / "translations" / "en.json").read_text()) == STRINGS


def test_every_entity_key_has_a_name():
    entity = STRINGS["entity"]
    keys = {
        "number": {d.key for d in (*number.PUMP_NUMBERS, *number.LIGHT_NUMBERS)} | {"pause_duration"},
        "switch": {d.key for d in (*switch.PUMP_SWITCHES, *switch.LIGHT_SWITCHES)},
        "sensor": {d.key for d in (*sensor.PUMP_SENSORS, *sensor.LIGHT_SENSORS)},
        "select": {"pattern", "linkage", "mode"},
        "button": {"sync_clock", "pause", "resume", "play_show", "stop_show"},
        "binary_sensor": {"problem"},
    }
    for platform, wanted in keys.items():
        assert set(entity[platform]) == wanted, platform
        assert all("name" in entity[platform][k] for k in wanted)


def test_every_option_has_a_name():
    init = STRINGS["options"]["step"]["init"]
    assert set(init["data"]) == set(init["data_description"]) == {CONF_STAY_CONNECTED}


def test_every_state_has_a_name():
    sensors = STRINGS["entity"]["sensor"]
    for d in (*sensor.PUMP_SENSORS, *sensor.LIGHT_SENSORS):
        if d.options:
            assert set(sensors[d.key]["state"]) == set(d.options), d.key
    selects = STRINGS["entity"]["select"]
    assert set(selects["pattern"]["state"]) == set(select.PUMP_PATTERNS)
    assert set(selects["linkage"]["state"]) == set(select.LINKAGES)
    assert set(selects["mode"]["state"]) == set(select.LIGHT_MODES)
    assert {a.value for a in Activity} == set(sensors["activity"]["state"])
    assert set(select.LIGHT_MODES) < {m.value for m in LightMode}


def test_every_action_field_has_a_name():
    actions = yaml.safe_load((ROOT / "services.yaml").read_text())
    assert set(actions) == set(STRINGS["services"])
    for name, action in actions.items():
        assert set(action["fields"]) == set(STRINGS["services"][name]["fields"]), name
        for field in action["fields"].values():
            key = field["selector"].get("select", {}) or {}
            if key and "translation_key" in key:
                assert set(STRINGS["selector"][key["translation_key"]]["options"]) == set(key["options"])
