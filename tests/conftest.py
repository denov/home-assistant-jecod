"""Home Assistant test setup: a fake pump or light where the coordinator connects to the device."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from bleak.exc import BleakError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jecod import client as client_mod, sealight as sealight_mod
from custom_components.jecod.const import CONF_ADDRESS, CONF_PRODUCT_KEY, DOMAIN
from custom_components.jecod.gizwits import Action, Cmd, encode_frame

from .fake_light import LIGHT_KEY, FakeLight
from .fake_pump import PUMP_KEY, FakePump

pytest_plugins = "pytest_homeassistant_custom_component"

MOD = "custom_components.jecod.coordinator"
PUMP_ADDRESS = "F8:5B:1B:12:34:57"
LIGHT_ADDRESS = "14:C1:9F:65:43:22"


@pytest.fixture(autouse=True)
def no_quiet_wait(monkeypatch):
    monkeypatch.setattr(client_mod, "QUIET_AFTER_WRITE", 0)
    monkeypatch.setattr(sealight_mod, "QUERY_POLL", 0.01)
    monkeypatch.setattr(sealight_mod, "QUERY_SETTLE", 0.2)
    monkeypatch.setattr(sealight_mod, "PROGRAM_SETTLE", 0)


class Connection:
    """One open connection to a fake device, as bleak's client."""

    def __init__(self, ble: Ble, fake: FakePump, on_disconnect) -> None:
        self.ble = ble
        self.fake = fake
        self.connected = True
        self._on_disconnect = on_disconnect

    @property
    def mtu_size(self) -> int:
        return self.fake.mtu_size

    async def start_notify(self, char, callback, **_kw) -> None:
        await self.fake.start_notify(char, callback)

    async def stop_notify(self, char) -> None:
        await self.fake.stop_notify(char)

    async def write_gatt_char(self, char, data, response=None) -> None:
        if not self.connected:
            raise BleakError("not connected")
        await self.fake.write_gatt_char(char, data, response)

    async def disconnect(self) -> None:
        self.ble.disconnects += 1
        self.connected = False

    def drop(self) -> None:
        self.connected = False
        self._on_disconnect(self)


class Ble:
    """Where `establish_connection` finds the fake devices, by address."""

    def __init__(self) -> None:
        self.fakes: dict[str, FakePump] = {}
        self.connections: dict[str, Connection] = {}
        self.in_range = True
        self.connects = 0
        self.disconnects = 0

    @property
    def fake(self) -> FakePump:
        """The first device set up."""
        return next(iter(self.fakes.values()))

    @property
    def connected(self) -> bool:
        return any(c.connected for c in self.connections.values())

    async def establish(self, _cls, device, _name, *, disconnected_callback=None, **_kw) -> Connection:
        if not self.in_range:
            raise BleakError("device not answering")
        self.connects += 1
        conn = Connection(self, self.fakes[device.address], disconnected_callback)
        self.connections[device.address] = conn
        return conn

    def drop(self) -> None:
        """Every device goes out of range."""
        for conn in self.connections.values():
            if conn.connected:
                conn.drop()

    def report(self, status: bytes | None = None) -> None:
        """The first device pushes its status (as it does when a button on it is pressed)."""
        if status is not None:
            self.fake.status = status
        self.fake._send(encode_frame(Cmd.REPORT, bytes([Action.REPORT]) + self.fake.status))


@pytest.fixture
def ble():
    b = Ble()

    def ble_device(_hass, address, **_kw):
        return SimpleNamespace(address=address) if b.in_range else None

    with (
        patch(f"{MOD}.establish_connection", b.establish),
        patch(f"{MOD}.bluetooth.async_ble_device_from_address", ble_device),
        patch("homeassistant.loader.Integration.dependencies", []),
    ):
        yield b


async def setup_device(
    hass, ble: Ble, fake: FakePump, key: str, address: str, title: str, options: dict | None = None
) -> MockConfigEntry:
    ble.fakes[address] = fake
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=address.lower(),
        data={CONF_ADDRESS: address, CONF_PRODUCT_KEY: key},
        options=options or {},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def pump(hass, enable_custom_integrations, ble) -> MockConfigEntry:
    return await setup_device(hass, ble, FakePump(), PUMP_KEY, PUMP_ADDRESS, "Jecod Wavemaker 3456")


@pytest.fixture
async def light(hass, enable_custom_integrations, ble) -> MockConfigEntry:
    return await setup_device(hass, ble, FakeLight(), LIGHT_KEY, LIGHT_ADDRESS, "Jecod Coral light 4321")


def entity_id(hass, entry: MockConfigEntry, platform: str, key: str = "main") -> str:
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")
    assert found, f"no {platform} {key}"
    return found
