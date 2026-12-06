"""Setting a device up: from Bluetooth discovery, or picked from the devices in range."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.jecod.const import CONF_ADDRESS, CONF_PRODUCT_KEY, DOMAIN
from custom_components.jecod.gizwits import SERVICE_UUID

from .fake_light import LIGHT_KEY
from .fake_pump import PUMP_KEY

MOD = "custom_components.jecod.config_flow"

# manufacturer data as bleak gives it, from the real devices' adverts
PUMP_ADVERT = {0xF806: bytes.fromhex("5b1b123456"), 0x5410: bytes.fromhex("114ccdac1e41c0bb17e222887c07ba0109")}
LIGHT_ADVERT = {0x1406: bytes.fromhex("c19f654321"), 0xB910: bytes.fromhex("abf138966f4c2fb444820bf5e8318c0101")}
OTHER_ADVERT = {0x1406: bytes.fromhex("c19f654321"), 0x0010: bytes(17)}  # a Gizwits product we don't know


def info(address: str, manufacturer_data: dict[int, bytes]):
    return SimpleNamespace(
        address=address,
        name="XPG-GAgent",
        rssi=-70,
        manufacturer_data=manufacturer_data,
        service_uuids=[SERVICE_UUID],
        service_data={},
        source="local",
        connectable=True,
    )


@pytest.fixture(autouse=True)
def setup(enable_custom_integrations):
    with (
        patch("homeassistant.loader.Integration.dependencies", []),
        patch("custom_components.jecod.async_setup_entry", return_value=True),
    ):
        yield


async def test_discovered_light_is_confirmed_and_set_up(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "bluetooth"}, data=info("14:C1:9F:65:43:22", LIGHT_ADVERT)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Jecod Coral light 4321"
    assert result["data"] == {CONF_ADDRESS: "14:C1:9F:65:43:22", CONF_PRODUCT_KEY: LIGHT_KEY}
    assert result["result"].unique_id == "14:c1:9f:65:43:22"


async def test_unknown_product_is_not_supported(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "bluetooth"}, data=info("14:C1:9F:65:43:22", OTHER_ADVERT)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_a_device_set_up_already_aborts(hass):
    MockConfigEntry(domain=DOMAIN, unique_id="f8:5b:1b:12:34:57").add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "bluetooth"}, data=info("F8:5B:1B:12:34:57", PUMP_ADVERT)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_discovery_waits_for_the_scan_response(hass):
    passive = info("14:C1:9F:65:43:22", {})

    async def scan(*_a, **_k):
        return info("14:C1:9F:65:43:22", LIGHT_ADVERT)

    with patch(f"{MOD}.bluetooth.async_process_advertisements", scan):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "bluetooth"}, data=passive)
    assert result["step_id"] == "confirm"


async def test_user_picks_from_devices_in_range(hass):
    MockConfigEntry(domain=DOMAIN, unique_id="f8:5b:1b:12:34:57").add_to_hass(hass)
    seen = [
        info("F8:5B:1B:12:34:57", PUMP_ADVERT),  # set up already
        info("14:C1:9F:65:43:22", LIGHT_ADVERT),
        info("AA:BB:CC:DD:EE:FF", OTHER_ADVERT),  # not ours
    ]
    with patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: seen):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    options = result["data_schema"].schema[CONF_ADDRESS].container
    assert list(options) == ["14:C1:9F:65:43:22"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ADDRESS: "14:C1:9F:65:43:22"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PRODUCT_KEY] == LIGHT_KEY


async def test_user_flow_with_everything_set_up(hass):
    MockConfigEntry(domain=DOMAIN, unique_id="f8:5b:1b:12:34:57").add_to_hass(hass)
    seen = [info("F8:5B:1B:12:34:57", PUMP_ADVERT)]
    with patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: seen):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["reason"] == "all_configured"
    with patch(f"{MOD}.bluetooth.async_discovered_service_info", lambda *_a, **_k: []):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["reason"] == "no_devices_found"


def test_pump_key_is_known():
    from custom_components.jecod.products import PRODUCTS

    assert PUMP_KEY in PRODUCTS
    assert LIGHT_KEY in PRODUCTS
