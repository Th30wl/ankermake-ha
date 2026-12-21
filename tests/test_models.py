"""Unit tests for the pure state model (``models.apply_mqtt_message``).

Runs under pytest (``pytest tests/test_models.py``) or standalone
(``python tests/test_models.py``). No Home Assistant runtime is needed.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from custom_components.ankermake.models import (  # noqa: E402
    STATUS_ERROR,
    STATUS_FINISHED,
    STATUS_IDLE,
    STATUS_OFFLINE,
    STATUS_PAUSED,
    STATUS_PRINTING,
    PrinterState,
    apply_mqtt_message,
    mark_online,
)


def _online_idle_state() -> PrinterState:
    """A printer state as the coordinator would hold it while connected."""
    return PrinterState(online=True, status=STATUS_IDLE)


def test_nozzle_temperature_payload() -> None:
    state = _online_idle_state()
    changed = apply_mqtt_message(
        state, {"commandType": 1003, "currentTemp": 5263, "targetTemp": 18000}
    )
    assert changed
    assert state.nozzle_temp == 52.63
    assert state.nozzle_target == 180.0
    assert state.last_update > 0
    # Re-applying the same message changes nothing.
    assert not apply_mqtt_message(
        state, {"commandType": 1003, "currentTemp": 5263, "targetTemp": 18000}
    )


def test_bed_temperature_payload() -> None:
    state = _online_idle_state()
    assert apply_mqtt_message(
        state, {"commandType": 1004, "currentTemp": 6000, "targetTemp": 6000}
    )
    assert state.bed_temp == 60.0
    assert state.bed_target == 60.0


def test_print_schedule_payload() -> None:
    state = _online_idle_state()
    changed = apply_mqtt_message(
        state,
        {
            "commandType": 1001,
            "name": "benchy.gcode",
            "totalTime": 3600,
            "time": 1800,
            "progress": 5000,
        },
    )
    assert changed
    assert state.print_name == "benchy.gcode"
    assert state.progress == 50.0
    assert state.time_elapsed == 3600
    assert state.time_remaining == 1800
    assert state.status == STATUS_PRINTING


def test_event_print_paused() -> None:
    state = _online_idle_state()
    state.status = STATUS_PRINTING
    assert apply_mqtt_message(state, {"commandType": 1000, "value": 2})
    assert state.status == STATUS_PAUSED


def test_error_code_payload() -> None:
    state = _online_idle_state()
    assert apply_mqtt_message(
        state, {"commandType": 1085, "errorCode": "0xFF01030001"}
    )
    assert state.status == STATUS_ERROR
    assert state.error_code == "0xFF01030001"


def test_finished_then_ready_clears_job() -> None:
    state = _online_idle_state()
    apply_mqtt_message(
        state, {"commandType": 1001, "name": "benchy.gcode", "progress": 10000}
    )
    assert state.status == STATUS_PRINTING

    assert apply_mqtt_message(state, {"commandType": 1000, "value": 4})
    assert state.status == STATUS_FINISHED

    # Printer ready again: job fields cleared, back to idle.
    assert apply_mqtt_message(state, {"commandType": 1000, "value": 0})
    assert state.status == STATUS_IDLE
    assert state.print_name is None
    assert state.progress is None
    assert state.time_elapsed is None
    assert state.time_remaining is None
    assert state.current_layer is None
    assert state.total_layers is None
    assert state.error_code is None


def test_layer_and_print_speed() -> None:
    state = _online_idle_state()
    assert apply_mqtt_message(
        state, {"commandType": 1052, "real_print_layer": 12, "total_layer": 340}
    )
    assert state.current_layer == 12
    assert state.total_layers == 340

    assert apply_mqtt_message(state, {"commandType": 1006, "value": 120})
    assert state.print_speed == 120.0


def test_print_stopped_resets_job() -> None:
    state = _online_idle_state()
    apply_mqtt_message(
        state, {"commandType": 1001, "name": "benchy.gcode", "progress": 5000}
    )
    assert apply_mqtt_message(state, {"commandType": 1068})
    assert state.status == STATUS_IDLE
    assert state.print_name is None
    assert state.progress is None


def test_firmware_and_online_notify() -> None:
    state = PrinterState(online=False, status=STATUS_OFFLINE)
    assert apply_mqtt_message(state, {"commandType": 1028})
    assert state.online is True

    assert apply_mqtt_message(state, {"commandType": 1002, "version": "1.2.3"})
    assert state.firmware_version == "1.2.3"


def test_mark_online_leaves_offline_status() -> None:
    state = PrinterState()  # fresh: offline / "offline"
    assert mark_online(state)
    assert state.online is True
    assert state.status == STATUS_IDLE
    # Already online and idle: nothing to do.
    assert not mark_online(state)
    # A reconnect mid-print keeps the printing status.
    state.status = STATUS_PRINTING
    state.online = False
    assert mark_online(state)
    assert state.status == STATUS_PRINTING


def test_online_notify_sets_idle_status() -> None:
    state = PrinterState(online=False, status=STATUS_OFFLINE)
    assert apply_mqtt_message(state, {"commandType": 1028})
    assert state.status == STATUS_IDLE


def test_ready_event_clears_stale_status() -> None:
    state = PrinterState(online=True, status=STATUS_OFFLINE)
    assert apply_mqtt_message(state, {"commandType": 1000, "value": 0})
    assert state.status == STATUS_IDLE

    state = PrinterState(online=True, status=STATUS_ERROR, error_code="E1")
    assert apply_mqtt_message(state, {"commandType": 1000, "value": 0})
    assert state.status == STATUS_IDLE
    assert state.error_code is None

    # Ready during a print does not drop the printing status.
    state = PrinterState(online=True, status=STATUS_PRINTING)
    apply_mqtt_message(state, {"commandType": 1000, "value": 0})
    assert state.status == STATUS_PRINTING


def test_non_dict_payload_is_ignored() -> None:
    state = _online_idle_state()
    assert not apply_mqtt_message(state, 42)  # type: ignore[arg-type]
    assert not apply_mqtt_message(state, None)  # type: ignore[arg-type]


def test_unknown_command_changes_nothing() -> None:
    state = _online_idle_state()
    assert not apply_mqtt_message(state, {"commandType": 9999})
    assert state.last_update == 0.0


if __name__ == "__main__":
    # Minimal standalone runner so the file also works without pytest.
    failures = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"PASS {name}")
            except AssertionError as err:
                failures += 1
                print(f"FAIL {name}: {err}")
    sys.exit(1 if failures else 0)
