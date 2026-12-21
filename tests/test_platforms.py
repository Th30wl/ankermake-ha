"""Stub-harness checks for the AnkerMake M5 entity platforms.

Runs under pytest (``pytest tests/``) or standalone
(``python tests/test_platforms.py``). Uses fake coordinator/config-entry
stubs, so no Home Assistant runtime is needed.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant.helpers.entity import Entity  # noqa: E402

from custom_components.ankermake import button, number, sensor  # noqa: E402
from custom_components.ankermake.models import (  # noqa: E402
    PrinterState,
    STATUS_PRINTING,
)

# Entities never get a real `hass` in this harness; state writes are no-ops.
Entity.async_write_ha_state = lambda self: None


class FakeCoordinator:
    def __init__(self, state: PrinterState) -> None:
        self.data = state
        self.commands: list[dict] = []
        self.listeners: list = []

    def send_command(self, msg: dict) -> None:
        self.commands.append(msg)

    def async_add_listener(self, cb):
        self.listeners.append(cb)
        return lambda: None


class FakeEntry:
    data = {
        "printer_sn": "SN123",
        "printer_name": "My M5",
        "printer_model": "AnkerMake M5",
    }
    runtime_data = None


def _state() -> PrinterState:
    return PrinterState(
        online=True,
        status=STATUS_PRINTING,
        nozzle_temp=200.5,
        nozzle_target=205.0,
        bed_temp=60.0,
        bed_target=60.0,
        progress=42.0,
        time_elapsed=100,
        time_remaining=200,
        current_layer=10,
        total_layers=50,
        print_speed=120.0,
        firmware_version="1.2.3",
        error_code=None,
    )


def _setup():
    entry = FakeEntry()
    coord = FakeCoordinator(_state())
    entry.runtime_data = coord
    return entry, coord


def test_sensor_platform():
    entry, coord = _setup()
    sensors = [
        sensor.AnkerMakeSensorEntity(entry, coord, d)
        for d in sensor.SENSOR_DESCRIPTIONS
    ]
    assert len(sensors) == 11
    by_key = {s.entity_description.key: s for s in sensors}

    assert by_key["nozzle_temperature"].native_value == 200.5
    assert by_key["bed_temperature"].native_value == 60.0
    assert by_key["print_progress"].native_value == 42.0
    assert by_key["print_state"].native_value == "printing"
    assert by_key["print_state"].icon == "mdi:printer-3d-nozzle"
    assert by_key["print_elapsed_time"].device_class == "duration"
    assert by_key["print_speed"].native_unit_of_measurement == "mm/s"
    assert by_key["nozzle_temperature"].native_unit_of_measurement == "°C"
    assert by_key["nozzle_temperature"].suggested_display_precision == 1
    assert by_key["firmware_version"].entity_category is not None
    assert by_key["error_code"].entity_category is not None

    assert all(s.available for s in sensors)
    assert all(s.unique_id == f"SN123_{k}" for k, s in by_key.items())
    assert all(not s.should_poll for s in sensors)

    di = sensors[0].device_info
    assert di.identifiers == {("ankermake", "SN123")}
    assert di.manufacturer == "AnkerMake"
    assert di.serial_number == "SN123"
    assert di.sw_version == "1.2.3"
    assert di.name == "My M5"
    assert di.model == "AnkerMake M5"


def test_sensor_offline():
    entry, _ = _setup()
    coord = FakeCoordinator(PrinterState(online=False))
    s = sensor.AnkerMakeSensorEntity(entry, coord, sensor.SENSOR_DESCRIPTIONS[0])
    assert s.available is False
    assert s.icon == "mdi:cloud-off"


def test_number_platform():
    entry, coord = _setup()
    nums = [
        number.AnkerMakeNumberEntity(entry, coord, d)
        for d in number.NUMBER_DESCRIPTIONS
    ]
    nz, bed = nums
    assert nz.native_value == 205.0
    assert bed.native_value == 60.0
    assert (nz.native_min_value, nz.native_max_value) == (0.0, 260.0)
    assert (bed.native_min_value, bed.native_max_value) == (0.0, 100.0)

    # Must be the async variant: it writes state (event-loop only).
    assert "async_set_native_value" in type(nz).__dict__
    assert "set_native_value" not in type(nz).__dict__
    asyncio.run(nz.async_set_native_value(210.0))
    assert coord.commands[-1] == {"commandType": 1003, "value": 21000}
    asyncio.run(bed.async_set_native_value(65.0))
    assert coord.commands[-1] == {"commandType": 1004, "value": 6500}
    assert nz.native_value == 210.0

    # Printer-reported target change is reflected...
    coord.data.nozzle_target = 208.0
    nz._handle_coordinator_update()
    assert nz.native_value == 208.0
    # ...but a sub-deadband delta does not fight the user's input.
    coord.data.nozzle_target = 208.02
    nz._handle_coordinator_update()
    assert nz.native_value == 208.0


def test_button_platform():
    entry, coord = _setup()
    btns = [
        button.AnkerMakeButtonEntity(entry, coord, d)
        for d in button.BUTTON_DESCRIPTIONS
    ]
    assert len(btns) == 4
    expected = [
        ("pause_print", 2, "mdi:pause"),
        ("resume_print", 3, "mdi:play"),
        ("stop_print", 4, "mdi:stop"),
        ("restart_print", 0, "mdi:replay"),
    ]
    for b, (key, value, icon) in zip(btns, expected):
        assert b.entity_description.key == key
        assert b.entity_description.icon == icon
        b.press()
        assert coord.commands[-1] == {"commandType": 1008, "value": value}


if __name__ == "__main__":
    test_sensor_platform()
    test_sensor_offline()
    test_number_platform()
    test_button_platform()
    print("ALL PLATFORM CHECKS PASSED")