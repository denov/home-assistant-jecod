# SPDX-License-Identifier: AGPL-3.0-or-later
"""Data point layouts of the Jecod products this library knows, keyed by Gizwits product key."""

from __future__ import annotations

from .datapoints import Category, DataPoint, Kind, Schema

W, F = Category.WRITABLE, Category.FAULT

PUMP_MODES = ("classic", "sine", "random", "constant")  # `Mode`, manual mode
SCHEDULE_MODES = ("stop", "classic", "sine", "random", "constant", "feed")  # `AutoMode` and slot modes
LINKAGES = ("independent", "master", "slave")
PUMP_FAULTS = ("overcurrent", "overvoltage", "over_temperature", "undervoltage", "locked_rotor", "no_load", "uart")
SCHEDULE_SLOTS = 48


def _wavemaker(product_key: str, name: str, *, clock: bool) -> Schema:
    """Jecod wavemaker controller ("本地造浪泵"): manual modes, feed pause, master/slave, a 48-slot
    schedule and, on models that keep time, the device's date and time."""
    pts = [
        DataPoint(0, "SwitchON", Kind.BOOL, W, 0, 1, bit_offset=0),
        DataPoint(1, "PulseTide", Kind.BOOL, W, 0, 1, bit_offset=1),
        DataPoint(2, "FeedSwitch", Kind.BOOL, W, 0, 1, bit_offset=2),
        DataPoint(3, "TimerON", Kind.BOOL, W, 0, 1, bit_offset=3),
        DataPoint(4, "AutoPulseTide", Kind.BOOL, W, 0, 1, bit_offset=4),
        DataPoint(5, "Mode", Kind.ENUM, W, 0, 2, bit_offset=5, enum=PUMP_MODES),
        DataPoint(6, "Linkage", Kind.ENUM, W, 0, 2, bit_offset=7, enum=LINKAGES),
        DataPoint(7, "AutoMode", Kind.ENUM, W, 0, 3, bit_offset=9, enum=SCHEDULE_MODES),
        DataPoint(8, "Flow", Kind.UINT, W, 2, 1, minimum=0, maximum=100),
        DataPoint(9, "Frequency", Kind.UINT, W, 3, 1, minimum=0, maximum=100),
        DataPoint(10, "FeedTime", Kind.UINT, W, 4, 1, minimum=1, maximum=60),
        DataPoint(11, "AutoFlow", Kind.UINT, W, 5, 1, minimum=0, maximum=100),
        DataPoint(12, "AutoFreq", Kind.UINT, W, 6, 1, minimum=0, maximum=100),
        DataPoint(13, "AutoFeedTime", Kind.UINT, W, 7, 1, minimum=1, maximum=60),
    ]
    pts += [DataPoint(14 + n, f"AutoTime{n:02d}", Kind.BINARY, W, 8 + 8 * n, 8) for n in range(SCHEDULE_SLOTS)]
    next_id, offset = 14 + SCHEDULE_SLOTS, 8 + 8 * SCHEDULE_SLOTS
    if clock:
        pts += [
            DataPoint(next_id, "YMDData", Kind.BINARY, W, offset, 4),
            DataPoint(next_id + 1, "HMSData", Kind.BINARY, W, offset + 4, 4),
        ]
        next_id, offset = next_id + 2, offset + 8
    fault_names = (
        "Fault_Overcurrent",
        "Fault_Overvoltage",
        "Fault_OverTemp",
        "Fault_Undervoltage",
        "Fault_Lockedrotor",
        "Fault_no_liveload",
        "Fault_UART",
    )
    pts += [DataPoint(next_id + i, n, Kind.BOOL, F, offset, 1, bit_offset=i) for i, n in enumerate(fault_names)]
    return Schema(product_key, name, tuple(pts))


LIGHT_POINTS = 24  # AutoTime_00..23
LIGHT_CLOUDS = 12  # ColorCloudTime00..11
LIGHT_CHANNEL_POINTS = (
    "Color_blue",
    "Color_sapphire_blue",
    "Color_purple",
    "Color_UV",
    "Color_cool_white",
    "Color_red",
    "Color_green",
    "Color_warm_white",
    "Color_moonlight",
)
A = Category.ALERT


