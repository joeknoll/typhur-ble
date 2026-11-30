"""Config flow for Typhur bases, including Bluetooth auto-discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from bleak.exc import BleakError
import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
    async_last_service_info,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import base_temperature_unit, default_temperature_unit
from .const import (
    ADVERTISED_SERVICE_UUID,
    CONF_MODEL,
    CONF_PAIRED,
    CONF_TEMPERATURE_UNIT,
    CONF_USER_ID,
    DOMAIN,
    UNIT_CELSIUS,
    UNIT_FAHRENHEIT,
    GENERIC_NAME_PREFIXES,
    LOCAL_NAME_PREFIXES,
)
from .device import PairingNotConfirmed, TyphurBase
from .protocol import APPLIANCE_TYPES, MODEL_NAMES, model_from_name, parse_advertisement

_LOGGER = logging.getLogger(__name__)


class BaseNotFound(BleakError):
    """No Bluetooth adapter or proxy can currently reach the base."""


def is_typhur(info: BluetoothServiceInfoBleak) -> bool:
    """Match a base's advertisement; mirrors the manifest.json matchers.

    Typhur air fryers and ovens use the same advertisement format, so they
    are excluded by their advertised device type.
    """
    advertisement = parse_advertisement(info.manufacturer_data)
    if advertisement is not None and advertisement.device_type in APPLIANCE_TYPES:
        return False
    name = info.name or ""
    if name.startswith(LOCAL_NAME_PREFIXES):
        return True
    service_uuids = {uuid.lower() for uuid in info.service_uuids}
    return name.startswith(GENERIC_NAME_PREFIXES) and ADVERTISED_SERVICE_UUID in service_uuids


def detect_model(info: BluetoothServiceInfoBleak) -> str | None:
    advertisement = parse_advertisement(info.manufacturer_data)
    if advertisement and advertisement.model:
        return advertisement.model
    return model_from_name(info.name)


def device_title(info: BluetoothServiceInfoBleak) -> str:
    model = detect_model(info)
    suffix = info.address.replace(":", "")[-4:]
    if model in MODEL_NAMES:
        return f"Typhur {MODEL_NAMES[model]} {suffix}"
    name = (info.name or "").strip()
    # Some stacks report the MAC address as the name when there is none.
    if name and name.replace("-", ":").upper() != info.address.upper():
        return name if name.lower().startswith("typhur") else f"Typhur {name}"
    return f"Typhur {suffix}"


class TyphurConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a base, pairing it while the dialog is open.

    Pairing needs someone to tap OK on the base, so it happens in the
    dialog, with a progress step telling them when. A reauth flow does the
    same for a configured base that has lost its pairing.
    """

    VERSION = 1

    def __init__(self) -> None:
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered: dict[str, BluetoothServiceInfoBleak] = {}
        # The base being paired.
        self._address: str | None = None
        self._title: str | None = None
        self._model: str | None = None
        self._user_id: str | None = None
        self._pair_task: asyncio.Task[dict[str, Any]] | None = None
        self._pair_data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return TyphurOptionsFlow()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """A base was found automatically through a manifest Bluetooth matcher."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        if not is_typhur(discovery_info):
            return self.async_abort(reason="not_supported")
        self._discovery_info = discovery_info
        self.context["title_placeholders"] = {"name": device_title(discovery_info)}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._discovery_info is not None
        title = device_title(self._discovery_info)
        if user_input is not None:
            return await self._async_start_pairing(self._discovery_info)
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm", description_placeholders={"name": title}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manual setup: pick from bases currently in range."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            return await self._async_start_pairing(self._discovered[address])

        configured = self._async_current_ids(include_ignore=False)
        for info in async_discovered_service_info(self.hass, connectable=True):
            if info.address in configured or info.address in self._discovered:
                continue
            if is_typhur(info):
                self._discovered[info.address] = info

        if not self._discovered:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {
                            addr: f"{device_title(info)} ({addr})"
                            for addr, info in self._discovered.items()
                        }
                    )
                }
            ),
        )


    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """A configured base needs pairing again (for example after a factory reset)."""
        entry = self._get_reauth_entry()
        self._address = entry.data[CONF_ADDRESS]
        self._title = entry.title
        self._model = entry.data.get(CONF_MODEL)
        self._user_id = entry.data.get(CONF_USER_ID)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_pair()
        return self.async_show_form(
            step_id="reauth_confirm", description_placeholders={"name": self._title or ""}
        )

    # -- pairing -----------------------------------------------------------

    async def _async_start_pairing(self, info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        self._address = info.address
        self._title = device_title(info)
        self._model = detect_model(info)
        return await self.async_step_pair()

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect and pair while showing what to do at the base."""
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(
                self._async_pair(), f"typhur pair {self._address}"
            )
        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action="pair",
                progress_task=self._pair_task,
                description_placeholders={"name": self._title or ""},
            )
        task, self._pair_task = self._pair_task, None
        try:
            self._pair_data = task.result()
        except PairingNotConfirmed:
            return self.async_show_progress_done(next_step_id="not_confirmed")
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: pairing failed: %r", self._address, err)
            return self.async_show_progress_done(next_step_id="cannot_connect")
        except Exception:
            _LOGGER.exception("%s: unexpected error while pairing", self._address)
            return self.async_show_progress_done(next_step_id="cannot_connect")
        return self.async_show_progress_done(next_step_id="finish")

    async def _async_pair(self) -> dict[str, Any]:
        assert self._address is not None
        ble_device = async_ble_device_from_address(self.hass, self._address, connectable=True)
        if ble_device is None:
            raise BaseNotFound(f"{self._address} is not in range")
        base = TyphurBase(
            self._address,
            self._title or self._address,
            user_id=self._user_id,
            model=self._model,
            temperature_unit="C" if default_temperature_unit(self.hass) == UNIT_CELSIUS else "F",
        )
        base.set_ble_device(ble_device)
        if info := async_last_service_info(self.hass, self._address, connectable=True):
            base.set_advertisement(parse_advertisement(info.manufacturer_data))
        try:
            await base.connect(pair=True)
        finally:
            await base.disconnect()
        data: dict[str, Any] = {CONF_PAIRED: base.paired}
        if base.user_id:
            data[CONF_USER_ID] = base.user_id
        if base.model:
            data[CONF_MODEL] = base.model
        return data

    def _retry_menu(self, step_id: str) -> ConfigFlowResult:
        options = ["pair"] if self.source == SOURCE_REAUTH else ["pair", "skip"]
        return self.async_show_menu(
            step_id=step_id,
            menu_options=options,
            description_placeholders={"name": self._title or ""},
        )

    async def async_step_not_confirmed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._retry_menu("not_confirmed")

    async def async_step_cannot_connect(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self._retry_menu("cannot_connect")

    async def async_step_skip(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the base now; Home Assistant asks to pair it once it's reachable."""
        self._pair_data = {}
        return await self.async_step_finish()

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data_updates=self._pair_data
            )
        assert self._address is not None
        data: dict[str, Any] = {CONF_ADDRESS: self._address}
        if self._model:
            data[CONF_MODEL] = self._model
        data.update(self._pair_data)
        return self.async_create_entry(title=self._title or self._address, data=data)

    @callback
    def async_remove(self) -> None:
        """The dialog was closed: stop pairing and drop the connection."""
        if self._pair_task is not None and not self._pair_task.done():
            self._pair_task.cancel()


class TyphurOptionsFlow(OptionsFlow):
    """Choose the unit the base's own display uses."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = (
            UNIT_CELSIUS
            if base_temperature_unit(self.hass, self.config_entry) == "C"
            else UNIT_FAHRENHEIT
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TEMPERATURE_UNIT, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=[UNIT_FAHRENHEIT, UNIT_CELSIUS],
                            translation_key=CONF_TEMPERATURE_UNIT,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )
