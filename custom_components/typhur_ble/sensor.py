"""Sensors for Typhur bases and probes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from . import TyphurConfigEntry
from .entity import TyphurEntity, TyphurProbeEntity, probe_slots
from .protocol import (
    BATTERY_STATUSES,
    COOKING_STATES,
    GLOBAL_STATUSES,
    NUM_SENSORS,
    BaseStatus,
    ProbeStatus,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class TyphurSensorEntityDescription(SensorEntityDescription):
    value_fn: Callable[[BaseStatus], StateType]


@dataclass(frozen=True, kw_only=True)
class TyphurProbeSensorEntityDescription(SensorEntityDescription):
    value_fn: Callable[[ProbeStatus], StateType]


def _temperature(**kwargs) -> dict:
    return {
        "device_class": SensorDeviceClass.TEMPERATURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "native_unit_of_measurement": UnitOfTemperature.FAHRENHEIT,
        "suggested_display_precision": 1,
        **kwargs,
    }


BASE_SENSORS: tuple[TyphurSensorEntityDescription, ...] = (
    TyphurSensorEntityDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.battery,
    ),
    TyphurSensorEntityDescription(
        key="battery_status",
        translation_key="battery_status",
        device_class=SensorDeviceClass.ENUM,
        options=BATTERY_STATUSES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.battery_status,
    ),
    TyphurSensorEntityDescription(
        key="status",
        translation_key="base_status",
        device_class=SensorDeviceClass.ENUM,
        options=GLOBAL_STATUSES,
        value_fn=lambda s: s.global_status,
    ),
    TyphurSensorEntityDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.wifi_rssi,
    ),
    TyphurSensorEntityDescription(
        key="connection",
        translation_key="connection",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.connect_status,
    ),
)

PROBE_SENSORS: tuple[TyphurProbeSensorEntityDescription, ...] = (
    TyphurProbeSensorEntityDescription(
        **_temperature(key="temperature", translation_key="probe_temperature"),
        value_fn=lambda p: p.temperature,
    ),
    TyphurProbeSensorEntityDescription(
        **_temperature(key="ambient_temperature", translation_key="probe_ambient_temperature"),
        value_fn=lambda p: p.ambient_temperature,
    ),
    TyphurProbeSensorEntityDescription(
        **_temperature(
            key="target_temperature",
            translation_key="probe_target_temperature",
            state_class=None,
        ),
        value_fn=lambda p: p.target_temperature,
    ),
    TyphurProbeSensorEntityDescription(
        key="battery",
        translation_key="probe_battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda p: p.battery,
    ),
    TyphurProbeSensorEntityDescription(
        key="cooking_state",
        translation_key="probe_cooking_state",
        device_class=SensorDeviceClass.ENUM,
        options=COOKING_STATES,
        value_fn=lambda p: p.cooking_state,
    ),
    TyphurProbeSensorEntityDescription(
        key="elapsed",
        translation_key="probe_elapsed",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda p: p.elapsed_seconds,
    ),
    TyphurProbeSensorEntityDescription(
        key="remaining",
        translation_key="probe_remaining",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda p: p.remaining_seconds,
    ),
) + tuple(
    TyphurProbeSensorEntityDescription(
        **_temperature(
            key=f"sensor_{n}",
            translation_key="probe_sensor_temperature",
            entity_registry_enabled_default=False,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        value_fn=lambda p, i=n - 1: p.sensor_temperatures[i],
    )
    for n in range(1, NUM_SENSORS + 1)
)

# Readings a probe sends while it is lost aren't current.
_STALE_STATES = {"lost"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [TyphurSensor(coordinator, d) for d in BASE_SENSORS]
    for slot in probe_slots(coordinator.base):
        entities += [TyphurProbeSensor(coordinator, d, slot) for d in PROBE_SENSORS]
    async_add_entities(entities)


def _checked(value: StateType, options: list[str] | None, entity: SensorEntity) -> StateType:
    """Enum sensors may only report known values; log anything new."""
    if options is not None and value is not None and value not in options:
        _LOGGER.debug("%s: unknown value %r", entity.entity_id, value)
        return None
    return value


class TyphurSensor(TyphurEntity, SensorEntity):
    entity_description: TyphurSensorEntityDescription

    @property
    def native_value(self) -> StateType:
        status = self.base.status
        if status is None:
            return None
        return _checked(self.entity_description.value_fn(status), self.entity_description.options, self)


class TyphurProbeSensor(TyphurProbeEntity, SensorEntity):
    entity_description: TyphurProbeSensorEntityDescription

    def __init__(self, coordinator, description, slot) -> None:
        super().__init__(coordinator, description, slot)
        if description.key.startswith("sensor_"):
            self._attr_translation_placeholders = {
                "probe": str(slot),
                "sensor": description.key.removeprefix("sensor_"),
            }

    @property
    def native_value(self) -> StateType:
        probe = self.probe
        if probe is None:
            return None
        if (
            self.entity_description.device_class == SensorDeviceClass.TEMPERATURE
            and probe.cooking_state in _STALE_STATES
        ):
            return None
        return _checked(self.entity_description.value_fn(probe), self.entity_description.options, self)
