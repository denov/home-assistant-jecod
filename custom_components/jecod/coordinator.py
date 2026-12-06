# SPDX-License-Identifier: AGPL-3.0-or-later
"""One Jecod device (a wavemaker pump or a coral light): its connection, polls and commands."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
import logging
import time
from typing import Any

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import GizwitsClient, LoginError
from .const import (
    CLOCK_SYNC_HOURS,
    CONF_ADDRESS,
    CONF_PRODUCT_KEY,
    CONF_STAY_CONNECTED,
    DEFAULT_PAUSE_MINUTES,
    IDLE_DISCONNECT_SECONDS,
    SCAN_INTERVAL_SECONDS,
)
from .gizwits import ProtocolError
from .products import schema_for
from .pump import JecodPump, PumpState
from .sealight import CoralLight, LightState

_LOGGER = logging.getLogger(__name__)

CONNECT_ERRORS = (BleakError, TimeoutError, ConnectionError, LoginError, ProtocolError)
type Device = JecodPump | CoralLight
type State = PumpState | LightState


def describe(err: BaseException) -> str:
    """An error's message, or its type when it has none (a bare TimeoutError)."""
    return str(err) or type(err).__name__


def local_now():
    """Wall-clock time where Home Assistant is, without a time zone (what the devices keep)."""
    return dt_util.now().replace(tzinfo=None)


class JecodCoordinator(DataUpdateCoordinator[State]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.address: str = entry.data[CONF_ADDRESS]
        self.product_key: str = entry.data[CONF_PRODUCT_KEY]
        schema = schema_for(self.product_key)
        if schema is None:
            raise ValueError(f"unknown product {self.product_key}")
        self.schema = schema
        self.is_light = CoralLight.supports(schema)
        # hold the connection rather than let go when idle (the Jecod app then can't connect)
        self.stay_connected: bool = entry.options.get(CONF_STAY_CONNECTED, False)
        # one BLE connection, shared by polls and commands
        self._lock = asyncio.Lock()
        self._ble: Any = None
        self.device: Device | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._clock_synced_at: float | None = None
        self._clock_failing = False  # logged once, until a clock write works again
        # set from the light's "Pause duration" number, used by its Pause button
        self.pause_minutes = DEFAULT_PAUSE_MINUTES

    # -- connection --------------------------------------------------------------------

    async def _connect(self) -> Device:
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if ble_device is None:
            raise BleakError(f"{self.address} isn't in range of a Bluetooth adapter or proxy")
        ble = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            self.address,
            disconnected_callback=self._on_disconnect,
            max_attempts=2,
        )
        client = GizwitsClient(ble)
        try:
            await client.start()
        except BaseException:
            await ble.disconnect()
            raise
        device: Device = (CoralLight if self.is_light else JecodPump)(client, self.schema)
        client.add_report_listener(self._on_report)
        self._ble, self.device = ble, device
        return device

    @callback
    def _on_disconnect(self, ble: Any) -> None:
        if ble is not self._ble:
            # a connection already let go (or still logging in): its news can arrive after a new
            # connection is up, and mustn't take that one down
            _LOGGER.debug("%s: an earlier connection closed", self.address)
            return
        _LOGGER.debug("%s: disconnected", self.address)
        device, self._ble, self.device = self.device, None, None
        if device is not None:
            # fail requests waiting for a reply now, rather than when they time out
            self.hass.async_create_task(device.client.stop(), eager_start=True)
        if self.stay_connected:
            # connect again now, not at the next poll or command (the refresh is debounced)
            self.config_entry.async_create_task(self.hass, self.async_request_refresh(), "jecod reconnect")

    @callback
    def _on_report(self, status: bytes) -> None:
        """The device pushes its state when it changes and about every 10 s while connected."""
        try:
            state = self.state_from(status)
        except (ProtocolError, ValueError) as err:
            _LOGGER.debug("%s: bad report: %s", self.address, err)
            return
        self.async_set_updated_data(state)

    def state_from(self, status: bytes) -> State:
        return (LightState if self.is_light else PumpState).from_status(self.schema, status)

    async def _disconnect(self) -> None:
        ble, device = self._ble, self.device
        self._ble = self.device = None
        if device is not None:
            await device.client.stop()
        if ble is not None:
            try:
                await ble.disconnect()
            except BleakError as err:
                _LOGGER.debug("%s: disconnect failed: %s", self.address, err)

    def _cancel_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    def _schedule_idle(self) -> None:
        self._cancel_idle()

        def fire() -> None:
            self.hass.async_create_task(self._idle_disconnect(timer))

        timer = self._idle = self.hass.loop.call_later(IDLE_DISCONNECT_SECONDS, fire)

    async def _idle_disconnect(self, timer: asyncio.TimerHandle) -> None:
        async with self._lock:
            if self._idle is not timer:
                return  # a command took the lock first, used the connection and set a new timer
            self._idle = None
            await self._disconnect()

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[Device]:
        async with self._lock:
            self._cancel_idle()
            device = self.device or await self._connect()
            try:
                yield device
            except CONNECT_ERRORS:
                await self._disconnect()
                raise
            finally:
                if self.device is not None and not self.stay_connected:
                    self._schedule_idle()

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        self._cancel_idle()
        async with self._lock:
            await self._disconnect()

    # -- polls and commands -----------------------------------------------------------

    async def _async_update_data(self) -> State:
        try:
            async with self._session() as device:
                await device.refresh()
                try:
                    await self._sync_clock(device)
                except CONNECT_ERRORS as err:
                    # the read worked, so the entities stay up; the next poll tries the clock again,
                    # over a new connection in case this one has gone bad
                    level = logging.DEBUG if self._clock_failing else logging.WARNING
                    _LOGGER.log(level, "%s: couldn't set the clock: %s", self.address, describe(err))
                    self._clock_failing = True
                    state = device.state
                    await self._disconnect()
                    return state
                return device.state
        except CONNECT_ERRORS as err:
            raise UpdateFailed(f"{self.address}: {describe(err)}") from err

    async def _sync_clock(self, device: Device, *, force: bool = False) -> None:
        """Set the device's clock if it's off (`force`: whatever it says), at most every
        CLOCK_SYNC_HOURS unless forced."""
        synced = self._clock_synced_at
        if not force and synced is not None and time.monotonic() - synced < CLOCK_SYNC_HOURS * 3600:
            return
        if not device.has_clock:
            return
        if force:
            await device.set_clock(local_now())
        else:
            await device.sync_clock(local_now())
        self._clock_synced_at = time.monotonic()
        self._clock_failing = False

    async def async_sync_clock(self) -> None:
        await self.async_command(lambda d: self._sync_clock(d, force=True))

    async def async_command(self, action: Callable[[Any], Awaitable[Any]]) -> Any:
        """Run `action(device)` over the connection, then publish the state it leaves."""
        try:
            async with self._session() as device:
                if device.client.last_status is None:
                    await device.refresh()
                result = await action(device)
                state = device.state
        except CONNECT_ERRORS as err:
            raise HomeAssistantError(f"{self.name}: {describe(err)}") from err
        except ValueError as err:  # the library's checks of what it was asked to set
            raise ServiceValidationError(f"{self.name}: {err}") from err
        self.async_set_updated_data(state)
        return result
