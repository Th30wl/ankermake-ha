"""Coordinator worker logic and vendored MQTT packet tests (stub harness).

No running Home Assistant / broker: the coordinator gets a fake ``hass``
(only ``.loop`` is used by the code under test) and a fake MQTT client.
"""
from __future__ import annotations

import concurrent.futures
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.ankermake import coordinator as coord_mod  # noqa: E402
from custom_components.ankermake.coordinator import (  # noqa: E402
    AnkerMakeCoordinator,
)
from custom_components.ankermake.models import (  # noqa: E402
    CMD_GCODE_COMMAND,
    STATUS_IDLE,
)
from libflagship.mqtt import MqttMsg  # noqa: E402
from libflagship.mqttapi import AnkerMQTTBaseClient  # noqa: E402

KEY = bytes(range(16))


class FakeLoop:
    def __init__(self) -> None:
        self.calls: list = []

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, cb, *args) -> None:
        self.calls.append(cb)


class FakeHass:
    def __init__(self) -> None:
        self.loop = FakeLoop()


class FakeEntry:
    data = {
        "printer_sn": "SN123",
        "region": "eu",
        "mqtt_username": "eufy_1",
        "mqtt_password": "a@b.c",
        "mqtt_key": KEY.hex(),
    }


class FakeMqtt:
    def __init__(self) -> None:
        self.disconnected = 0

    def disconnect(self) -> None:
        self.disconnected += 1


class FakeClient:
    """Stands in for AnkerMQTTBaseClient."""

    def __init__(self, batches=None, connect_error: Exception | None = None):
        self._mqtt = FakeMqtt()
        self._connected = True
        self.batches = list(batches or [])
        self.commands: list[dict] = []
        self.queries: list[dict] = []
        self.connect_error = connect_error

    def connect(self, server, port, timeout=60):
        if self.connect_error is not None:
            raise self.connect_error

    def command(self, msg):
        self.commands.append(msg)

    def query(self, msg):
        self.queries.append(msg)

    def fetch(self, timeout=1.0):
        return self.batches.pop(0) if self.batches else []


def _coordinator(online: bool = True) -> AnkerMakeCoordinator:
    coordinator = AnkerMakeCoordinator(FakeHass(), FakeEntry())
    coordinator._state.online = online
    return coordinator


# ----------------------------------------------------------------- sends


def test_sends_refused_while_offline():
    coordinator = _coordinator(online=False)
    with pytest.raises(HomeAssistantError):
        coordinator.send_command({"commandType": 1008, "value": 2})
    with pytest.raises(HomeAssistantError):
        coordinator.send_query({"commandType": 1027})
    assert coordinator._send_queue.empty()


def test_gcode_reply_does_not_drop_other_messages():
    coordinator = _coordinator()
    future: concurrent.futures.Future = concurrent.futures.Future()
    coordinator._send_queue.put(
        ("gcode", {"commandType": CMD_GCODE_COMMAND, "cmdData": "M105"}, future)
    )
    client = FakeClient(
        batches=[
            [
                (
                    None,
                    [
                        {"commandType": 1003, "currentTemp": 5000},
                        {"commandType": CMD_GCODE_COMMAND, "resData": "ok T:50"},
                    ],
                )
            ]
        ]
    )
    coordinator._drain_sends(client)
    assert client.commands[-1]["cmdData"] == "M105"
    assert future.result(timeout=0) == "ok T:50"
    # The temperature report read while waiting was applied, not discarded.
    assert coordinator.data.nozzle_temp == 50.0
    assert coordinator.hass.loop.calls  # listeners notified


def test_pending_gcode_resolved_on_connection_loss():
    coordinator = _coordinator()
    future: concurrent.futures.Future = concurrent.futures.Future()
    coordinator._send_queue.put(("gcode", {}, future))
    coordinator._fail_pending_sends()
    assert future.result(timeout=0) is None
    # A future cancelled by the caller must not blow up the worker.
    cancelled: concurrent.futures.Future = concurrent.futures.Future()
    cancelled.cancel()
    coordinator._send_queue.put(("gcode", {}, cancelled))
    coordinator._fail_pending_sends()


# ------------------------------------------------------------- connection


def test_connect_marks_online_and_idle(monkeypatch):
    coordinator = _coordinator(online=False)
    client = FakeClient()
    monkeypatch.setattr(
        coord_mod.AnkerMQTTBaseClient, "login", classmethod(lambda cls, *a, **k: client)
    )
    assert coordinator._connect() is client
    assert coordinator.data.online is True
    assert coordinator.data.status == STATUS_IDLE
    assert client.queries == [{"commandType": 1027}]


def test_failed_connect_closes_client(monkeypatch):
    coordinator = _coordinator(online=False)
    client = FakeClient(connect_error=OSError("timeout"))
    monkeypatch.setattr(
        coord_mod.AnkerMQTTBaseClient, "login", classmethod(lambda cls, *a, **k: client)
    )
    with pytest.raises(OSError):
        coordinator._connect()
    assert client._mqtt.disconnected == 1
    assert coordinator.data.online is False


# ------------------------------------------------------------ MQTT packet


def test_mqtt_packet_round_trip():
    """Outbound packets must build (regression: missing ``padding``)."""
    pkt = AnkerMQTTBaseClient.make_mqtt_pkt("a" * 36, b'{"commandType": 1027}')
    raw = pkt.pack(key=KEY)
    parsed, tail = MqttMsg.parse(raw, key=KEY)
    assert tail == b""
    assert parsed.data == b'{"commandType": 1027}'
    assert parsed.device_guid == "a" * 36


def test_malformed_json_payload_is_dropped():
    client = AnkerMQTTBaseClient("SN123", FakeMqttForCallbacks(), KEY)
    pkt = AnkerMQTTBaseClient.make_mqtt_pkt("a" * 36, b"not json")

    class Msg:
        payload = pkt.pack(key=KEY)

    client._on_message(None, None, Msg())  # must not raise
    assert client.clear_queue() == []


class FakeMqttForCallbacks:
    """Minimal paho stand-in accepting the callback assignments."""

    on_connect = on_disconnect = on_message = on_publish = None
