# SPDX-License-Identifier: AGPL-3.0-or-later
"""Jecod / Jebao: local Bluetooth control of Jecod wavemaker pumps and coral lights."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import JecodCoordinator
from .entity import JecodConfigEntry
from .services import async_setup_services

PUMP_PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]
LIGHT_PLATFORMS = [*PUMP_PLATFORMS, Platform.LIGHT]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


def _platforms(entry: JecodConfigEntry) -> list[Platform]:
    return LIGHT_PLATFORMS if entry.runtime_data.is_light else PUMP_PLATFORMS


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry) -> bool:
    coordinator = JecodCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, _platforms(entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: JecodConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, _platforms(entry))
