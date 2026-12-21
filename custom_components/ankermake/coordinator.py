"""MQTT coordinator for the AnkerMake M5 integration.

Owns exactly one :class:`~custom_components.ankermake.models.PrinterState`
and keeps it up to date from a daemon worker thread that maintains the MQTT
connection to the AnkerMake cloud broker via the vendored ``libflagship``
stack.

Threading model
---------------
- The worker thread is the SINGLE WRITER of ``PrinterState`` (through
  ``models.apply_mqtt_message``) and the only thread that talks to paho.
- The event loop reads state (``coordinator.data``) and enqueues outbound
  messages via ``send_command`` / ``send_query`` / ``async_send_gcode``;
  a ``queue.Queue`` keeps publish ordering sane.
- Listener callbacks run on the event loop; the worker dispatches them via
  ``hass.loop.call_soon_threadsafe``.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

# Make the vendored libflagship package importable: the integration dir has
# to be on sys.path BEFORE libflagship is imported (handover spec section 1).
_VENDOR_DIR = str(Path(__file__).parent)
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

from libflagship.mqttapi import AnkerMQTTBaseClient

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_MQTT_KEY,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_USERNAME,
    CONF_PRINTER_SN,
    CONF_REGION,
    DOMAIN,
    MQTT_PORT,
    MQTT_SERVERS,
)
from .models import (
    CMD_APP_QUERY_STATUS,
    CMD_GCODE_COMMAND,
    PrinterState,
    STATUS_OFFLINE,
    apply_mqtt_message,
    mark_online,
)

_LOGGER = logging.getLogger(__name__)

# TLS certificate shipped next to the vendored library.
CERT_FILE = Path(__file__).parent / "ssl" / "ankermake-mqtt.crt"

# Reconnect backoff: 5 s, 10 s, 20 s, 30 s, then capped at 60 s.
BACKOFF_SCHEDULE = (5, 10, 20, 30)
BACKOFF_CAP = 60
# A connection that stayed up at least this long resets the backoff schedule.
BACKOFF_RESET_UPTIME = 60

CONNECT_TIMEOUT = 60
FETCH_TIMEOUT = 1.0
GCODE_TIMEOUT = 10
STOP_JOIN_TIMEOUT = 10

# Send-queue item kinds.
_KIND_COMMAND = "command"
_KIND_QUERY = "query"
_KIND_GCODE = "gcode"

_SendItem = tuple[str, dict[str, Any], concurrent.futures.Future[str | None] | None]


class AnkerMakeCoordinator:
    """Coordinate one AnkerMake M5 printer over the AnkerMake cloud MQTT."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self._entry = entry
        self._state = PrinterState()
        self._listeners: list[Callable[[], None]] = []
        self._send_queue: queue.Queue[_SendItem] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._client: AnkerMQTTBaseClient | None = None
        self._notify_scheduled = False
        # Firmware version last written to the device registry.
        self._registry_sw_version: str | None = None

    # ------------------------------------------------------------------ data

    @property
    def data(self) -> PrinterState:
        """Return the current printer state (entities only read it)."""
        return self._state

    # ------------------------------------------------------------- listeners

    def async_add_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a listener, called on the event loop on every change.

        Returns the remover callable (safe to call more than once).
        """
        self._listeners.append(listener)

        def _remove() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return _remove

    @callback
    def async_update_listeners(self) -> None:
        """Call all registered listeners (event loop thread)."""
        self._async_update_device_sw_version()
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("AnkerMake listener failed")

    @callback
    def _async_update_device_sw_version(self) -> None:
        """Push a newly reported firmware version into the device registry.

        ``DeviceInfo`` is only read when entities are first registered, which
        happens before the MQTT connection delivered the firmware version.
        """
        version = self._state.firmware_version
        if not version or version == self._registry_sw_version:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(
            identifiers={(DOMAIN, self._entry.data.get(CONF_PRINTER_SN, "unknown"))}
        )
        if device is None:
            return  # entities not registered yet; retried on the next update
        self._registry_sw_version = version
        if device.sw_version != version:
            registry.async_update_device(device.id, sw_version=version)

    def _notify(self) -> None:
        """Schedule one coalesced listener update from the worker thread."""
        if self._notify_scheduled:
            return
        self._notify_scheduled = True
        loop = self.hass.loop
        if loop.is_closed():
            self._notify_scheduled = False
            return
        try:
            loop.call_soon_threadsafe(self._flush_listeners)
        except RuntimeError:
            # Event loop is shutting down.
            self._notify_scheduled = False

    def _flush_listeners(self) -> None:
        """Run on the event loop: dispatch one coalesced listener update."""
        self._notify_scheduled = False
        self.async_update_listeners()

    # ------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        """Spawn the MQTT worker thread."""
        sn = self._entry.data.get(CONF_PRINTER_SN, "printer")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"ankermake-mqtt-{sn}",
            daemon=True,
        )
        self._thread.start()

    async def async_stop(self) -> None:
        """Stop the worker thread; the worker disconnects its MQTT client.

        paho is not thread-safe for a manually pumped client, so the event
        loop never touches the client itself: it only sets the stop event and
        the worker disconnects on its way out.
        """
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            # The worker checks the stop event about every second; bound the
            # wait so a stuck connect() cannot stall the unload forever.
            # The thread is a daemon and finishes on its own regardless.
            await self.hass.async_add_executor_job(thread.join, STOP_JOIN_TIMEOUT)
            if thread.is_alive():
                _LOGGER.debug("AnkerMake MQTT worker still running after stop")
        self._thread = None
        self._client = None
        self._fail_pending_sends()

    def _fail_pending_sends(self) -> None:
        """Drop queued sends; resolve their gcode futures with None."""
        while True:
            try:
                _kind, _msg, future = self._send_queue.get_nowait()
            except queue.Empty:
                return
            self._resolve(future, None)

    # ----------------------------------------------------------------- sends

    def _ensure_online(self) -> None:
        """Refuse sends while disconnected.

        Otherwise commands would sit in the queue and fire (stale) whenever
        the connection comes back — e.g. a "stop print" minutes later.
        """
        if not self._state.online:
            raise HomeAssistantError("AnkerMake printer is offline")

    def send_command(self, msg: dict[str, Any]) -> None:
        """Queue a fire-and-forget command for the worker (thread-safe)."""
        self._ensure_online()
        self._send_queue.put((_KIND_COMMAND, msg, None))

    def send_query(self, msg: dict[str, Any]) -> None:
        """Queue a query for the worker (thread-safe)."""
        self._ensure_online()
        self._send_queue.put((_KIND_QUERY, msg, None))

    async def async_send_gcode(self, command: str) -> str | None:
        """Send raw g-code; return the printer's response text (or None).

        The worker publishes the command, waits up to ``GCODE_TIMEOUT`` s for
        the reply and resolves the future with its ``resData`` field. Does not
        block the event loop (``asyncio.wrap_future``). Raises
        ``HomeAssistantError`` while the printer is offline; a connection
        loss while queued resolves the future with None.
        """
        self._ensure_online()
        future: concurrent.futures.Future[str | None] = concurrent.futures.Future()
        self._send_queue.put(
            (
                _KIND_GCODE,
                {
                    "commandType": CMD_GCODE_COMMAND,
                    "cmdData": command,
                    "cmdLen": len(command),
                },
                future,
            )
        )
        return await asyncio.wrap_future(future)

    # ---------------------------------------------------------------- worker

    def _run(self) -> None:
        """Worker thread: connect, pump messages, reconnect with backoff."""
        attempt = 0
        while not self._stop.is_set():
            connected_at = time.monotonic()
            try:
                client = self._connect()
            except Exception as err:
                _LOGGER.warning("AnkerMake MQTT connect failed: %s", err)
                self._set_offline()
            else:
                try:
                    self._pump(client)
                except Exception as err:
                    _LOGGER.warning("AnkerMake MQTT connection lost: %s", err)
                finally:
                    self._client = None
                    self._close_client(client)
                    self._set_offline()
                    # Anything still queued belongs to the dead connection.
                    self._fail_pending_sends()

            if self._stop.is_set():
                break
            if time.monotonic() - connected_at >= BACKOFF_RESET_UPTIME:
                # The connection was stable: restart the backoff schedule.
                attempt = 0
            delay = (
                BACKOFF_SCHEDULE[attempt]
                if attempt < len(BACKOFF_SCHEDULE)
                else BACKOFF_CAP
            )
            _LOGGER.info("AnkerMake MQTT reconnecting in %s s", delay)
            attempt += 1
            self._stop.wait(delay)
        _LOGGER.debug("AnkerMake MQTT worker stopped")

    @staticmethod
    def _close_client(client: AnkerMQTTBaseClient) -> None:
        """Disconnect and close the client's socket (worker thread only)."""
        try:
            client._mqtt.disconnect()
        except Exception:  # noqa: BLE001 - best effort
            _LOGGER.debug("AnkerMake MQTT disconnect failed", exc_info=True)

    def _connect(self) -> AnkerMQTTBaseClient:
        """(Re)connect to the cloud broker; raises on failure."""
        data = self._entry.data
        sn = data[CONF_PRINTER_SN]
        region = data.get(CONF_REGION) or "eu"
        server = MQTT_SERVERS.get(region) or MQTT_SERVERS["eu"]

        client = AnkerMQTTBaseClient.login(
            sn,
            data[CONF_MQTT_USERNAME],
            data[CONF_MQTT_PASSWORD],
            key=bytes.fromhex(data[CONF_MQTT_KEY]),
            ca_certs=str(CERT_FILE),
            verify=True,
        )
        try:
            client.connect(server, MQTT_PORT, timeout=CONNECT_TIMEOUT)
            # Connected: ask for a full status dump.
            client.query({"commandType": CMD_APP_QUERY_STATUS})
        except BaseException:
            # Don't leak the half-open socket on every retry.
            self._close_client(client)
            raise
        self._client = client

        # Mark online (offline -> idle until the printer says otherwise).
        mark_online(self._state)
        self._notify()
        _LOGGER.info(
            "Connected to AnkerMake MQTT broker %s (printer %s)", server, sn
        )
        return client

    def _pump(self, client: AnkerMQTTBaseClient) -> None:
        """Forward messages until the connection drops or stop is set."""
        while not self._stop.is_set():
            self._drain_sends(client)
            self._process(client.fetch(timeout=FETCH_TIMEOUT))
            if not client._connected:
                # on_disconnect fired: the broker or the network went away.
                return

    def _process(
        self, items: list[tuple[Any, list[Any]]], want_cmd: int | None = None
    ) -> dict[str, Any] | None:
        """Apply fetched messages to the state; return the first ``want_cmd``."""
        found: dict[str, Any] | None = None
        changed = False
        for _msg, body in items:
            for obj in body:
                if (
                    want_cmd is not None
                    and found is None
                    and isinstance(obj, dict)
                    and obj.get("commandType") == want_cmd
                ):
                    found = obj
                    continue
                if apply_mqtt_message(self._state, obj):
                    changed = True
        if changed:
            self._notify()
        return found

    def _await_gcode_reply(self, client: AnkerMQTTBaseClient) -> dict[str, Any] | None:
        """Wait for the g-code reply while still applying other messages.

        (libflagship's ``await_response`` discards every other message it
        reads, which would drop state updates for up to ``GCODE_TIMEOUT`` s.)
        """
        deadline = time.monotonic() + GCODE_TIMEOUT
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            reply = self._process(
                client.fetch(timeout=min(remaining, FETCH_TIMEOUT)),
                want_cmd=CMD_GCODE_COMMAND,
            )
            if reply is not None:
                return reply
            if not client._connected:
                return None
        return None

    @staticmethod
    def _resolve(
        future: concurrent.futures.Future[str | None] | None, value: str | None
    ) -> None:
        """Resolve a gcode future unless it is already done/cancelled."""
        if future is None or future.done():
            return
        try:
            future.set_result(value)
        except concurrent.futures.InvalidStateError:
            pass  # cancelled concurrently by the caller

    def _drain_sends(self, client: AnkerMQTTBaseClient) -> None:
        """Publish queued messages; resolve pending gcode futures."""
        while True:
            try:
                kind, msg, future = self._send_queue.get_nowait()
            except queue.Empty:
                return
            try:
                if kind == _KIND_QUERY:
                    client.query(msg)
                else:
                    client.command(msg)
                    if kind == _KIND_GCODE:
                        resp = self._await_gcode_reply(client)
                        self._resolve(future, resp.get("resData") if resp else None)
            except Exception:
                _LOGGER.warning("AnkerMake MQTT send failed: %s", msg, exc_info=True)
                self._resolve(future, None)

    def _set_offline(self) -> None:
        """Mark the printer offline and notify listeners."""
        self._state.online = False
        self._state.status = STATUS_OFFLINE
        self._notify()
