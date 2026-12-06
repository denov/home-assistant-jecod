# SPDX-License-Identifier: AGPL-3.0-or-later
"""Talk to Jecod gear through an ESPHome Bluetooth proxy, from a machine with no Bluetooth (WSL).

    .venv/bin/python tools/jecod_cli.py scan [--all]
    .venv/bin/python tools/jecod_cli.py gatt   ADDR
    .venv/bin/python tools/jecod_cli.py info   ADDR             hardware info + raw status
    .venv/bin/python tools/jecod_cli.py status ADDR             pump or light state
    .venv/bin/python tools/jecod_cli.py set    ADDR Flow=60 ... raw data point writes (pump or light)
    .venv/bin/python tools/jecod_cli.py watch  ADDR [--for S] [--log F]   changed bytes per report
    .venv/bin/python tools/jecod_cli.py pump   ADDR on|off|manual|feed|nofeed|schedule|program|clock ...
    .venv/bin/python tools/jecod_cli.py light  ADDR ACTION ...  (see `light ADDR help`)

The proxy address comes from --proxy or JECOD_PROXY, and its API key from JECOD_KEY. Without
JECOD_KEY the key is read from proxy/jecod-proxy.yaml (or proxy/secrets.yaml, for a
`!secret`), so it never has to be typed or printed.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import sys
import types

ROOT = Path(__file__).resolve().parents[1]
# Load the integration's HA-free modules as package "jecod", without its __init__.py.
_package = types.ModuleType("jecod")
_package.__path__ = [str(ROOT / "custom_components" / "jecod")]
sys.modules.setdefault("jecod", _package)

from bleak_esphome import APIConnectionManager  # noqa: E402
import habluetooth  # noqa: E402
from habluetooth import BluetoothManager, HaBleakClientWrapper  # noqa: E402
import yaml  # noqa: E402

from jecod.client import GizwitsClient  # noqa: E402
from jecod.device import hhmm  # noqa: E402
from jecod.gizwits import SERVICE_UUID, parse_advert  # noqa: E402
from jecod.products import schema_for  # noqa: E402
from jecod.pump import JecodPump, Pattern, PumpState, ScheduleSlot  # noqa: E402
from jecod.sealight import (  # noqa: E402
    POINT_CHANNELS,
    CloudPeriod,
    CoralLight,
    EasySetup,
    LightPoint,
    LightState,
    Weather,
)


class CliBluetoothManager(BluetoothManager):
    """HA's subclass routes adverts to integrations; here the history is enough."""

    def _discover_service_info(self, service_info) -> None:
        pass


# `key:` under `api: encryption:`, as `!secret NAME`, quoted or bare
_KEY_LINE = re.compile(r"""^\s*key:\s*(?:!secret\s+(\S+)|"([^"]*)"|'([^']*)'|([^\s#]+))""", re.MULTILINE)


def proxy_key(proxy_dir: Path = ROOT / "proxy") -> str | None:
    """The proxy's API key: JECOD_KEY, else the one in jecod-proxy.yaml, given there or as a
    `!secret` from secrets.yaml (as jecod-proxy.example.yaml has it). None without a key."""
    if key := os.environ.get("JECOD_KEY"):
        return key
    config = proxy_dir / "jecod-proxy.yaml"
    if not config.exists() or (m := _KEY_LINE.search(config.read_text())) is None:
        return None
    secret, *given = m.groups()
    if secret is None:
        return next(v for v in given if v is not None) or None
    secrets_file = proxy_dir / "secrets.yaml"
    secrets = yaml.safe_load(secrets_file.read_text()) if secrets_file.exists() else None
    if not isinstance(secrets, dict) or not secrets.get(secret):
        raise SystemExit(f"{config} takes its API key from !secret {secret}, which {secrets_file} doesn't have")
    return str(secrets[secret])


