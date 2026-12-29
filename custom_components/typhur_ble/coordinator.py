"""Connection manager tying a TyphurBase to Home Assistant's Bluetooth stack."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import time
from typing import Any

from bleak.exc import BleakError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    DOMAIN,
    RECONNECT_BACKOFF_SECONDS,
    STALE_DATA_SECONDS,
    STATUS_REQUEST_SECONDS,
    WATCHDOG_INTERVAL,
)
from .device import PairingRequired, TyphurBase
from .protocol import MODEL_NAMES, parse_advertisement

_LOGGER = logging.getLogger(__name__)


class TyphurCoordinator:
    """Keeps the base connected whenever it is in range.

    Bases are often switched off or out of range. Setup never fails because
    of that. The coordinator connects when an advertisement is seen and
    reconnects after a drop.

    It never pairs: that needs someone at the base, so when the base asks to
    be paired the coordinator stops and starts a reauth flow, whose dialog
    walks the user through it.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, base: TyphurBase) -> None:
        self.hass = hass
        self.entry = entry
        self.base = base
        self._connect_task: asyncio.Task[None] | None = None
        self._next_attempt = 0.0
        self._stopping = False
        self._warned_connect_failure = False
        self._pairing_required = False

    @callback
    def async_start(self) -> None:
        entry = self.entry
        entry.async_on_unload(self.base.add_listener(self._async_update_device))
        entry.async_on_unload(
            bluetooth.async_register_callback(
                self.hass,
                self._async_handle_advertisement,
                bluetooth.BluetoothCallbackMatcher(address=self.base.address, connectable=True),
                bluetooth.BluetoothScanningMode.ACTIVE,
            )
        )
        entry.async_on_unload(
            async_track_time_interval(self.hass, self._async_watchdog, WATCHDOG_INTERVAL)
        )
        if service_info := bluetooth.async_last_service_info(
            self.hass, self.base.address, connectable=True
        ):
            self._async_use_service_info(service_info)
            self._async_schedule_connect()

    async def async_stop(self) -> None:
        self._stopping = True
        if self._connect_task and not self._connect_task.done():
            self._connect_task.cancel()
        await self.base.disconnect()

    # -- persisted discoveries ---------------------------------------------

    @callback
    def async_save(self, updates: dict[str, Any]) -> None:
        """Persist what the base taught us (user_id, paired, model)."""
        if all(self.entry.data.get(k) == v for k, v in updates.items()):
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, **updates}
        )

    @callback
    def _async_update_device(self) -> None:
        """Fill in model and firmware versions once the base reports them."""
        status = self.base.status
        registry = dr.async_get(self.hass)
        device = next(
            (
                device
                for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id)
                if (DOMAIN, self.base.address) in device.identifiers
            ),
            None,
        )
        if device is None:
            return
        updates: dict[str, str] = {}
        if model := self.base.model:
            name = MODEL_NAMES.get(model, model)
            if device.model != name:
                updates["model"] = name
            if device.model_id != model:
                updates["model_id"] = model
        if status is not None:
            if status.app_version and device.sw_version != status.app_version:
                updates["sw_version"] = status.app_version
            if status.board_version and device.hw_version != status.board_version:
                updates["hw_version"] = status.board_version
        if updates:
            registry.async_update_device(device.id, **updates)

    # -- connecting --------------------------------------------------------

    @callback
    def _async_use_service_info(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        self.base.set_ble_device(service_info.device)
        self.base.set_advertisement(parse_advertisement(service_info.manufacturer_data))

    @callback
    def _async_handle_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        self._async_use_service_info(service_info)
        self._async_schedule_connect()

    @callback
    def _async_schedule_connect(self) -> None:
        if self._stopping or self._pairing_required or self.base.connected:
            return
        if self._connect_task and not self._connect_task.done():
            return
        if time.monotonic() < self._next_attempt:
            return
        self._connect_task = self.entry.async_create_background_task(
            self.hass, self._async_connect(), f"typhur connect {self.base.address}"
        )

    async def _async_connect(self) -> None:
        try:
            await self.base.connect()
        except PairingRequired:
            # Reconnecting can't fix this; the reauth flow pairs and reloads.
            self._pairing_required = True
            _LOGGER.warning(
                "%s: the base needs to be paired with Home Assistant; open the "
                "integration's \"Reconfigure\" prompt to pair it",
                self.base.address,
            )
            self.entry.async_start_reauth(self.hass)
        except Exception as err:
            self._next_attempt = time.monotonic() + RECONNECT_BACKOFF_SECONDS
            # Warn once per failure streak; repeat attempts go to debug so a
            # base that is simply off doesn't flood the log.
            log = _LOGGER.debug if self._warned_connect_failure else _LOGGER.warning
            log(
                "%s: connection failed, retrying in %ss: %r",
                self.base.address,
                RECONNECT_BACKOFF_SECONDS,
                err,
                # Full traceback only for unexpected errors (likely our bug).
                exc_info=not isinstance(err.__cause__ or err, (BleakError, TimeoutError)),
            )
            self._warned_connect_failure = True
        else:
            self._warned_connect_failure = False

    async def _async_watchdog(self, _now: datetime) -> None:
        base = self.base
        if base.busy:
            return
        if base.connected:
            now = time.monotonic()
            last_message = base.last_message_monotonic
            if last_message is not None and now - last_message > STALE_DATA_SECONDS:
                _LOGGER.debug(
                    "%s: no readable data for %ss, reconnecting", base.address, STALE_DATA_SECONDS
                )
                await base.disconnect()
                self._async_schedule_connect()
                return
            last_status = base.last_status_monotonic
            if last_status is None or now - last_status > STATUS_REQUEST_SECONDS:
                try:
                    await base.request_status()
                except BleakError as err:
                    _LOGGER.debug("%s: status request failed: %r", base.address, err)
            return

        if service_info := bluetooth.async_last_service_info(
            self.hass, base.address, connectable=True
        ):
            self._async_use_service_info(service_info)
            self._async_schedule_connect()
