"""Buttons for Typhur probes."""

from __future__ import annotations

from bleak.exc import BleakError

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TyphurConfigEntry
from .entity import TyphurProbeEntity, probe_slots

# Sends <MODEL>:probe:search: asks the base to re-scan for / reconnect to the
# probe. Confirmed on a WT10 base (firmware 24): after a press the probe reports
# "searching", then settles on its real state ("cooking", "charged", etc). The Typhur app sends the same
# command for every model, but only the WT10 has been tested with this button.
RECONNECT_PROBE = ButtonEntityDescription(
    key="reconnect",
    translation_key="probe_reconnect",
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TyphurReconnectProbeButton(coordinator, RECONNECT_PROBE, slot) for slot in probe_slots(coordinator.base)
    )


class TyphurReconnectProbeButton(TyphurProbeEntity, ButtonEntity):
    async def async_press(self) -> None:
        probe = self.probe
        if probe is None or probe.color is None:
            raise HomeAssistantError(f"Probe {self.slot} hasn't been reported by the base")
        try:
            await self.base.reconnect_probe(probe.color)
        except (BleakError, TimeoutError) as err:
            raise HomeAssistantError(f"Couldn't reach the base: {err}") from err
