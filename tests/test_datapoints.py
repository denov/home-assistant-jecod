import pytest

from custom_components.jecod.datapoints import Category, DataPoint, Kind, Schema
from custom_components.jecod.gizwits import ProtocolError
from custom_components.jecod.products import schema_for

from .fake_pump import FRESH_STATUS, PUMP_KEY

SCHEMA = schema_for(PUMP_KEY)


def test_pump_layout_sizes():
    assert SCHEMA.status_len == 401
    assert SCHEMA.writable_len == 400
    assert SCHEMA.writable_count == 64
    assert SCHEMA.attr_flags_len == 8


def test_decode_fresh_pump():
    v = SCHEMA.decode(FRESH_STATUS)
    assert v["SwitchON"] is True
    assert v["PulseTide"] is True
    assert v["FeedSwitch"] is False
    assert v["Mode"] == 0
    assert (v["Flow"], v["Frequency"], v["FeedTime"]) == (100, 5, 10)
    assert v["AutoTime00"] == b"\xee" * 8
    assert v["YMDData"] == bytes.fromhex("14000101")
    assert not any(v[n] for n in v if n.startswith("Fault_"))


def test_decode_locked_rotor():
    v = SCHEMA.decode(FRESH_STATUS[:-1] + b"\x10")
    assert v["Fault_Lockedrotor"] is True
    assert v["Fault_Overcurrent"] is False


def test_flow_write_matches_what_the_pump_accepted():
    p0 = SCHEMA.encode_write({"Flow": 50}, FRESH_STATUS)
    # captured: 01 | attr flags (Flow = id 8) | 0003 32 05 0a 64 05 01 ee...
    assert p0[:18] == bytes.fromhex("010000000000000100000332050a640501ee")
    assert len(p0) == 1 + 8 + 400


def test_switch_write_sets_bit_zero():
    p0 = SCHEMA.encode_write({"SwitchON": False}, FRESH_STATUS)
    assert p0[1:9] == bytes.fromhex("0000000000000001")
    assert p0[9:11] == bytes.fromhex("0002")


def test_enum_in_the_middle_of_the_bit_field():
    p0 = SCHEMA.encode_write({"AutoMode": 5, "Linkage": 2}, FRESH_STATUS)
    bits = int.from_bytes(p0[9:11], "big")
    assert (bits >> 9) & 7 == 5
    assert (bits >> 7) & 3 == 2
    assert bits & 3 == 3  # SwitchON and PulseTide untouched


def test_apply_write_only_touches_flagged_points():
    p0 = bytearray(SCHEMA.encode_write({"Flow": 40}, FRESH_STATUS))
    p0[9:11] = b"\x00\x00"  # SwitchON etc. cleared in the block, but not flagged
    after = SCHEMA.apply_write(bytes(p0), FRESH_STATUS)
    v = SCHEMA.decode(after)
    assert v["Flow"] == 40
    assert v["SwitchON"] is True


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"Flow": 101}, ValueError),
        ({"FeedTime": 0}, ValueError),
        ({"Mode": 4}, ValueError),
        ({"AutoTime00": b"\x00"}, ValueError),
        ({"Fault_UART": True}, ValueError),
        ({"Nope": 1}, KeyError),
        ({}, ValueError),
    ],
)
def test_bad_writes(changes, error):
    with pytest.raises(error):
        SCHEMA.encode_write(changes, FRESH_STATUS)


def test_wrong_status_size():
    with pytest.raises(ProtocolError):
        SCHEMA.decode(FRESH_STATUS[:-1])


def test_flags_follow_layout_order_not_ids():
    """The coral light: writable bools have ids 0, 1, 11, 43, ... but sit in bits 0-9, and the
    colours (ids 2-9) follow at bytes 2-9. Live, the light took the colour write only with
    flag bits 10-17, i.e. numbered by place in the block (flags 00..03fc00)."""
    w = Category.WRITABLE
    bools = [0, 1, 11, 43, 44, 70, 84, 87, 89, 95]
    colours = ["blue", "sapphire", "purple", "uv", "cool_white", "red", "green", "warm_white"]
    points = [DataPoint(i, f"b{i}", Kind.BOOL, w, 0, 1, bit_offset=n) for n, i in enumerate(bools)]
    points += [DataPoint(2 + n, c, Kind.UINT, w, 2 + n, 1, minimum=0, maximum=100) for n, c in enumerate(colours)]
    points.append(DataPoint(15, "OverTemp", Kind.BOOL, Category.ALERT, 10, 1))
    schema = Schema("light", "light", tuple(points))
    status = bytes.fromhex("0003") + bytes([100] * 8) + b"\x00"
    p0 = schema.encode_write(dict.fromkeys(colours, 5), status)
    flags = p0[1 : 1 + schema.attr_flags_len]
    assert int.from_bytes(flags, "big") == 0x3FC00
    assert schema.apply_write(p0, status)[2:10] == bytes([5] * 8)
