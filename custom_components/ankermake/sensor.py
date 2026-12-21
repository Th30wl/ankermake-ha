"""Sensor platform for the AnkerMake M5 integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .entity import AnkerMakeEntity
from .models import (
    PrinterState,
    STATUS_ERROR,
    STATUS_FINISHED,
    STATUS_HEATING,
    STATUS_IDLE,
    STATUS_OFFLINE,
    STATUS_PAUSED,
    STATUS_PRINTING,
)

# Icons shown per printer status (print_state sensor).
STATUS_ICONS = {
    STATUS_OFFLINE: "mdi:cloud-off",
    STATUS_IDLE: "mdi:printer-3d",
    STATUS_PRINTING: "mdi:printer-3d-nozzle",
    STATUS_PAUSED: "mdi:pause-circle",
    STATUS_HEATING: "mdi:fire",
    STATUS_FINISHED: "mdi:check-circle",
    STATUS_ERROR: "mdi:alert-circle",
}
STATUS_ICON_UNKNOWN = "mdi:help"


def _field(attr: str) -> Callable[[PrinterState], object]:
    """Build a value function reading one PrinterState attribute."""

    def getter(state: PrinterState) -> object:
        return getattr(state, attr)

    return getter


@dataclass(frozen=True, kw_only=True)
class AnkerMakeSensorEntityDescription(SensorEntityDescription):
    """Sensor description with a value getter into PrinterState."""

    value_fn: Callable[[PrinterState], object] = _field("status")


SENSOR_DESCRIPTIONS: tuple[AnkerMakeSensorEntityDescription, ...] = (
    AnkerMakeSensorEntityDescription(
        key="print_state",
        name="Print state",
        value_fn=_field("status"),
    ),
    AnkerMakeSensorEntityDescription(
        key="nozzle_temperature",
        name="Nozzle temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_field("nozzle_temp"),
    ),
    AnkerMakeSensorEntityDescription(
        key="bed_temperature",
        name="Bed temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_field("bed_temp"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_progress",
        name="Print progress",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:percent",
        value_fn=_field("progress"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_elapsed_time",
        name="Print elapsed time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:clock-outline",
        value_fn=_field("time_elapsed"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_remaining_time",
        name="Print time remaining",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:timer-sand",
        value_fn=_field("time_remaining"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_current_layer",
        name="Current layer",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:layers",
        value_fn=_field("current_layer"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_total_layers",
        name="Total layers",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:layers-triple",
        value_fn=_field("total_layers"),
    ),
    AnkerMakeSensorEntityDescription(
        key="print_speed",
        name="Print speed",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.MILLIMETERS_PER_SECOND,
        icon="mdi:speedometer",
        value_fn=_field("print_speed"),
    ),
    AnkerMakeSensorEntityDescription(
        key="firmware_version",
        name="Firmware version",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:chip",
        value_fn=_field("firmware_version"),
    ),
    AnkerMakeSensorEntityDescription(
        key="error_code",
        name="Error code",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert-circle",
        value_fn=_field("error_code"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AnkerMake M5 sensors from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        AnkerMakeSensorEntity(entry, coordinator, description)
        for description in SENSOR_DESCRIPTIONS
    )


class AnkerMakeSensorEntity(AnkerMakeEntity, SensorEntity):
    """A single AnkerMake M5 sensor entity."""

    entity_description: AnkerMakeSensorEntityDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator,
        description: AnkerMakeSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description
        self._attr_name = description.name

    @property
    def native_value(self):
        """Return the state read from the shared PrinterState."""
        data = self.coordinator.data
        if data is None:
            return None
        return self.entity_description.value_fn(data)

    @property
    def icon(self) -> str | None:
        """Return a status-dependent icon for the print state sensor."""
        if self.entity_description.key != "print_state":
            return super().icon
        data = self.coordinator.data
        status = data.status if data is not None else STATUS_OFFLINE
        return STATUS_ICONS.get(status, STATUS_ICON_UNKNOWN)