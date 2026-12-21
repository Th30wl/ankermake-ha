"""Button platform for the AnkerMake M5 integration.

Print-control buttons: each press sends a ``CMD_PRINT_CONTROL`` MQTT command
with the matching ``PRINT_CONTROL_*`` value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import AnkerMakeEntity
from .models import (
    CMD_PRINT_CONTROL,
    PRINT_CONTROL_PAUSE,
    PRINT_CONTROL_RESUME,
    PRINT_CONTROL_RESTART,
    PRINT_CONTROL_STOP,
)


@dataclass(frozen=True, kw_only=True)
class AnkerMakeButtonEntityDescription(ButtonEntityDescription):
    """Button description carrying the print-control value to send."""

    control_value: int


BUTTON_DESCRIPTIONS: tuple[AnkerMakeButtonEntityDescription, ...] = (
    AnkerMakeButtonEntityDescription(
        key="pause_print",
        name="Pause print",
        icon="mdi:pause",
        control_value=PRINT_CONTROL_PAUSE,
    ),
    AnkerMakeButtonEntityDescription(
        key="resume_print",
        name="Resume print",
        icon="mdi:play",
        control_value=PRINT_CONTROL_RESUME,
    ),
    AnkerMakeButtonEntityDescription(
        key="stop_print",
        name="Stop print",
        icon="mdi:stop",
        control_value=PRINT_CONTROL_STOP,
    ),
    AnkerMakeButtonEntityDescription(
        key="restart_print",
        name="Restart print",
        icon="mdi:replay",
        control_value=PRINT_CONTROL_RESTART,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AnkerMake M5 print-control buttons from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        AnkerMakeButtonEntity(entry, coordinator, description)
        for description in BUTTON_DESCRIPTIONS
    )


class AnkerMakeButtonEntity(AnkerMakeEntity, ButtonEntity):
    """A single AnkerMake M5 print-control button entity."""

    entity_description: AnkerMakeButtonEntityDescription

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: Any,
        description: AnkerMakeButtonEntityDescription,
    ) -> None:
        """Initialize the button."""
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description
        self._attr_name = description.name
        self._attr_icon = description.icon

    def press(self) -> None:
        """Send the print-control command to the printer."""
        self.coordinator.send_command(
            {
                "commandType": CMD_PRINT_CONTROL,
                "value": self.entity_description.control_value,
            }
        )