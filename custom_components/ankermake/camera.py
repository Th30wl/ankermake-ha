"""Camera platform for the AnkerMake M5 integration.

Still-image camera: ``async_camera_image`` hands out the latest JPEG decoded
by the ``CameraManager`` (PPPP LAN live view -> ffmpeg). The frontend shows a
refreshing still picture; the more-info dialog streams it as MJPEG at
``CAMERA_FPS``.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CAMERA_DATA_KEY, CAMERA_FPS
from .entity import AnkerMakeCameraManagerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the printer camera from a config entry."""
    manager = hass.data[CAMERA_DATA_KEY][entry.entry_id]
    async_add_entities([AnkerMakeCamera(entry, entry.runtime_data, manager)])


class AnkerMakeCamera(AnkerMakeCameraManagerEntity, Camera):
    """The printer's built-in camera."""

    _attr_name = "Camera"
    _attr_icon = "mdi:camera"
    _attr_translation_key = "camera"
    _attr_frame_interval = 1 / CAMERA_FPS

    def __init__(self, entry: ConfigEntry, coordinator: Any, manager: Any) -> None:
        """Initialize the camera entity."""
        Camera.__init__(self)
        AnkerMakeCameraManagerEntity.__init__(self, entry, coordinator, manager, "camera")

    @property
    def available(self) -> bool:
        """Available only while a fresh frame exists."""
        return self.manager.latest_jpeg() is not None

    @property
    def is_streaming(self) -> bool:
        """Report "streaming" while frames are coming in."""
        return self.manager.latest_jpeg() is not None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the latest JPEG frame (HA scales it if asked)."""
        return self.manager.latest_jpeg()
