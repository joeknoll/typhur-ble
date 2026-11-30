"""The Typhur thermometer integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant

from .const import (
    BASE_UNITS,
    CONF_MODEL,
    CONF_PAIRED,
    CONF_TEMPERATURE_UNIT,
    CONF_USER_ID,
    UNIT_CELSIUS,
    UNIT_FAHRENHEIT,
)
from .coordinator import TyphurCoordinator
from .device import TyphurBase

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]

type TyphurConfigEntry = ConfigEntry[TyphurCoordinator]


def default_temperature_unit(hass: HomeAssistant) -> str:
    """The option value matching Home Assistant's own unit system."""
    if hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS:
        return UNIT_CELSIUS
    return UNIT_FAHRENHEIT


def base_temperature_unit(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """The unit letter ("F" or "C") to send to the base."""
    option = entry.options.get(CONF_TEMPERATURE_UNIT) or default_temperature_unit(hass)
    # Accept "F"/"C" as saved by version 0.1.0.
    return BASE_UNITS.get(option, "C" if option == "C" else "F")


async def async_setup_entry(hass: HomeAssistant, entry: TyphurConfigEntry) -> bool:
    address: str = entry.data[CONF_ADDRESS]
    base = TyphurBase(
        address,
        entry.title,
        user_id=entry.data.get(CONF_USER_ID),
        paired=entry.data.get(CONF_PAIRED, False),
        model=entry.data.get(CONF_MODEL),
        temperature_unit=base_temperature_unit(hass, entry),
    )
    coordinator = TyphurCoordinator(hass, entry, base)
    base.set_save_callback(coordinator.async_save)
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    coordinator.async_start()
    return True


async def _async_options_updated(hass: HomeAssistant, entry: TyphurConfigEntry) -> None:
    base = entry.runtime_data.base
    unit = base_temperature_unit(hass, entry)
    if unit != base.temperature_unit:
        # The unit is sent at the start of a session, so start a new one.
        base.temperature_unit = unit
        await base.disconnect()


async def async_unload_entry(hass: HomeAssistant, entry: TyphurConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok
