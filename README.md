# Home Assistant Jecod / Jebao

Brought to you by [Fullstack Systems](https://fullstacksystems.com/).

<a href="https://www.buymeacoffee.com/denov"><img src="https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20coffee&emoji=&slug=denov&button_colour=FFDD00&font_colour=000000&font_family=Bree&outline_colour=000000&coffee_colour=ffffff" alt="Buy me a coffee" height="40"></a>

Local Bluetooth control of Jecod (Jebao) wavemaker pumps and coral lights from Home Assistant. Everything the Jecod app does over Bluetooth is here: manual modes, schedules, feed pauses, linked pumps, the light's channels, programs, presets, clouds, moonlight, acclimation and the schedule preview. No Jecod cloud account is needed.

The devices use a Gizwits Wi-Fi/Bluetooth module. This integration talks to it over Bluetooth, the way the app does when the phone is next to the tank.

![A Reef tank dashboard in Home Assistant: the wavemaker's activity, wave pattern (Classic, M1), flow and wave frequency sliders, feed pause, program, schedule and fault; the coral light's brightness, mode, blue, sapphire blue, UV and cool white sliders, clouds, acclimation, program points and night moonlight](https://raw.githubusercontent.com/denov/home-assistant-jecod/main/docs/images/dashboard.png)

## Supported devices

| Device | Product key | Status |
| --- | --- | --- |
| Wavemaker (Wi-Fi + BLE, keeps time) | `54114ccdac1e41c0bb17e222887c07ba` | tested |
| Coral light (multi-channel, Wi-Fi + BLE) | `b9abf138966f4c2fb444820bf5e8318c` | tested |
| Wavemaker (keeps time) | `1d8c63eaccac4205b92c84d77d5a08fb` | untested |
| Wavemaker (no clock) | `f0d844ab0d4947ac9527a286160bc705` | untested |

The product key is in each device's Bluetooth advert, so Home Assistant knows what it found before connecting. Other Jecod products show up as "not supported"; a debug log or diagnostics download from one is what's needed to add it.

## Features

### Wavemaker

- **Power**, **Feed pause** (with its length) and **Program** (follow the 24-hour schedule) switches.
- **Wave pattern**, numbered as on the pump's controller:

  | Display | Pattern | In actions and slots |
  | --- | --- | --- |
  | M1 | Classic pulse | `classic` |
  | M2 | Sine wave | `sine` |
  | M3 | Constant | `constant` |
  | M4 | Random | `random` |
  | M5 | Classic cross-flow (the app's pulse tide) | `cross_flow` |

  M5 runs and pauses in turns of about 30 seconds. A weak power supply can show Er05 for a moment as the motor restarts.
- **Flow** and **Wave frequency**. Wave frequency is the app's name, but it sets the length of each wave: a higher value gives slower, longer waves, and in classic stronger pulses.
- **Linkage**: independent, master of linked pumps, or slave following a master.
- Sensors: what the pump is doing (**Activity**), the flow it runs at now, the **Schedule** (its slots as attributes) and **Fault**, shown with the code on the pump's display (Er01 overcurrent, Er03 no load, Er04 locked rotor, Er05 undervoltage). A **Problem** binary sensor turns on with any fault.

The controller's display shows `Fd` and the minutes during a feed pause (`M1 Fd01`). The pump ends the pause itself and goes back to what it was doing. In a schedule gap it stops and shows the last slot's pattern with flow 0 (`M4 F000`).

![The wavemaker's device page in Home Assistant: its controls (feed pause, flow, linkage, power, program, wave frequency, wave pattern), sensors (activity, current flow, fault, problem, schedule slots) and configuration](https://raw.githubusercontent.com/denov/home-assistant-jecod/main/docs/images/pump.png)

### Coral light

- A **light** entity: on/off, and brightness that scales the current colour mix.
- A slider per channel: blue, sapphire blue, purple, UV, cool white, red, green, warm white, moonlight. Moving one switches the light to manual.
- **Colour temperature** (8000–23000 K) and its power, as in the app.
- **Mode**: manual, schedule or paused. **Pause** and **Resume** buttons, with a **Pause duration** setting (1–120 minutes).
- Switches for **Clouds**, **Night moonlight**, **Moon cycle** and **Acclimation**, with their levels and days as settings.
- **Play light show** and **Stop light show** buttons. The show plays the program over a whole day in about 3 minutes, as in the app, then the schedule carries on. It only runs while the schedule does, and while it plays the light keeps reporting its schedule levels.
- **Acclimation** scales the schedule's output, starting at its start brightness and stepping up each midnight until it reaches the full program after the set number of days. Turning it on starts again from the first day. The schedule preview shows the program without it.
- **Program points** sensor: the program, the easy setup (sunrise, sunset, ramp, daytime levels) and the cloud periods as attributes, in the format the actions take.

Both set their clocks to Home Assistant's time when the integration starts and every 6 hours, since they run their schedules by them. A **Set clock** button does it now.

![The coral light's device page in Home Assistant: the light, a slider per channel, colour temperature, mode, clouds, moon cycle, night moonlight, acclimation, pause, resume and light show buttons, sensors and configuration](https://raw.githubusercontent.com/denov/home-assistant-jecod/main/docs/images/light.png)

### Actions

| Action | What it does |
| --- | --- |
| `jecod.set_pump_manual` | Pattern (M1–M5), flow, frequency, optionally as master |
| `jecod.set_pump_slave` | Follow a master pump, with this pump's own flow |
| `jecod.start_pump_program` | Run the schedule, optionally as master |
| `jecod.feed_pump` | Feed pause for some minutes |
| `jecod.set_pump_schedule` | Replace the schedule (up to 48 slots, including feed slots) |
| `jecod.set_light_levels` | Manual with these channel levels (or `all`) |
| `jecod.set_light_colour_temperature` | Manual by colour temperature and power |
| `jecod.pause_light` | Pause for some minutes |
| `jecod.set_light_easy_setup` | Sunrise, sunset, ramp and daytime levels; the light rebuilds its program from them |
| `jecod.set_light_program` | Replace the program (up to 24 points, by channels or by colour temperature) |
| `jecod.add_light_point` / `jecod.remove_light_point` | Edit one point, as the app does |
| `jecod.apply_light_preset` | The app's SPS, LPS and mixed presets |
| `jecod.set_light_clouds` | Cloud periods (up to 12) and cloud mode |
| `jecod.preview_light_program` | What the program gives at a time of day, per channel, before acclimation (returns the levels) |

Each takes one or more devices. A pump schedule, for example:

```yaml
action: jecod.set_pump_schedule
data:
  device_id: <your pump>
  slots:
    - {start: "08:00", end: "12:00", mode: random, flow: 60, frequency: 50}
    - {start: "12:00", end: "18:00", mode: cross_flow, flow: 70, frequency: 30}
    - {start: "18:00", end: "18:30", mode: feed, feed_minutes: 10}
```

Times no slot covers stop the pump. A light program:

```yaml
action: jecod.set_light_program
data:
  device_id: <your light>
  points:
    - {time: "09:00", blue: 30, uv: 10}
    - {time: "13:00", blue: 80, sapphire_blue: 60, uv: 40, cool_white: 30}
    - {time: "17:00", kelvin: 12000, power: 40}
```

The light only takes program changes while it runs its schedule, so program actions start it (and restart it, so the new program takes effect at once). With `run: false` a light that was in manual goes back to manual with the levels it had.

## More for your reef tank

- **[Neptune Apex](https://github.com/denov/home-assistant-apex-neptune)**: your Apex controller in Home Assistant, read on your local network: probes, outputs, Trident results, dosing, feed cycles and alarms. With both installed, an automation can turn on **Feed pause** whenever an Apex feed cycle starts.
- **[EcoTech Mobius](https://github.com/denov/home-assistant-ecotech-mobius)**: Radion lights and VorTech and Vectra pumps in Home Assistant, read locally over Bluetooth, with tank-wide Feed mode, All Off and All On.
- **[TV Panel](https://github.com/denov/home-assistant-tv-panel)**: Home Assistant on an Android TV's home screen: live chips under the clock, and full screens for the reef tank, weather, cameras, solar, thermostats and air quality, opened from the remote, by automations or by voice.

## Requirements

- Home Assistant 2026.10 or newer.
- Bluetooth near the pump or light: an ESPHome Bluetooth proxy (recommended) or the Home Assistant host's own adapter.

### ESPHome Bluetooth proxy

A Gizwits status frame is up to 800 bytes, which the module sends as one burst of Bluetooth notifications. A proxy with ESPHome's default network send buffer drops part of the burst, and reads have to be retried. Raise the buffer in the proxy's configuration:

```yaml
esp32:
  framework:
    type: esp-idf
    sdkconfig_options:
      CONFIG_LWIP_TCP_SND_BUF_DEFAULT: "17280"

esp32_ble_tracker:
  scan_parameters:
    active: true

bluetooth_proxy:
  active: true
```

`proxy/jecod-proxy.example.yaml` is a complete example; copy `proxy/secrets.example.yaml` to `secrets.yaml` next to it and fill it in.

### The Jecod app and Home Assistant

The module takes one Bluetooth connection at a time. Home Assistant connects to read and to send commands, and lets go after 15 seconds idle, so the app can connect between polls (every minute). The app can also reach the devices over Wi-Fi through the Jecod cloud, which this integration doesn't touch.

If Home Assistant is the only thing controlling a device, turn on **Stay connected** in its settings (**Settings** → **Devices & services** → **Jecod / Jebao** → the device's **⚙ Configure**). Home Assistant then holds the connection: commands take under a second instead of about three, and a dropped connection is made again at once. The Jecod app can't connect over Bluetooth meanwhile, and each device kept connected takes one of the Bluetooth proxy's connection slots (3 by default; ESPHome's `bluetooth_proxy: connection_slots:` raises it).

### Security

The devices don't protect their Bluetooth connection: the module gives its passcode to whatever connects and asks for it. So anyone in Bluetooth range of a pump or light (or with a Bluetooth proxy in range) can control it, or hold its one connection and keep Home Assistant out. That's the hardware; an integration can't change it. This one doesn't store the passcode, and keeps it out of debug logs and diagnostics.

The example proxy configuration opens a fallback hotspot when the proxy can't reach your Wi-Fi. Its setup page can change the Wi-Fi settings and take a firmware upload, so give it a password of its own (`fallback_password`); the build refuses the example's placeholder.

## Installation

### HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=denov&repository=home-assistant-jecod&category=Integration)

1. In HACS, open **⋮** → **Custom repositories**, add `https://github.com/denov/home-assistant-jecod` as type **Integration**.
1. Download **Jecod / Jebao** and restart Home Assistant.
1. Home Assistant offers each pump and light under **Settings** → **Devices & services** once it's in Bluetooth range. You can also add the integration from there and pick a device.

### Manual

Copy `custom_components/jecod` into the `custom_components` folder of your Home Assistant configuration, restart, and set it up from the UI.

## Reporting issues

Include the integration and Home Assistant versions, the device (its product key is on its device page as the model id), and how Home Assistant reaches it (which proxy board, or a local adapter). Attach the device's diagnostics (**⋮** → **Download diagnostics** on its device page) and a debug log:

```yaml
logger:
  logs:
    custom_components.jecod: debug
```

## Without Home Assistant

The library in `custom_components/jecod` (`client.py`, `pump.py`, `sealight.py`) doesn't import Home Assistant: it takes any connected bleak client. `tools/jecod_cli.py` drives devices through an ESPHome proxy from the command line (`pip install bleak-esphome habluetooth`). Give the proxy with `--proxy` or `JECOD_PROXY`, and its API key with `JECOD_KEY` (or keep it in `proxy/jecod-proxy.yaml`):

```sh
export JECOD_PROXY=<proxy IP> JECOD_KEY=<proxy API key>
python tools/jecod_cli.py scan
python tools/jecod_cli.py status <address>
python tools/jecod_cli.py pump <address> manual cross_flow 60 50
python tools/jecod_cli.py light <address> manual blue=40 uv=20
python tools/jecod_cli.py light <address> help
```

## Development

```sh
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest
```

The tests run the integration and the library against fake devices that follow the firmware rules found on the real pump and light.

See `CONTRIBUTING.md` before sending a change.

## License

This project is licensed under the **GNU Affero General Public License v3.0 or later**
(**AGPL-3.0-or-later**). See `LICENSE`.

### Commercial use

Commercial use is allowed under AGPL if you comply with its requirements (including
providing corresponding source to users who interact with the software over a network).

If you want to use this project without AGPL obligations, a **commercial license**
is available—see `COMMERCIAL_LICENSE.md`.

Jecod (Jebao) and Gizwits aren't affiliated with this project; see `NOTICE`.
