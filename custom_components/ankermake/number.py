"""Number platform for the AnkerMake M5 integration.

Exposes the nozzle/bed target temperatures. Setting a value sends an MQTT
command with the wire unit of 1/100 deg C. The printer-reported target is
reflected back into the entity whenever it *changes* and differs from the
current value by more than a small dead band, so an in-flight slider drag is
not fought by a stale report.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import AnkerMakeEntity
from .models import CMD_HOTBED_TEMP, CMD_NOZZLE_TEMP

# Only reflect a printer-reported target when it changed AND differs from the
# entity's current value by more than this (deg C), to avoid fighting the
# user's most recent input.
REFLECT_DEADBAND = 0.05


@dataclass(frozen=True, kw_only=True)
class AnkerMakeNumberEntityDescription(NumberEntityDescription):
    """Number description with the state attribute and MQTT command type."""

    target_attr: str  # PrinterState attribute holding the reported target
    command_type: int  # MQTT commandType used when setting the target


def _send_temp(command_type: int) -> Callable[[Any, float], None]:
    def sender(coordinator: Any, value: float) -> None:
        # Wire units are 1/100 deg C.
        coordinator.send_command(
            {"commandType": command_type, "value": round(value * 100)}
        )

    return sender


NUMBER_DESCRIPTIONS: tuple[AnkerMakeNumberEntityDescription, ...] = (
    AnkerMakeNumberEntityDescription(
        key="nozzle_target_temperature",
        name="Nozzle target temperature",
        native_min_value=0.0,
        native_max_value=260.0,
        native_step=1.0,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        mode=NumberMode.BOX,
        icon="mdi:thermometer",
        target_attr="nozzle_target",
        command_type=CMD_NOZZLE_TEMP,
    ),
    AnkerMakeNumberEntityDescription(
        key="bed_target_temperature",
        name="Bed target temperature",
        native_min_value=0.0,
        native_max_value=100.0,
        native_step=1.0,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        mode=NumberMode.BOX,
        icon="mdi:thermometer-lines",
        target_attr="bed_target",
        command_type=CMD_HOTBED_TEMP,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AnkerMake M5 target-temperature numbers from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        AnkerMakeNumberEntity(entry, coordinator, description)
        for description in NUMBER_DESCRIPTIONS
    )


class AnkerMakeNumberEntity(AnkerMakeEntity, NumberEntity):
    """A single AnkerMake M5 target-temperature number entity."""

    entity_description: AnkerMakeNumberEntityDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator,
        description: AnkerMakeNumberEntityDescription,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description
        self._attr_name = description.name
        self._attr_native_unit_of_measurement = description.native_unit_of_measurement
        self._attr_native_min_value = description.native_min_value
        self._attr_native_max_value = description.native_max_value
        self._attr_native_step = description.native_step
        self._attr_mode = description.mode
        self._attr_icon = description.icon
        # Last target value reported by the printer, for change detection.
        self._last_reported_target: float | None = None
        # Seed the value from any state we already have.
        data = coordinator.data
        if data is not None:
            target = getattr(data, description.target_attr)
            if target is not None:
                self._attr_native_value = float(target)
                self._last_reported_target = float(target)

    async def async_set_native_value(self, value: float) -> None:
        """Send the new target temperature to the printer.

        Async on purpose: it writes state, which must happen on the event
        loop (a sync ``set_native_value`` runs in the executor). Queueing the
        command is non-blocking.
        """
        value = float(value)
        _send_temp(self.entity_description.command_type)(self.coordinator, value)
        # Show the user's input immediately; the printer report will confirm.
        self._attr_native_value = value
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Reflect printer-reported targets, respecting the dead band."""
        data = self.coordinator.data
        if data is not None:
            target = getattr(data, self.entity_description.target_attr)
            if target is not None:
                target = float(target)
                changed = target != self._last_reported_target
                self._last_reported_target = target
                if changed:
                    current = self._attr_native_value
                    if (
                        current is None
                        or abs(target - current) > REFLECT_DEADBAND
                    ):
                        self._attr_native_value = target
        super()._handle_coordinator_update()