async def setup_proxy(host: str, scan_seconds: float) -> BluetoothManager:
    logging.getLogger("habluetooth.manager").setLevel(logging.CRITICAL)  # no local adapter in WSL
    logging.getLogger("habluetooth.wrappers").setLevel(logging.ERROR)  # "use bleak-retry-connector"
    manager = CliBluetoothManager()
    habluetooth.set_manager(manager)
    await manager.async_setup()
    key = proxy_key()
    if key is None:
        print("no API key (JECOD_KEY or proxy/jecod-proxy.yaml): connecting without encryption", file=sys.stderr)
    conn = APIConnectionManager({"address": host, "noise_psk": key})
    await asyncio.wait_for(conn.start(), 20)
    print(f"connected to proxy {host}, scanning {scan_seconds:.0f}s…", file=sys.stderr)
    await asyncio.sleep(scan_seconds)
    return manager


async def connect(manager: BluetoothManager, address: str) -> HaBleakClientWrapper:
    device = manager.async_ble_device_from_address(address.upper(), True)
    if device is None:
        raise SystemExit(f"{address} not seen as connectable by the proxy")
    ble = HaBleakClientWrapper(device)
    await ble.connect(timeout=30)
    print(f"connected to {address}, mtu={ble.mtu_size}", file=sys.stderr)
    return ble


async def logged_in(manager: BluetoothManager, address: str) -> tuple[HaBleakClientWrapper, GizwitsClient]:
    ble = await connect(manager, address)
    client = GizwitsClient(ble)
    try:
        await client.start()
    except BaseException:
        await ble.disconnect()
        raise
    return ble, client


# -- commands -----------------------------------------------------------------------


def describe(info) -> str:
    md = " ".join(f"mfr[0x{k:04x}]={v.hex()}" for k, v in info.manufacturer_data.items())
    adv = parse_advert(info.manufacturer_data)
    extra = f"\n    product={adv.product_key} wifi={adv.wifi_mac} flags={adv.flags.hex()}" if adv else ""
    return (
        f"{info.address}  rssi={info.rssi:>4}  conn={'Y' if info.connectable else 'n'}  name={info.name!r}"
        f"\n    uuids=[{','.join(info.service_uuids)}] {md}{extra}"
    )


async def cmd_scan(manager: BluetoothManager, args) -> None:
    infos = sorted(manager.async_discovered_service_info(connectable=False), key=lambda i: -i.rssi)
    giz = [i for i in infos if SERVICE_UUID in i.service_uuids]
    shown = infos if args.all or not giz else giz
    print(f"{len(giz)} Gizwits device(s), {len(infos)} devices heard in all:")
    for info in shown:
        print(describe(info))


async def cmd_gatt(manager: BluetoothManager, args) -> None:
    ble = await connect(manager, args.address)
    try:
        for service in ble.services:
            print(f"service {service.uuid}  {service.description}")
            for char in service.characteristics:
                print(f"  char {char.uuid}  handle={char.handle}  [{','.join(char.properties)}]")
                if "read" in char.properties:
                    try:
                        print(f"      value={(await ble.read_gatt_char(char)).hex()}")
                    except Exception as err:
                        print(f"      read failed: {err}")
    finally:
        await ble.disconnect()


async def cmd_info(manager: BluetoothManager, args) -> None:
    ble, client = await logged_in(manager, args.address)
    try:
        print(await client.hardware_info())
        print(f"needs_reset={client.needs_reset}")  # not the passcode: CLI output gets pasted
        status = await client.read_status()
        print(f"status ({len(status)} bytes): {status.hex()}")
        if args.listen:
            client.add_report_listener(lambda s: print(f"report ({len(s)} bytes): {s.hex()}"))
            await asyncio.sleep(args.listen)
    finally:
        await client.stop()
        await ble.disconnect()


