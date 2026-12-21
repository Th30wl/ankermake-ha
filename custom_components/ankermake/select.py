"""Select platform for the AnkerMake M5 integration: camera resolution.

Options map to the PPPP ``LIVE_MODE_SET`` modes: ``sd`` = 848x480 (mode 0),
``hd`` = 1280x720 (mode 1, default). Labels come from the translations
("SD (848x480)" / "HD (720p)"). FHD is snapshot-only and not offered.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CAMERA_DATA_KEY, CAMERA_RESOLUTIONS
from .entity import AnkerMakeCameraManagerEntity

MODE_TO_OPTION = {mode: option for option, mode in CAMERA_RESOLUTIONS.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the camera resolution select from a config entry."""
    manager = hass.data[CAMERA_DATA_KEY][entry.entry_id]
    async_add_entities(
        [AnkerMakeCameraResolutionSelect(entry, entry.runtime_data, manager)]
    )


class AnkerMakeCameraResolutionSelect(AnkerMakeCameraManagerEntity, SelectEntity):
    """Live-view resolution of the printer camera."""

    _attr_name = "Camera resolution"
    _attr_icon = "mdi:video-high-definition"
    _attr_translation_key = "camera_resolution"
    _attr_options = list(CAMERA_RESOLUTIONS)

    def __init__(self, entry: ConfigEntry, coordinator: Any, manager: Any) -> None:
        """Initialize the select."""
        super().__init__(entry, coordinator, manager, "camera_resolution")

    @property
    def current_option(self) -> str | None:
        """The selected resolution option."""
        return MODE_TO_OPTION.get(self.manager.current_mode)

    async def async_select_option(self, option: str) -> None:
        """Switch the live-view resolution."""
        self.manager.set_resolution(CAMERA_RESOLUTIONS[option])
        self.async_write_ha_state()
