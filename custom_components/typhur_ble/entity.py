"""Base entities for Typhur bases and probes."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription

from .const import DOMAIN, MANUFACTURER
from .coordinator import TyphurCoordinator
from .device import TyphurBase
from .protocol import MAX_PROBES, MODEL_NAMES, MODEL_PROBE_COUNTS, ProbeStatus


def device_info(coordinator: TyphurCoordinator) -> DeviceInfo:
    base = coordinator.base
    info = DeviceInfo(
        identifiers={(DOMAIN, base.address)},
        connections={(CONNECTION_BLUETOOTH, base.address)},
        manufacturer=MANUFACTURER,
        name=coordinator.entry.title,
    )
    if base.model:
        info["model"] = MODEL_NAMES.get(base.model, base.model)
        info["model_id"] = base.model
    if base.advertisement and base.advertisement.serial:
        info["serial_number"] = base.advertisement.serial
    return info


def probe_slots(base: TyphurBase) -> range:
    """Probe numbers to create entities for, based on the model."""
    return range(1, MODEL_PROBE_COUNTS.get(base.model or "", MAX_PROBES) + 1)


class TyphurEntity(Entity):
    """An entity of the base station."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: TyphurCoordinator, description: EntityDescription) -> None:
        self.coordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.base.address}_{description.key}"
        self._attr_device_info = device_info(coordinator)

    @property
    def base(self) -> TyphurBase:
        return self.coordinator.base

    @property
    def available(self) -> bool:
        return self.base.connected and self.base.status is not None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.base.add_listener(self.async_write_ha_state))


class TyphurProbeEntity(TyphurEntity):
    """An entity of one probe, numbered 1-4 (WT03's dark probe is 1, bright is 2)."""

    def __init__(
        self, coordinator: TyphurCoordinator, description: EntityDescription, slot: int
    ) -> None:
        super().__init__(coordinator, description)
        self.slot = slot
        self._attr_unique_id = f"{coordinator.base.address}_probe{slot}_{description.key}"
        self._attr_translation_placeholders = {"probe": str(slot)}

    @property
    def probe(self) -> ProbeStatus | None:
        status = self.base.status
        return status.probes.get(self.slot) if status is not None else None

    @property
    def available(self) -> bool:
        return super().available and self.probe is not None