def diff_status(old: bytes, new: bytes) -> list[str]:
    """Changed byte runs as `offset+len: old -> new` (hex), for mapping an unknown layout."""
    if len(old) != len(new):
        return [f"length {len(old)} -> {len(new)}"]
    runs, i = [], 0
    while i < len(new):
        if old[i] == new[i]:
            i += 1
            continue
        j = i
        while j < len(new) and (old[j] != new[j] or (j + 1 < len(new) and old[j + 1] != new[j + 1])):
            j += 1
        runs.append(f"@{i}+{j - i}: {old[i:j].hex()} -> {new[i:j].hex()}")
        i = j
    return runs


async def cmd_watch(manager: BluetoothManager, args) -> None:
    """Print what changes in each status report, until Ctrl-C or `--for` seconds."""
    ble, client = await logged_in(manager, args.address)
    try:
        last = await client.read_status()
        print(f"status ({len(last)} bytes): {last.hex()}")
        log = open(args.log, "a") if args.log else None  # noqa: SIM115

        def on_report(status: bytes) -> None:
            nonlocal last
            runs = diff_status(last, status)
            if runs:
                stamp = datetime.now().strftime("%H:%M:%S")
                print(f"{stamp} " + "\n         ".join(runs), flush=True)
                if log:
                    log.write(f"{stamp} {status.hex()}\n")
                    log.flush()
            last = status

        client.add_report_listener(on_report)
        await asyncio.sleep(args.duration or 1e9)
    finally:
        await client.stop()
        await ble.disconnect()


def show(st: PumpState) -> None:
    print(f"  activity  {st.activity}   on={st.on} program={st.program} feeding={st.feeding} linkage={st.linkage.name}")
    print(f"  manual    {st.pattern.display} {st.pattern} flow={st.flow} frequency={st.frequency}")
    print(f"  feed      {st.feed_minutes} min")
    print(
        f"  slot now  mode={st.slot_mode.name} flow={st.slot_flow} frequency={st.slot_frequency}"
        f" pulse_tide={st.slot_pulse_tide} feed={st.slot_feed_minutes}"
    )
    for n, s in enumerate(st.schedule):
        if s is not None:
            what = f"feed {s.flow} min" if s.pattern is None else f"{s.pattern} flow={s.flow} frequency={s.frequency}"
            print(f"  slot {n:02d}   {hhmm(s.start)}-{hhmm(s.end)} {what}")
    print(f"  clock     {st.clock}  (raw {st.raw.get('YMDData', b'').hex()} {st.raw.get('HMSData', b'').hex()})")
    print(f"  faults    {st.faults!r}")


def show_light(st: LightState) -> None:
    levels = " ".join(f"{c}={v}" for c, v in st.channels.items())
    print(f"  mode      {st.mode}  on={st.on}  pause={st.pause_minutes} min  preset={st.preset}")
    print(f"  levels    {levels}")
    print(f"  colour    {st.kelvin} K at power {st.power}")
    if st.easy_setup:
        e = st.easy_setup
        print(
            f"  easy      sunrise {hhmm(e.sunrise)} sunset {hhmm(e.sunset)} ramp {e.ramp} min  "
            + " ".join(f"{c}={v}" for c, v in e.channels.items())
        )
    for point in st.points:
        what = (
            f"{point.kelvin} K power {point.power}"
            if point.control == 2
            else " ".join(f"{c}={v}" for c, v in point.channels.items())
        )
        print(f"  point     {point.time}  {what}  ({point.control.name.lower()})")
    clouds = ", ".join(f"{hhmm(c.start)}-{hhmm(c.end)} {c.weather.name.lower()}" for c in st.cloud_periods) or "none"
    print(f"  clouds    {'on' if st.clouds_on else 'off'}: {clouds}")
    print(
        f"  moon      moonlight {'on' if st.moonlight_on else 'off'} at {st.moonlight_level}%, "
        f"cycle {'on' if st.moon_cycle_on else 'off'} from {st.moon_cycle_start}%"
    )
    accl = "on" if st.acclimation_on else "off"
    print(f"  acclimate {accl}: {st.acclimation_days} days from {st.acclimation_start}%")
    if st.brightness_query_time is not None:
        print(f"  preview   {hhmm(st.brightness_query_time)} -> {st.scheduled_brightness}")
    print(f"  show={st.show}  clock {st.clock} (as last set)  faults {st.faults!r}")


