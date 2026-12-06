# SPDX-License-Identifier: AGPL-3.0-or-later
"""Choices: the pump's manual wave pattern (M1-M5), and the light's mode (the app's mode bar)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import JecodCoordinator, local_now
from .entity import JecodConfigEntry, JecodEntity
from .pump import JecodPump, Linkage, Pattern
from .sealight import CoralLight, LightMode

PUMP_PATTERNS = [p.value for p in Pattern]
LINKAGES = [m.name.lower() for m in Linkage]
LIGHT_MODES = [str(LightMode.MANUAL), str(LightMode.SCHEDULE), str(LightMode.PAUSED)]


async def async_setup_entry(hass: HomeAssistant, entry: JecodConfigEntry, async_add_entities: AddEntitiesCallback):
    coordinator = entry.runtime_data
    if coordinator.is_light:
        async_add_entities([LightModeSelect(coordinator)])
    else:
        async_add_entities([PumpPatternSelect(coordinator), PumpLinkageSelect(coordinator)])


def manual_linkage(pump: JecodPump) -> Linkage:
    """A master pump stays master when its manual pattern changes; a slave becomes independent."""
    return Linkage.MASTER if pump.state.linkage == Linkage.MASTER else Linkage.INDEPENDENT


class PumpPatternSelect(JecodEntity, SelectEntity):
    """The manual wave pattern, M1-M5 as on the controller (M5 is classic with pulse tide).
    Choosing one runs it in manual mode (leaving program and feed)."""

    _attr_icon = "mdi:waveform"
    _attr_options = PUMP_PATTERNS

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "pattern")

    @property
    def current_option(self) -> str:
        return self.data.pattern.value

    async def async_select_option(self, option: str) -> None:
        pattern = Pattern(option)
        await self._command(lambda pump: pump.set_manual(pattern, linkage=manual_linkage(pump)))


class PumpLinkageSelect(JecodEntity, SelectEntity):
    """Linked pumps (the app's Linkage): independent, master, or slave following a master.
    A pump running its program keeps running it as independent or master."""

    _attr_icon = "mdi:link-variant"
    _attr_options = LINKAGES

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "linkage")

    @property
    def current_option(self) -> str | None:
        try:
            return Linkage(self.data.linkage).name.lower()
        except ValueError:
            return None

    async def async_select_option(self, option: str) -> None:
        linkage = Linkage[option.upper()]

        async def action(pump: JecodPump) -> None:
            if linkage is Linkage.SLAVE:
                await pump.set_slave()
            elif pump.state.program:
                await pump.start_program(local_now(), master=linkage is Linkage.MASTER)
            else:
                await pump.set_manual(linkage=linkage)

        await self._command(action)


class LightModeSelect(JecodEntity, SelectEntity):
    """Manual, schedule or paused. Paused pauses for the light's Pause duration, after which the
    light goes back to its mode."""

    _attr_icon = "mdi:calendar-sync"
    _attr_options = LIGHT_MODES

    def __init__(self, coordinator: JecodCoordinator) -> None:
        super().__init__(coordinator, "mode")

    @property
    def current_option(self) -> str | None:
        mode = str(self.data.mode)
        return mode if mode in LIGHT_MODES else None

    async def async_select_option(self, option: str) -> None:
        minutes = self.coordinator.pause_minutes

        async def action(light: CoralLight) -> None:
            if option == LightMode.MANUAL:
                await light.set_manual()
            elif option == LightMode.SCHEDULE:
                await light.start_schedule()
            else:
                await light.pause(minutes)

        await self._command(action)
