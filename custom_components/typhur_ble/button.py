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

# Sends <MODEL>:probe:search, the app's "find probe" command. Disabled by
# default until it has been confirmed on a base.
FIND_PROBE = ButtonEntityDescription(
    key="find",
    translation_key="probe_find",
    entity_category=EntityCategory.CONFIG,
    entity_registry_enabled_default=False,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TyphurFindProbeButton(coordinator, FIND_PROBE, slot) for slot in probe_slots(coordinator.base)
    )


class TyphurFindProbeButton(TyphurProbeEntity, ButtonEntity):
    async def async_press(self) -> None:
        probe = self.probe
        if probe is None or probe.color is None:
            raise HomeAssistantError(f"Probe {self.slot} hasn't been reported by the base")
        try:
            await self.base.find_probe(probe.color)
        except (BleakError, TimeoutError) as err:
            raise HomeAssistantError(f"Couldn't reach the base: {err}") from err