async def with_device(manager: BluetoothManager, args, action, *, want: str | None = None) -> None:
    """Log in, pick the pump or light API by product key, show, act, show again."""
    ble, client = await logged_in(manager, args.address)
    try:
        key = (await client.hardware_info()).product_key
        schema = schema_for(key)
        if schema is None:
            raise SystemExit(f"unknown product {key}")
        if "Color_blue" in schema.by_name:
            device, show_state, kind = await CoralLight.create(client, key), show_light, "light"
            state_of = LightState.from_status
        else:
            device, show_state, kind = await JecodPump.create(client, key), show, "pump"
            state_of = PumpState.from_status
        if want and kind != want:
            raise SystemExit(f"{args.address} is a {kind}, not a {want}")
        client.add_report_listener(lambda s: print(f"  <- report: {getattr(state_of(schema, s), 'mode', '')}"))
        print("before:")
        show_state(device.state)
        if action is not None:
            await action(device)
            await asyncio.sleep(args.listen)
            print("after:")
            show_state(await device.refresh())
    finally:
        await client.stop()
        await ble.disconnect()


async def with_pump(manager: BluetoothManager, args, action) -> None:
    await with_device(manager, args, action, want="pump")


def parse_value(schema, name: str, text: str):
    """Read `text` as the data point's type: hex for binary, true/false for bool, else a number."""
    from jecod.datapoints import Kind

    p = schema.by_name.get(name)
    if p is None:
        raise SystemExit(f"{schema.name} has no data point {name!r}")
    if p.kind is Kind.BINARY:
        return bytes.fromhex(text.removeprefix("0x"))
    if p.kind is Kind.BOOL:
        value = {"true": True, "false": False, "1": True, "0": False}.get(text.lower())
        if value is None:
            raise SystemExit(f"{name} is true or false, not {text!r}")
        return value
    return int(text[2:], 16) if text.lower().startswith("0x") else int(text)


async def cmd_status(manager, args) -> None:
    await with_device(manager, args, None)


async def cmd_set(manager, args) -> None:
    pairs = [item.partition("=")[::2] for item in args.values]

    async def action(device):
        await device.write(**{name: parse_value(device.schema, name, value) for name, value in pairs})

    await with_device(manager, args, action)


def parse_hhmm(text: str) -> int:
    """Minutes after midnight from "HH:MM"."""
    h, m = text.split(":")
    return int(h) * 60 + int(m)


def parse_slot(spec: str) -> ScheduleSlot:
    """HH:MM-HH:MM,PATTERN[,flow[,frequency]]  or  HH:MM-HH:MM,feed[,minutes]
    PATTERN: classic sine constant random cross_flow (M1-M5)"""
    times, mode, *rest = spec.split(",")
    start, end = times.split("-")
    if mode == "feed":
        return ScheduleSlot.feed(parse_hhmm(start), parse_hhmm(end), int(rest[0]) if rest else 1)
    return ScheduleSlot.wave(parse_hhmm(start), parse_hhmm(end), Pattern(mode), *(int(x) for x in rest))


async def cmd_pump(manager, args) -> None:
    a = args.args
    match args.action:
        case "on":
            action = JecodPump.turn_on
        case "off":
            action = JecodPump.turn_off
        case "manual":  # manual PATTERN [flow] [frequency]   PATTERN: classic sine constant random cross_flow
            pattern = Pattern(a[0])
            flow = int(a[1]) if len(a) > 1 else None
            freq = int(a[2]) if len(a) > 2 else None

            async def action(p):
                await p.set_manual(pattern, flow=flow, frequency=freq)
        case "feed":  # feed [minutes]
            minutes = int(a[0]) if a else None

            async def action(p):
                await p.start_feed(minutes)
        case "nofeed":
            action = JecodPump.stop_feed
        case "schedule":  # schedule SLOT ...   (none = clear)
            slots = [parse_slot(s) for s in a]

            async def action(p):
                await p.set_schedule(slots)
        case "program":
            action = JecodPump.start_program
        case "clock":  # clock [YYYY-MM-DDTHH:MM:SS]   (default: now)
            when = datetime.fromisoformat(a[0]) if a else None

            async def action(p):
                await p.set_clock(when)
        case _:
            raise SystemExit(f"unknown pump action {args.action}")
    await with_pump(manager, args, action)


