"""AnkerMake M5 state model.

Pure Python (no Home Assistant imports) so it can be unit-tested and reused by
the standalone smoke test. The coordinator is the single writer: it owns one
PrinterState and mutates it from the MQTT worker thread via
apply_mqtt_message(). Entities only read from it.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any

# ---------------------------------------------------------------------------
# MQTT command types (values of libflagship.mqtt.MqttMsgType)
# ---------------------------------------------------------------------------
CMD_EVENT_NOTIFY = 1000      # 0x03e8  status events (payload field: "value")
CMD_PRINT_SCHEDULE = 1001    # 0x03e9  print job info; broadcast ~every 5 s
CMD_FIRMWARE_VERSION = 1002  # 0x03ea  firmware version string
CMD_NOZZLE_TEMP = 1003       # 0x03eb  nozzle temp (set: "value"; notify: currentTemp/targetTemp)
CMD_HOTBED_TEMP = 1004       # 0x03ec  bed temp (same shape as nozzle)
CMD_FAN_SPEED = 1005         # 0x03ed  fan speed
CMD_PRINT_SPEED = 1006       # 0x03ee  print speed in mm/s (field: "value")
CMD_AUTO_LEVELING = 1007     # 0x03ef  auto levelling
CMD_PRINT_CONTROL = 1008     # 0x03f0  print control (field: "value")
CMD_APP_QUERY_STATUS = 1027  # 0x0403  request full status from printer
CMD_ONLINE_NOTIFY = 1028     # 0x0404  printer online notification
CMD_GCODE_COMMAND = 1043     # 0x0413  raw gcode (cmdData/cmdLen -> reply resData)
CMD_MODEL_LAYER = 1052       # 0x041c  layer info (real_print_layer / total_layer)
CMD_PRINT_STOPPED = 1068     # 0x0424  print stopped summary
CMD_ERROR_CODE = 1085        # 0x043d  error notification (errorCode / errorLevel)
CMD_ERROR_CODE_ALT = 1086    # variant of the error notification

# EVENT_NOTIFY payload "value" field
EVENT_PRINTER_READY = 0      # printer ready for a new job
EVENT_PRINT_ACTIVE = 1       # homing / printing
EVENT_PRINT_PAUSED = 2
EVENT_PRINT_FINISHED = 4
EVENT_FAILED_TO_START = 5    # e.g. "failed to transfer gcode"
EVENT_PRINT_HEATING = 8

# PRINT_CONTROL payload "value" field (empirically verified in the
# Django1982/ankermake-m5-protocol fork)
PRINT_CONTROL_RESTART = 0    # restart print from beginning
PRINT_CONTROL_PAUSE = 2
PRINT_CONTROL_RESUME = 3
PRINT_CONTROL_STOP = 4       # stop / cancel

# ---------------------------------------------------------------------------
# Printer status values (sensor state)
# ---------------------------------------------------------------------------
STATUS_OFFLINE = "offline"
STATUS_IDLE = "idle"
STATUS_PRINTING = "printing"
STATUS_PAUSED = "paused"
STATUS_HEATING = "heating"
STATUS_FINISHED = "finished"
STATUS_ERROR = "error"
STATUS_UNKNOWN = "unknown"

# Fields that describe the active print job (cleared on job end/reset)
PRINT_FIELDS = (
    "print_name",
    "progress",
    "time_elapsed",
    "time_remaining",
    "current_layer",
    "total_layers",
)


@dataclass
class PrinterState:
    """Latest known printer state. Single writer: the MQTT worker thread."""

    online: bool = False
    status: str = STATUS_OFFLINE
    nozzle_temp: float | None = None     # deg C
    nozzle_target: float | None = None   # deg C
    bed_temp: float | None = None        # deg C
    bed_target: float | None = None      # deg C
    print_name: str | None = None
    progress: float | None = None        # 0..100 percent
    time_elapsed: int | None = None      # seconds
    time_remaining: int | None = None    # seconds
    current_layer: int | None = None
    total_layers: int | None = None
    print_speed: float | None = None     # mm/s
    firmware_version: str | None = None
    error_code: str | None = None
    last_update: float = 0.0             # time.time() of last applied message

    def reset_print(self) -> None:
        """Clear all print-job fields and go idle (offline stays offline)."""
        for name in PRINT_FIELDS:
            setattr(self, name, None)
        self.status = STATUS_IDLE if self.online else STATUS_OFFLINE

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _deg_c(value: Any) -> float | None:
    """MQTT temperatures are in 1/100 deg C (e.g. 5263 -> 52.63)."""
    if value is None:
        return None
    try:
        return round(float(value) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def mark_online(state: PrinterState) -> bool:
    """Mark the printer online; leave the ``offline`` status for ``idle``.

    Without this the status sensor would keep reporting ``offline`` for a
    connected but idle printer (no message moves it out of ``offline``).
    Returns True when something changed.
    """
    changed = False
    if not state.online:
        state.online = True
        changed = True
    if state.status == STATUS_OFFLINE:
        state.status = STATUS_IDLE
        changed = True
    return changed


def apply_mqtt_message(state: PrinterState, obj: dict[str, Any]) -> bool:
    """Apply one decoded MQTT message object to ``state``.

    ``obj`` is a dict with a ``commandType`` key, exactly as delivered by
    libflagship's ``AnkerMQTTBaseClient`` (queue items are ``(msg, [objs])``
    tuples; iterate the list and call this per object).

    Returns True when at least one field changed.
    """
    if not isinstance(obj, dict):
        # Malformed payload (e.g. a JSON list of scalars): ignore it rather
        # than crash the MQTT worker loop.
        return False
    cmd = obj.get("commandType")
    changed = False

    if cmd == CMD_EVENT_NOTIFY:
        event = obj.get("value")
        if event == EVENT_PRINTER_READY:
            if state.status == STATUS_FINISHED:
                state.reset_print()
            elif state.status in (STATUS_OFFLINE, STATUS_UNKNOWN, STATUS_ERROR):
                # Ready for a new job: a stale offline/error status is over.
                state.status = STATUS_IDLE if state.online else STATUS_OFFLINE
            state.error_code = None
            changed = True
        elif event == EVENT_PRINT_ACTIVE:
            state.error_code = None
            if state.status != STATUS_PRINTING:
                state.status = STATUS_PRINTING
                changed = True
        elif event == EVENT_PRINT_PAUSED:
            if state.status != STATUS_PAUSED:
                state.status = STATUS_PAUSED
                changed = True
        elif event == EVENT_PRINT_FINISHED:
            if state.status != STATUS_FINISHED:
                state.status = STATUS_FINISHED
                changed = True
        elif event == EVENT_FAILED_TO_START:
            state.status = STATUS_ERROR
            state.error_code = state.error_code or "FAILED_TO_START"
            changed = True
        elif event == EVENT_PRINT_HEATING:
            if state.status not in (STATUS_PRINTING, STATUS_PAUSED):
                state.status = STATUS_HEATING
                changed = True

    elif cmd == CMD_PRINT_SCHEDULE:
        name = obj.get("name")
        if name is not None:
            name = name or None
            if name != state.print_name:
                state.print_name = name
                changed = True
        progress = obj.get("progress")
        if progress is not None:
            try:
                progress = round(float(progress) / 100.0, 2)  # wire scale: 0..10000
            except (TypeError, ValueError):
                progress = None
            if progress is not None and progress != state.progress:
                state.progress = progress
                changed = True
            if (
                progress is not None
                and progress > 0
                and state.status in (
                    STATUS_IDLE,
                    STATUS_UNKNOWN,
                    STATUS_HEATING,
                    STATUS_FINISHED,
                )
            ):
                state.status = STATUS_PRINTING
                changed = True
        total_time = obj.get("totalTime")
        if total_time is not None:
            try:
                total_time = int(total_time)
                if total_time != state.time_elapsed:
                    state.time_elapsed = total_time
                    changed = True
            except (TypeError, ValueError):
                pass
        remaining = obj.get("time")
        if remaining is not None:
            try:
                remaining = int(remaining)
                if remaining != state.time_remaining:
                    state.time_remaining = remaining
                    changed = True
            except (TypeError, ValueError):
                pass

    elif cmd in (CMD_NOZZLE_TEMP, CMD_HOTBED_TEMP):
        current = _deg_c(obj.get("currentTemp"))
        target = _deg_c(obj.get("targetTemp"))
        if cmd == CMD_NOZZLE_TEMP:
            if current is not None and current != state.nozzle_temp:
                state.nozzle_temp = current
                changed = True
            if target is not None and target != state.nozzle_target:
                state.nozzle_target = target
                changed = True
        else:
            if current is not None and current != state.bed_temp:
                state.bed_temp = current
                changed = True
            if target is not None and target != state.bed_target:
                state.bed_target = target
                changed = True

    elif cmd == CMD_PRINT_SPEED:
        value = obj.get("value")
        if value is not None:
            try:
                value = float(value)
                if value != state.print_speed:
                    state.print_speed = value
                    changed = True
            except (TypeError, ValueError):
                pass

    elif cmd == CMD_MODEL_LAYER:
        layer = obj.get("real_print_layer")
        total = obj.get("total_layer")
        if layer is not None:
            try:
                layer = int(layer)
                if layer != state.current_layer:
                    state.current_layer = layer
                    changed = True
            except (TypeError, ValueError):
                pass
        if total is not None:
            try:
                total = int(total)
                if total != state.total_layers:
                    state.total_layers = total
                    changed = True
            except (TypeError, ValueError):
                pass

    elif cmd in (CMD_ERROR_CODE, CMD_ERROR_CODE_ALT):
        code = obj.get("errorCode")
        if code and str(code) != state.error_code:
            state.error_code = str(code)
            state.status = STATUS_ERROR
            changed = True

    elif cmd == CMD_PRINT_STOPPED:
        state.reset_print()
        changed = True

    elif cmd == CMD_FIRMWARE_VERSION:
        version = obj.get("version") or obj.get("fwVersion") or obj.get("value")
        if isinstance(version, str) and version != state.firmware_version:
            state.firmware_version = version
            changed = True

    elif cmd == CMD_ONLINE_NOTIFY:
        changed = mark_online(state)

    if changed:
        state.last_update = time.time()
    return changed

# ---------------------------------------------------------------------------
# PPPP / camera helpers
# ---------------------------------------------------------------------------
def extract_dsk_key(response: Any, station_sn: str) -> str | None:
    """Return the PPPP DSK key for ``station_sn`` from a dsk-keys API reply.

    ``/v1/app/equipment/get_dsk_keys`` answers ``{"dsk_keys": [{"station_sn":
    ..., "dsk_key": ...}, ...]}`` (see ``cli/config.py``); an already
    re-keyed ``{sn: {"dsk_key": ...}}`` mapping is accepted as well.
    """
    if not isinstance(response, dict) or not station_sn:
        return None
    entries = response.get("dsk_keys")
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and item.get("station_sn") == station_sn:
                key = item.get("dsk_key")
                return str(key) if key else None
        return None
    item = response.get(station_sn)
    if isinstance(item, dict) and item.get("dsk_key"):
        return str(item["dsk_key"])
    return None
