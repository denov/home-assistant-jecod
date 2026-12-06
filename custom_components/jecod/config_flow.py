# SPDX-License-Identifier: AGPL-3.0-or-later
"""Set up one Jecod device, found over Bluetooth by the Gizwits service its module advertises."""

from __future__ import annotations

from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import callback
import voluptuous as vol

from .const import CONF_ADDRESS, CONF_PRODUCT_KEY, CONF_STAY_CONNECTED, DOMAIN
from .gizwits import SERVICE_UUID, parse_advert
from .products import PRODUCTS
from .sealight import CoralLight

ADVERT_TIMEOUT_SECONDS = 30


def _found(info: bluetooth.BluetoothServiceInfoBleak) -> tuple[str, str] | None:
    """(product key, title) of a Jecod device this integration knows, from its advert."""
    if SERVICE_UUID not in info.service_uuids:
        return None
    adv = parse_advert(info.manufacturer_data)
    if adv is None or adv.product_key not in PRODUCTS:
        return None
    schema = PRODUCTS[adv.product_key][0]
    kind = "Coral light" if CoralLight.supports(schema) else "Wavemaker"
    return adv.product_key, f"Jecod {kind} {adv.wifi_mac[-5:].replace(':', '')}"


def _unique_id(address: str) -> str:
    return address.lower()


class JecodConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._found: dict[str, tuple[str, str]] = {}  # address -> (product key, title)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> JecodOptionsFlow:
        return JecodOptionsFlow()

    async def async_step_bluetooth(self, discovery_info: bluetooth.BluetoothServiceInfoBleak) -> ConfigFlowResult:
        found = _found(discovery_info)
        if found is None and parse_advert(discovery_info.manufacturer_data) is None:
            # a passive scan sees only the service; the product key is in the scan response
            try:
                info = await bluetooth.async_process_advertisements(
                    self.hass,
                    lambda i: parse_advert(i.manufacturer_data) is not None,
                    bluetooth.BluetoothCallbackMatcher(address=discovery_info.address),
                    bluetooth.BluetoothScanningMode.ACTIVE,
                    ADVERT_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                return self.async_abort(reason="no_scan_response")
            found = _found(info)
        if found is None:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(_unique_id(discovery_info.address))
        self._abort_if_unique_id_configured()
        self._found = {discovery_info.address: found}
        self.context["title_placeholders"] = {"name": found[1]}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        address, (key, title) = next(iter(self._found.items()))
        if user_input is not None:
            return self.async_create_entry(title=title, data={CONF_ADDRESS: address, CONF_PRODUCT_KEY: key})
        self._set_confirm_only()
        return self.async_show_form(step_id="confirm", description_placeholders={"name": title, "address": address})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            key, title = self._found[address]
            await self.async_set_unique_id(_unique_id(address))
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=title, data={CONF_ADDRESS: address, CONF_PRODUCT_KEY: key})
        configured = {e.unique_id for e in self._async_current_entries()}
        seen = 0
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            if (found := _found(info)) is None:
                continue
            seen += 1
            if _unique_id(info.address) not in configured:
                self._found[info.address] = found
        if not self._found:
            return self.async_abort(reason="all_configured" if seen else "no_devices_found")
        options = {address: f"{title} ({address})" for address, (_key, title) in self._found.items()}
        schema = vol.Schema({vol.Required(CONF_ADDRESS): vol.In(options)})
        return self.async_show_form(step_id="user", data_schema=schema)


class JecodOptionsFlow(OptionsFlowWithReload):
    """Per device: hold its Bluetooth connection, or let go when idle (the default, so the Jecod
    app can connect too). The device is reloaded when this changes."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        schema = vol.Schema({vol.Required(CONF_STAY_CONNECTED, default=False): bool})
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options)
        )