LIGHT_HELP = """light ADDR ACTION ...
  on | off
  manual [CH=N ...]                 manual mode (ends a pause), optionally with levels 0-100
  levels CH=N ...                   change levels (manual mode); CH = blue sapphire_blue purple uv
                                    cool_white red green warm_white moonlight, or all
  ct KELVIN POWER                   colour temperature 8000-23000 K at power 0-100
  schedule                          run the program
  pause MINUTES | resume            pause 1-120 min / end a pause (back to the mode it had)
  easy SUNRISE SUNSET RAMP_MIN [CH=N ...]   quick schedule; the light rebuilds the program
  program [--manual] [POINT ...]    replace the program (none = clear); POINT = HH:MM,CH=N,...
                                    or HH:MM,ct=KELVIN,power=N
  add [--manual] POINT | remove [--manual] HH:MM
  preset N                          apply built-in preset N (0 SPS, 1 LPS, 2 mixed)
  preview HH:MM                     what the program gives at that time
  clouds on|off [HH:MM-HH:MM[,few|cloudy|overcast] ...]
  moonlight on|off [LEVEL] | moon on|off [START]   moonlight / 28-day moon cycle
  acclimation on|off [DAYS [START]] | show play|stop | clock [YYYY-MM-DDTHH:MM:SS]
(--manual: go back to manual afterwards; the program only takes writes while it runs)"""


WEATHER = {"few": Weather.FEW_CLOUDS, "cloudy": Weather.CLOUDY, "overcast": Weather.OVERCAST}