def _coral_light(product_key: str, name: str) -> Schema:
    """Jecod multi-channel marine LED ("多路控制海水灯Pro"), 788-byte status.

    Mapped on the real light (2026-12-04/05) by writing one data point at a time and reading
    back. Names, ids and ranges come from the app bundle; the layout is (bit field, uint8s,
    uint16s, binaries), each in id order. Attr flags go by layout order, which `Schema` uses.

    The two 24-slot schedule blocks are named by what the firmware does with them: the program
    (`AutoTime_NN`, what the app lists, adds to and the easy setup regenerates) is at byte 356
    and is writable only while the schedule runs; the snapshot it copies to byte 20 when the
    schedule starts is `Cur_Sched_Time_NN`. The bundle doesn't say which id range is which.
    """
    switches = (
        (0, "Switch"),
        (1, "Manu_onoff"),
        (11, "Pause_timer_onoff"),
        (43, "Time_onoff"),
        (44, "Reset_set"),
        (70, "ColorCloudTime_onoff"),
        (84, "Adt_onoff"),
        (87, "Moon_onoff"),
        (89, "Moonlight_onoff"),
        (95, "Show"),
    )
    pts = [DataPoint(i, n, Kind.BOOL, W, 0, 1, bit_offset=b) for b, (i, n) in enumerate(switches)]
    pts += [
        DataPoint(2 + n, c, Kind.UINT, W, 2 + n, 1, minimum=0, maximum=100) for n, c in enumerate(LIGHT_CHANNEL_POINTS)
    ]
    pts += [
        # A pause runs while this is above 0, flag or not; writing 0 ends it.
        DataPoint(12, "Pause_timer", Kind.UINT, W, 11, 1, minimum=0, maximum=120),
        DataPoint(13, "Colour_Temp_Power", Kind.UINT, W, 12, 1, minimum=0, maximum=255),
        DataPoint(45, "Exec_Prog_Cmd", Kind.UINT, W, 13, 1, minimum=0, maximum=255),
        DataPoint(85, "Dut_time", Kind.UINT, W, 14, 1, minimum=0, maximum=255),  # app: 2-30 days
        DataPoint(86, "Init_brg", Kind.UINT, W, 15, 1, minimum=0, maximum=255),  # app: 0-100 %
        DataPoint(88, "Start_data", Kind.UINT, W, 16, 1, minimum=0, maximum=255),  # app: 0-100 %
        DataPoint(90, "Moonlight_data", Kind.UINT, W, 17, 1, minimum=0, maximum=255),  # app: 0-100 %
        DataPoint(14, "Colour_Kelvin", Kind.UINT, W, 18, 2, minimum=0, maximum=65535),
    ]
    pts += [DataPoint(19 + n, f"Cur_Sched_Time_{n:02d}", Kind.BINARY, W, 20 + 14 * n, 14) for n in range(LIGHT_POINTS)]
    pts += [DataPoint(46 + n, f"AutoTime_{n:02d}", Kind.BINARY, W, 356 + 14 * n, 14) for n in range(LIGHT_POINTS)]
    pts += [DataPoint(71 + n, f"ColorCloudTime{n:02d}", Kind.BINARY, W, 692 + 5 * n, 5) for n in range(LIGHT_CLOUDS)]
    pts += [
        DataPoint(83, "Easy_Setup", Kind.BINARY, W, 752, 15),
        DataPoint(91, "YMDData", Kind.BINARY, W, 767, 4),
        DataPoint(92, "HMSData", Kind.BINARY, W, 771, 4),
        DataPoint(93, "set_brightness_time", Kind.BINARY, W, 775, 2),
        DataPoint(94, "get_scheduled_brightness", Kind.BINARY, W, 777, 9),
        DataPoint(15, "OverTemp", Kind.BOOL, A, 786, 1, bit_offset=0),
        DataPoint(16, "OverCurrent", Kind.BOOL, A, 786, 1, bit_offset=1),
        DataPoint(17, "Fault_Fan", Kind.BOOL, F, 787, 1, bit_offset=0),
        DataPoint(18, "Fault_UART", Kind.BOOL, F, 787, 1, bit_offset=1),
    ]
    return Schema(product_key, name, tuple(pts))


# product key -> (schema, tested on real hardware)
PRODUCTS: dict[str, tuple[Schema, bool]] = {
    s.product_key: (s, tested)
    for s, tested in (
        (_wavemaker("54114ccdac1e41c0bb17e222887c07ba", "Wavemaker (WiFi + BLE)", clock=True), True),
        (_wavemaker("1d8c63eaccac4205b92c84d77d5a08fb", "Wavemaker (keeps time)", clock=True), False),
        (_wavemaker("f0d844ab0d4947ac9527a286160bc705", "Wavemaker (no clock)", clock=False), False),
        (_coral_light("b9abf138966f4c2fb444820bf5e8318c", "Coral light (multi-channel, WiFi + BLE)"), True),
    )
}


def schema_for(product_key: str) -> Schema | None:
    entry = PRODUCTS.get(product_key)
    return entry[0] if entry else None
