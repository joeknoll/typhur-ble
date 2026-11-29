"""Binary sensors for Typhur bases and probes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TyphurConfigEntry
from .device import TyphurBase
from .entity import TyphurEntity, TyphurProbeEntity, probe_slots
from .protocol import ProbeStatus


@dataclass(frozen=True, kw_only=True)
class TyphurBinarySensorEntityDescription(BinarySensorEntityDescription):
    is_on_fn: Callable[[TyphurBase], bool | None]
    always_available: bool = False


BASE_BINARY_SENSORS: tuple[TyphurBinarySensorEntityDescription, ...] = (
    TyphurBinarySensorEntityDescription(
        key="connected",
        translation_key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        always_available=True,
        is_on_fn=lambda base: base.connected,
    ),
    TyphurBinarySensorEntityDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        is_on_fn=lambda base: (
            base.status.battery_status == "charging"
            if base.status and base.status.battery_status
            else None
        ),
    ),
    TyphurBinarySensorEntityDescription(
        key="wifi_configured",
        translation_key="wifi_configured",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        is_on_fn=lambda base: base.status.wifi_configured if base.status else None,
    ),
)

PROBE_PROBLEM = BinarySensorEntityDescription(
    key="problem",
    translation_key="probe_problem",
    device_class=BinarySensorDeviceClass.PROBLEM,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [
        TyphurBinarySensor(coordinator, d) for d in BASE_BINARY_SENSORS
    ]
    entities += [
        TyphurProbeProblem(coordinator, PROBE_PROBLEM, slot) for slot in probe_slots(coordinator.base)
    ]
    async_add_entities(entities)


class TyphurBinarySensor(TyphurEntity, BinarySensorEntity):
    entity_description: TyphurBinarySensorEntityDescription

    @property
    def available(self) -> bool:
        return self.entity_description.always_available or super().available

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.is_on_fn(self.base)


class TyphurProbeProblem(TyphurProbeEntity, BinarySensorEntity):
    """On when the probe reports failed sensors, overheating or an error."""

    @property
    def is_on(self) -> bool | None:
        probe: ProbeStatus | None = self.probe
        return probe.has_problem if probe else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        probe = self.probe
        if probe is None:
            return None
        return {
            "failed_sensors": probe.failed_sensors,
            "overheat": probe.cooking_state == "overheat",
        }
