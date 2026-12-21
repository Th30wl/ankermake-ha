"""Switch platform for the AnkerMake M5 integration: the camera (chamber) light.

Sent over the PPPP camera session (``LIGHT_STATE_SWITCH``). The printer does
not report the light state back, so the switch shows the last state set
through Home Assistant (``assumed_state``); it is re-applied whenever the
camera session reconnects.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CAMERA_DATA_KEY
from .entity import AnkerMakeCameraManagerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the camera light switch from a config entry."""
    manager = hass.data[CAMERA_DATA_KEY][entry.entry_id]
    async_add_entities([AnkerMakeCameraLightSwitch(entry, entry.runtime_data, manager)])


class AnkerMakeCameraLightSwitch(AnkerMakeCameraManagerEntity, SwitchEntity):
    """Chamber light of the printer camera."""

    _attr_name = "Camera light"
    _attr_icon = "mdi:lightbulb"
    _attr_assumed_state = True
    _attr_translation_key = "camera_light"

    def __init__(self, entry: ConfigEntry, coordinator: Any, manager: Any) -> None:
        """Initialize the switch."""
        super().__init__(entry, coordinator, manager, "camera_light")

    @property
    def is_on(self) -> bool | None:
        """Last light state set through HA (None until first set)."""
        return self.manager.current_light

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on."""
        self.manager.set_light(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        self.manager.set_light(False)
        self.async_write_ha_state()