def parse_levels(items: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        name, _, value = item.partition("=")
        if name == "all":
            out.update(dict.fromkeys(POINT_CHANNELS, int(value)))
        else:
            out[name] = int(value)
    return out


def parse_point(spec: str) -> LightPoint:
    when, *rest = spec.split(",")
    fields = parse_levels(rest)
    if "ct" in fields:
        return LightPoint.colour_temperature(parse_hhmm(when), fields["ct"], fields.get("power", 0))
    return LightPoint.at(parse_hhmm(when), **fields)


def on_off(text: str) -> bool:
    if text not in ("on", "off"):
        raise SystemExit(f"on or off, not {text!r}")
    return text == "on"


async def cmd_light(manager, args) -> None:
    a = list(args.args)
    run = "--manual" not in a
    a = [x for x in a if x != "--manual"]
    match args.action:
        case "help":
            print(LIGHT_HELP)
            return
        case "on":
            action = CoralLight.turn_on
        case "off":
            action = CoralLight.turn_off
        case "manual":
            levels = parse_levels(a)

            async def action(light):
                await light.set_manual(**levels)
        case "levels":
            levels = parse_levels(a)

            async def action(light):
                await light.set_levels(**levels)
        case "ct":
            kelvin, power = int(a[0]), int(a[1])

            async def action(light):
                await light.set_colour_temperature(kelvin, power)
        case "schedule":
            action = CoralLight.start_schedule
        case "pause":
            minutes = int(a[0])

            async def action(light):
                await light.pause(minutes)
        case "resume":
            action = CoralLight.resume
        case "easy":
            setup = EasySetup.make(parse_hhmm(a[0]), parse_hhmm(a[1]), int(a[2]), **parse_levels(a[3:]))

            async def action(light):
                await light.set_easy_setup(setup)
        case "program":
            points = [parse_point(s) for s in a]

            async def action(light):
                await light.set_program(points, run=run)
        case "add":
            point = parse_point(a[0])

            async def action(light):
                await light.add_point(point, run=run)
        case "remove":
            minute = parse_hhmm(a[0])

            async def action(light):
                await light.remove_point(minute, run=run)
        case "preset":
            index = int(a[0])

            async def action(light):
                await light.apply_preset(index)
        case "preview":
            minute = parse_hhmm(a[0])

            async def action(light):
                print(f"  {hhmm(minute)} -> {await light.scheduled_brightness(minute)}")
        case "clouds":
            enabled = on_off(a[0])
            periods = []
            for spec in a[1:]:
                times, _, weather = spec.partition(",")
                start, end = times.split("-")
                periods.append(CloudPeriod.between(parse_hhmm(start), parse_hhmm(end), WEATHER[weather or "few"]))

            async def action(light):
                if periods:
                    await light.set_clouds(periods, enabled=enabled)
                else:
                    await light.set_cloud_mode(enabled)
        case "moonlight":
            enabled, level = on_off(a[0]), (int(a[1]) if len(a) > 1 else None)

            async def action(light):
                await light.set_moonlight(enabled, level)
        case "moon":
            enabled, start = on_off(a[0]), (int(a[1]) if len(a) > 1 else None)

            async def action(light):
                await light.set_moon_cycle(enabled, start)
        case "acclimation":
            enabled = on_off(a[0])
            days = int(a[1]) if len(a) > 1 else None
            start = int(a[2]) if len(a) > 2 else None

            async def action(light):
                await light.set_acclimation(enabled, days, start)
        case "show":  # play (the schedule must be running) | stop
            action = CoralLight.play_show if a[0] == "play" else CoralLight.stop_show
        case "clock":
            when = datetime.fromisoformat(a[0]) if a else None

            async def action(light):
                await light.set_clock(when)
        case _:
            raise SystemExit(f"unknown light action {args.action}; try `light ADDR help`")
    await with_device(manager, args, action, want="light")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--proxy", default=os.environ.get("JECOD_PROXY"), help="ESPHome proxy host/IP")
    parser.add_argument("--seconds", type=float, default=8, help="how long to listen for adverts first")
    parser.add_argument("--listen", type=float, default=3, help="seconds to listen for reports after acting")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every frame")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan").add_argument("--all", action="store_true", help="show every device, not just Gizwits")
    for name in ("gatt", "info", "status"):
        sub.add_parser(name).add_argument("address")
    p = sub.add_parser("set", help="write raw data points, e.g. Flow=60 SwitchON=true AutoTime00=08000c00010a0a00")
    p.add_argument("address")
    p.add_argument("values", nargs="+")
    p = sub.add_parser("watch", help="print the bytes that change in each report (any device)")
    p.add_argument("address")
    p.add_argument("--for", dest="duration", type=float, default=0, help="seconds (default: until Ctrl-C)")
    p.add_argument("--log", help="also append every changed status (hex) to this file")
    for name in ("pump", "light"):
        p = sub.add_parser(name, help=f"the app's {name} actions")
        p.add_argument("address")
        p.add_argument("action")
        p.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    if args.verbose:
        logging.getLogger("jecod").setLevel(logging.DEBUG)

    if args.cmd == "light" and args.action == "help":
        print(LIGHT_HELP)
        return
    if not args.proxy:
        parser.error("--proxy (or JECOD_PROXY) is required")
    manager = await setup_proxy(args.proxy, args.seconds)
    commands = {
        "scan": cmd_scan,
        "gatt": cmd_gatt,
        "info": cmd_info,
        "status": cmd_status,
        "set": cmd_set,
        "watch": cmd_watch,
        "pump": cmd_pump,
        "light": cmd_light,
    }
    await commands[args.cmd](manager, args)


if __name__ == "__main__":
    asyncio.run(main())
