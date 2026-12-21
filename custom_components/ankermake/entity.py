"""Shared entity base class for the AnkerMake M5 integration.

Keeps the entity platforms (sensor/number/button, and camera/switch/select
via ``AnkerMakeCameraManagerEntity``) consistent:
- one shared ``DeviceInfo`` per printer (built from the config entry data),
- availability driven by ``coordinator.data.online``,
- refresh via a coordinator listener registered in ``async_added_to_hass``.

The coordinator type is deliberately loose (``Any``) so this module does not
depend on the coordinator implementation importing cleanly at platform load
time beyond the documented API: ``.data``, ``.async_add_listener()``.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import (
    CONF_PRINTER_MODEL,
    CONF_PRINTER_NAME,
    CONF_PRINTER_SN,
    DOMAIN,
)

MANUFACTURER = "AnkerMake"
FALLBACK_MODEL = "AnkerMake M5"


class AnkerMakeEntity(Entity):
    """Base class for all AnkerMake M5 entities.

    Entities are NOT named via the device name (``has_entity_name = False``);
    each entity carries its own English name so entity ids stay stable and
    readable regardless of the printer's configured name.
    """

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: Any,
        key: str,
    ) -> None:
        """Initialize the base entity."""
        self._entry = entry
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.data.get(CONF_PRINTER_SN, 'unknown')}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info shared by all entities of this printer."""
        data = self.coordinator.data
        sn = self._entry.data.get(CONF_PRINTER_SN, "unknown")
        return DeviceInfo(
            identifiers={(DOMAIN, sn)},
            manufacturer=MANUFACTURER,
            model=self._entry.data.get(CONF_PRINTER_MODEL) or FALLBACK_MODEL,
            name=self._entry.data.get(CONF_PRINTER_NAME) or FALLBACK_MODEL,
            serial_number=sn,
            sw_version=data.firmware_version if data is not None else None,
        )

    @property
    def available(self) -> bool:
        """Entity is available while the printer reports online."""
        data = self.coordinator.data
        return data is not None and bool(data.online)

    async def async_added_to_hass(self) -> None:
        """Register a coordinator listener so entities refresh on state change."""
        remove = self.coordinator.async_add_listener(self._handle_coordinator_update)
        if callable(remove):
            self.async_on_remove(remove)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write state whenever the coordinator reports a change."""
        self.async_write_ha_state()


class AnkerMakeCameraManagerEntity(AnkerMakeEntity):
    """Base for the camera, camera-light and camera-resolution entities.

    Same device as the MQTT entities, but state/availability come from the
    PPPP ``CameraManager`` (``connected``, ``latest_jpeg()``, listeners).
    """

    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: Any,
        manager: Any,
        key: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(entry, coordinator, key)
        self.manager = manager

    @property
    def available(self) -> bool:
        """Available while the PPPP camera session is up."""
        return bool(self.manager.connected)

    async def async_added_to_hass(self) -> None:
        """Listen to the coordinator (device info) and the camera manager."""
        await super().async_added_to_hass()
        remove = self.manager.async_add_listener(self._handle_coordinator_update)
        if callable(remove):
            self.async_on_remove(remove)