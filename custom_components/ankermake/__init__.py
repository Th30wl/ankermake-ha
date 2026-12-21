"""The AnkerMake M5 integration."""
from __future__ import annotations

import logging

try:  # HA >= 2026.x validates with probatio (voluptuous-compatible API)
    import probatio as vol
except ImportError:  # pragma: no cover - older HA cores
    import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from .camera_manager import CameraManager
from .const import (
    ATTR_ACTION,
    ATTR_COMMAND,
    CAMERA_DATA_KEY,
    DOMAIN,
    SERVICE_PRINT_CONTROL,
    SERVICE_SEND_GCODE,
)
from .const import PLATFORMS as _PLATFORM_NAMES
from .coordinator import AnkerMakeCoordinator
from .models import (
    CMD_PRINT_CONTROL,
    PRINT_CONTROL_PAUSE,
    PRINT_CONTROL_RESUME,
    PRINT_CONTROL_RESTART,
    PRINT_CONTROL_STOP,
)

_LOGGER = logging.getLogger(__name__)

# Real Platform enum values for the platform names listed in const.PLATFORMS.
PLATFORMS: list[Platform] = [Platform(name) for name in _PLATFORM_NAMES]

# Human-readable service action -> PRINT_CONTROL_* wire value.
PRINT_CONTROL_ACTIONS: dict[str, int] = {
    "pause": PRINT_CONTROL_PAUSE,
    "resume": PRINT_CONTROL_RESUME,
    "stop": PRINT_CONTROL_STOP,
    "restart": PRINT_CONTROL_RESTART,
}

PRINT_CONTROL_SCHEMA = vol.Schema(
    {vol.Required(ATTR_ACTION): vol.In(list(PRINT_CONTROL_ACTIONS))}
)
SEND_GCODE_SCHEMA = vol.Schema({vol.Required(ATTR_COMMAND): vol.Coerce(str)})


def _get_coordinator(hass: HomeAssistant) -> AnkerMakeCoordinator:
    """Return the coordinator of the first configured printer.

    The services are not targeted at a specific printer (services.yaml has
    no printer selector); with several entries the first one wins.
    """
    coordinators = hass.data.get(DOMAIN) or {}
    if not coordinators:
        raise HomeAssistantError("No AnkerMake printer is configured")
    return next(iter(coordinators.values()))


def _register_services(hass: HomeAssistant) -> None:
    """Register the domain services once (idempotent across reloads)."""
    if not hass.services.has_service(DOMAIN, SERVICE_PRINT_CONTROL):

        async def handle_print_control(call: ServiceCall) -> None:
            """Send a print-control command to the printer."""
            coordinator = _get_coordinator(call.hass)
            coordinator.send_command(
                {
                    "commandType": CMD_PRINT_CONTROL,
                    "value": PRINT_CONTROL_ACTIONS[call.data[ATTR_ACTION]],
                }
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_PRINT_CONTROL,
            handle_print_control,
            schema=PRINT_CONTROL_SCHEMA,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_SEND_GCODE):

        async def handle_send_gcode(call: ServiceCall) -> None:
            """Send raw G-code and log the printer's response."""
            coordinator = _get_coordinator(call.hass)
            command = call.data[ATTR_COMMAND]
            response = await coordinator.async_send_gcode(command)
            _LOGGER.info("AnkerMake G-code %r response: %s", command, response)

        hass.services.async_register(
            DOMAIN,
            SERVICE_SEND_GCODE,
            handle_send_gcode,
            schema=SEND_GCODE_SCHEMA,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up AnkerMake M5 from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    coordinator = AnkerMakeCoordinator(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = coordinator
    entry.runtime_data = coordinator
    # Camera (PPPP LAN live view): created before the platforms, which look
    # it up here; kept out of hass.data[DOMAIN] (the services iterate that).
    camera = CameraManager(hass, entry)
    hass.data.setdefault(CAMERA_DATA_KEY, {})[entry.entry_id] = camera

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data[CAMERA_DATA_KEY].pop(entry.entry_id, None)
        raise
    # Start the workers only once the platforms are set up, so a failed
    # setup cannot leave an orphaned worker thread behind.
    await coordinator.async_start()
    await camera.async_start()

    async def _async_stop_on_shutdown(_event: Event) -> None:
        """Disconnect cleanly on HA shutdown (entries are not unloaded)."""
        await camera.async_stop()
        await coordinator.async_stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_on_shutdown)
    )

    _register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data = hass.data.get(DOMAIN, {})
        coordinator = domain_data.pop(entry.entry_id, None)
        camera = hass.data.get(CAMERA_DATA_KEY, {}).pop(entry.entry_id, None)
        if camera is not None:
            await camera.async_stop()
        if coordinator is not None:
            await coordinator.async_stop()
        if not domain_data:
            # Last printer gone: drop the domain-level services again.
            for service in (SERVICE_PRINT_CONTROL, SERVICE_SEND_GCODE):
                if hass.services.has_service(DOMAIN, service):
                    hass.services.async_remove(DOMAIN, service)
    return unload_ok
