"""Tests for the AnkerMake camera (PPPP live view -> ffmpeg -> JPEG).

No printer, network or ffmpeg needed: the PPPP api, the ffmpeg subprocess,
the HTTP api and Home Assistant are faked. The PPPP channels are the real
``libflagship.ppppapi.Channel`` objects, so the XZYH framing is exercised.
"""
from __future__ import annotations

import asyncio
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from homeassistant.helpers.entity import Entity  # noqa: E402

from custom_components.ankermake import camera as camera_platform  # noqa: E402
from custom_components.ankermake import camera_manager as cm  # noqa: E402
from custom_components.ankermake import select as select_platform  # noqa: E402
from custom_components.ankermake import switch as switch_platform  # noqa: E402
from custom_components.ankermake.models import (  # noqa: E402
    PrinterState,
    extract_dsk_key,
)
from libflagship.pppp import (  # noqa: E402
    Duid,
    P2PCmdType,
    P2PSubCmdType,
    PktClose,
    PktPunchPkt,
    Xzyh,
)
from libflagship.ppppapi import Channel, PPPPState  # noqa: E402

# Entities never get a real `hass` here; state writes are no-ops.
Entity.async_write_ha_state = lambda self: None

DUID = "EUPRAKM-001234-ABCDE"
JPEG_A = b"\xff\xd8" + b"frame-A" + b"\xff\xd9"
JPEG_B = b"\xff\xd8" + b"frame-B" + b"\xff\xd9"
START_LIVE = int(P2PSubCmdType.START_LIVE)
CLOSE_LIVE = int(P2PSubCmdType.CLOSE_LIVE)
LIVE_MODE_SET = int(P2PSubCmdType.LIVE_MODE_SET)
LIGHT_SWITCH = int(P2PSubCmdType.LIGHT_STATE_SWITCH)


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _video_xzyh(payload: bytes, cmd=P2PCmdType.APP_CMD_VIDEO_FRAME) -> bytes:
    return Xzyh(
        cmd=cmd, len=len(payload), data=payload,
        chan=1, unk0=0, unk1=0, sign_code=0, unk3=0, dev_type=0,
    ).pack()


# ======================================================== JPEG splitting


def test_mjpeg_splitter_complete_and_multiple_frames():
    sp = cm.MjpegSplitter()
    assert sp.feed(JPEG_A) == [JPEG_A]
    assert sp.feed(JPEG_A + JPEG_B) == [JPEG_A, JPEG_B]
    assert sp.buffered == 0


def test_mjpeg_splitter_partial_frames_and_garbage():
    sp = cm.MjpegSplitter()
    # Garbage before SOI is dropped; a frame split mid-marker is reassembled.
    assert sp.feed(b"junk\x00\x01" + JPEG_A[:1]) == []
    assert sp.feed(JPEG_A[1:5]) == []
    assert sp.feed(JPEG_A[5:-1]) == []
    assert sp.feed(JPEG_A[-1:] + JPEG_B[:3]) == [JPEG_A]
    assert sp.feed(JPEG_B[3:]) == [JPEG_B]
    # Trailing garbage without SOI does not accumulate.
    sp.feed(b"x" * 1000)
    assert sp.buffered <= 1


def test_mjpeg_splitter_drops_oversized_partial_frame():
    sp = cm.MjpegSplitter(max_buffer=64)
    assert sp.feed(b"\xff\xd8" + b"a" * 100) == []  # no EOI within the limit
    assert sp.buffered == 0
    # The stream recovers with the next complete frame.
    assert sp.feed(b"tail-of-lost-frame\xff\xd9" + JPEG_B) == [JPEG_B]


def test_ffmpeg_command_and_api_command():
    cmd = cm.build_ffmpeg_command("/usr/bin/ffmpeg", fps=5)
    assert cmd[0] == "/usr/bin/ffmpeg"
    assert cmd[cmd.index("-f") + 1] == "h264"
    assert cmd[cmd.index("-i") + 1] == "pipe:0"
    assert cmd[cmd.index("-r") + 1] == "5"
    assert cmd[-1] == "pipe:1"
    assert "image2pipe" in cmd and "mjpeg" in cmd
    body = json.loads(cm.build_api_command(P2PSubCmdType.LIVE_MODE_SET, data={"mode": 1}))
    assert body == {"commandType": LIVE_MODE_SET, "data": {"mode": 1}}


def test_extract_dsk_key_shapes():
    api_reply = {"dsk_keys": [{"station_sn": "X", "dsk_key": "kx"},
                              {"station_sn": "SN123", "dsk_key": "k1"}]}
    assert extract_dsk_key(api_reply, "SN123") == "k1"
    assert extract_dsk_key(api_reply, "nope") is None
    assert extract_dsk_key({"SN123": {"dsk_key": "k2"}}, "SN123") == "k2"
    assert extract_dsk_key(None, "SN123") is None
    assert extract_dsk_key({"dsk_keys": None}, "SN123") is None


# ================================================================ fakes


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeLoop:
    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, cb, *args) -> None:
        cb(*args)  # run inline: good enough for single-threaded assertions


class FakeConfigEntries:
    def __init__(self) -> None:
        self.updates: list[dict] = []

    def async_update_entry(self, entry, data) -> None:
        self.updates.append(dict(data))
        entry.data = dict(data)


class FakeHass:
    def __init__(self) -> None:
        self.loop = FakeLoop()
        self.config_entries = FakeConfigEntries()

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class FakeEntry:
    entry_id = "e1"

    def __init__(self, **overrides) -> None:
        self.data = {
            "printer_sn": "SN123",
            "printer_name": "My M5",
            "printer_model": "AnkerMake M5",
            "auth_token": "tok",
            "region": "eu",
            "user_id": "uid-1",
            "printer_ip": "10.0.0.5",
            "p2p_duid": DUID,
            "p2p_key": "KEY",
        }
        self.data.update(overrides)
        self.runtime_data = None


class FakeStdin:
    def __init__(self, proc) -> None:
        self.proc = proc
        self.chunks: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.closed or self.proc.returncode is not None:
            raise BrokenPipeError("ffmpeg gone")
        self.chunks.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self) -> None:
        self._q: queue.Queue[bytes] = queue.Queue()

    def feed(self, data: bytes) -> None:
        self._q.put(data)

    def read1(self, n: int) -> bytes:
        try:
            return self._q.get(timeout=5)
        except queue.Empty:
            return b""

    def close(self) -> None:
        self._q.put(b"")


class FakeProc:
    def __init__(self, cmd) -> None:
        self.cmd = cmd
        self.returncode = None
        self.stdin = FakeStdin(self)
        self.stdout = FakeStdout()
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self.stdout.close()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode

    @property
    def written(self) -> bytes:
        return b"".join(self.stdin.chunks)


class FakePopen:
    def __init__(self) -> None:
        self.procs: list[FakeProc] = []

    def __call__(self, cmd, **kwargs) -> FakeProc:
        assert kwargs["stdin"] == subprocess.PIPE
        assert kwargs["stdout"] == subprocess.PIPE
        proc = FakeProc(cmd)
        self.procs.append(proc)
        return proc


class FakeSock:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeApi:
    """Stands in for AnkerPPPPAsyncApi (real Channels, recorded commands)."""

    def __init__(self, host: str = "10.0.0.5", reachable: bool = True) -> None:
        self.host = host
        self.reachable = reachable
        self.addr = (host, 32108)
        self.chans = [Channel(n) for n in range(8)]
        self.state = PPPPState.Idle
        self.sock = FakeSock()
        self.commands: list[dict] = []
        self.sent: list = []
        self.poll_error: Exception | None = None

    # handshake
    def connect_lan_search(self) -> None:
        self.state = PPPPState.Connecting

    def recv(self, timeout=None):
        if not self.reachable:
            raise ConnectionResetError("CLOSE from peer")
        return "P2P_RDY"

    def process(self, msg) -> None:
        if msg == "P2P_RDY":
            self.state = PPPPState.Connected

    # session
    def poll(self, timeout=None):
        if self.poll_error is not None:
            raise self.poll_error
        if timeout:
            time.sleep(min(timeout, 0.005))
        return None

    def send_xzyh(self, data, cmd, chan=0, block=True, **kwargs):
        assert cmd == P2PCmdType.P2P_JSON_CMD and block is False
        self.commands.append(json.loads(data))

    def send(self, pkt, addr=None) -> None:
        self.sent.append(pkt)

    def push_video(self, payload: bytes, cmd=P2PCmdType.APP_CMD_VIDEO_FRAME) -> None:
        self.chans[1].rx.write(_video_xzyh(payload, cmd))

    def command_types(self) -> list[int]:
        return [c["commandType"] for c in self.commands]


class FakeBroadcastApi:
    def __init__(self, reply: tuple[str, str] | None) -> None:
        self.reply = reply
        self.state = PPPPState.Idle
        self.sock = FakeSock()
        self.addr = ("255.255.255.255", 32108)
        self.sent: list = []

    def send(self, pkt, addr=None) -> None:
        self.sent.append(pkt)

    def recv(self, timeout=None):
        if self.reply is None:
            raise TimeoutError
        duid, ip = self.reply
        self.reply = None
        self.addr = (ip, 32108)
        return PktPunchPkt(duid=Duid.from_string(duid))


class FakeApiCls:
    def __init__(self, reachable=("10.0.0.5",), broadcast_reply=None) -> None:
        self.reachable = set(reachable)
        self.broadcast_reply = broadcast_reply
        self.opened: list[FakeApi] = []
        self.broadcasts: list[FakeBroadcastApi] = []

    def open_lan(self, duid, host):
        assert str(duid) == DUID
        api = FakeApi(host, reachable=host in self.reachable)
        self.opened.append(api)
        return api

    def open_broadcast(self):
        api = FakeBroadcastApi(self.broadcast_reply)
        self.broadcasts.append(api)
        return api


class FakeHttpApi:
    replies: list = []
    calls: list = []

    def __init__(self, auth_token=None, region=None) -> None:
        FakeHttpApi.calls.append((auth_token, region))

    def equipment_get_dsk_keys(self, station_sns):
        FakeHttpApi.calls.append(tuple(station_sns))
        reply = FakeHttpApi.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _manager(entry=None, api_cls=None, clock=None, ffmpeg="ffmpeg"):
    popen = FakePopen()
    manager = cm.CameraManager(
        FakeHass(),
        entry or FakeEntry(),
        api_cls=api_cls or FakeApiCls(),
        http_api_cls=FakeHttpApi,
        popen=popen,
        ffmpeg_finder=lambda: ffmpeg,
        clock=clock or time.monotonic,
    )
    manager._ffmpeg_path = ffmpeg
    return manager, popen


def _connected_session(clock=None):
    manager, popen = _manager(clock=clock)
    api = FakeApi()
    api.state = PPPPState.Connected
    manager._begin_session(api, "KEY")
    return manager, popen, api


# ======================================================= manager: session


def test_begin_session_starts_live_with_key_account_and_mode():
    manager, popen, api = _connected_session()
    try:
        assert manager.connected
        assert api.commands[0] == {
            "commandType": START_LIVE,
            "data": {"encryptkey": "KEY", "accountId": "uid-1"},
        }
        assert api.commands[1] == {"commandType": LIVE_MODE_SET, "data": {"mode": 1}}
        assert LIGHT_SWITCH not in api.command_types()  # light never set yet
        assert len(popen.procs) == 1
        assert popen.procs[0].cmd[:1] == ["ffmpeg"]
    finally:
        manager._end_session(api)


def test_video_frame_reaches_ffmpeg_and_latest_jpeg():
    clock = FakeClock()
    manager, popen, api = _connected_session(clock)
    proc = popen.procs[0]
    try:
        assert manager.latest_jpeg() is None
        api.push_video(b"\x00\x00\x00\x01h264-a")
        api.push_video(b"not-video", cmd=P2PCmdType.P2P_JSON_CMD)  # ignored
        api.push_video(b"\x00\x00\x00\x01h264-b")
        manager._session_iteration(api)
        assert _wait_for(lambda: proc.written == b"\x00\x00\x00\x01h264-a\x00\x00\x00\x01h264-b")

        proc.stdout.feed(JPEG_A[:4])
        proc.stdout.feed(JPEG_A[4:] + JPEG_B)
        assert _wait_for(lambda: manager.latest_jpeg() == JPEG_B)
        # Stale after the max age.
        clock.t += 11
        assert manager.latest_jpeg() is None
    finally:
        manager._end_session(api)


def test_garbage_on_video_channel_is_resynced():
    manager, popen, api = _connected_session()
    proc = popen.procs[0]
    try:
        api.chans[1].rx.write(b"\x01\x02garbage")
        api.push_video(b"payload")
        manager._session_iteration(api)
        assert _wait_for(lambda: proc.written == b"payload")
    finally:
        manager._end_session(api)


def test_stall_triggers_live_restart_then_reconnect():
    clock = FakeClock()
    manager, _popen, api = _connected_session(clock)
    try:
        api.commands.clear()
        clock.t += 5  # < initial-frame timeout: nothing yet
        manager._session_iteration(api)
        assert api.commands == []

        clock.t += 1
        api.push_video(b"frame")
        manager._session_iteration(api)  # video flowing
        clock.t += 6  # > stall timeout
        manager._session_iteration(api)
        assert api.command_types() == [CLOSE_LIVE, START_LIVE, LIVE_MODE_SET]

        api.commands.clear()
        clock.t += 4  # START_LIVE gets the initial-frame window again
        manager._session_iteration(api)
        assert api.commands == []
        clock.t += 5  # 9 s without a first frame -> second refresh
        manager._session_iteration(api)
        assert api.command_types() == [CLOSE_LIVE, START_LIVE, LIVE_MODE_SET]

        clock.t += 9  # still nothing: recovery exhausted -> full reconnect
        with pytest.raises(cm._ReconnectNeeded):
            manager._session_iteration(api)
    finally:
        manager._end_session(api)


def test_frame_resets_stall_counter():
    clock = FakeClock()
    manager, _popen, api = _connected_session(clock)
    try:
        clock.t += 9
        manager._session_iteration(api)  # refresh #1 (no initial frame)
        assert manager._stall_tries == 1
        api.push_video(b"frame")
        manager._session_iteration(api)
        assert manager._stall_tries == 0
    finally:
        manager._end_session(api)


def test_link_loss_raises_out_of_the_session():
    manager, _popen, api = _connected_session()
    try:
        api.poll_error = ConnectionResetError("CLOSE")
        with pytest.raises(ConnectionResetError):
            manager._session_iteration(api)
    finally:
        api.poll_error = None
        manager._end_session(api)


def test_end_session_sends_close_live_and_stops_ffmpeg():
    manager, popen, api = _connected_session()
    proc = popen.procs[0]
    manager._end_session(api)
    assert api.command_types()[-1] == CLOSE_LIVE
    assert any(isinstance(p, PktClose) for p in api.sent)
    assert api.sock.closed
    assert proc.terminated and proc.stdin.closed
    assert not manager.connected
    assert manager._pipeline is None


def test_dead_ffmpeg_is_restarted():
    clock = FakeClock()
    manager, popen, api = _connected_session(clock)
    try:
        popen.procs[0].returncode = 1  # ffmpeg crashed
        clock.t += 1  # inside the restart rate limit
        manager._session_iteration(api)
        assert len(popen.procs) == 1
        clock.t += 2
        manager._session_iteration(api)
        assert len(popen.procs) == 2
        api.push_video(b"after-restart")
        manager._session_iteration(api)
        assert _wait_for(lambda: popen.procs[1].written == b"after-restart")
    finally:
        manager._end_session(api)


def test_light_and_resolution_commands():
    manager, _popen, api = _connected_session()
    try:
        notified = []
        manager.async_add_listener(lambda: notified.append(1))
        api.commands.clear()
        manager.set_light(True)
        manager.set_resolution(0)
        manager._session_iteration(api)
        assert api.commands == [
            {"commandType": LIGHT_SWITCH, "data": {"open": True}},
            {"commandType": LIVE_MODE_SET, "data": {"mode": 0}},
        ]
        assert manager.current_light is True
        assert manager.current_mode == 0
        assert notified
        with pytest.raises(ValueError):
            manager.set_resolution(2)
    finally:
        manager._end_session(api)


def test_desired_state_is_reapplied_on_new_session():
    manager, _popen = _manager()
    manager.set_light(False)
    manager.set_resolution(0)
    api = FakeApi()
    api.state = PPPPState.Connected
    manager._begin_session(api, "KEY")
    try:
        assert api.commands == [
            {"commandType": START_LIVE, "data": {"encryptkey": "KEY", "accountId": "uid-1"}},
            {"commandType": LIVE_MODE_SET, "data": {"mode": 0}},
            {"commandType": LIGHT_SWITCH, "data": {"open": False}},
        ]
        api.commands.clear()
        manager._session_iteration(api)  # queued duplicates were dropped
        assert api.commands == []
    finally:
        manager._end_session(api)


# ================================================== manager: key / address


def test_missing_dsk_key_is_fetched_and_stored():
    entry = FakeEntry(p2p_key=None)
    manager, _ = _manager(entry=entry)
    FakeHttpApi.calls = []
    FakeHttpApi.replies = [{"dsk_keys": [{"station_sn": "SN123", "dsk_key": "fresh"}]}]
    assert manager._ensure_p2p_key() == "fresh"
    assert FakeHttpApi.calls == [("tok", "eu"), ("SN123",)]
    assert entry.data["p2p_key"] == "fresh"
    assert manager.hass.config_entries.updates[-1]["p2p_key"] == "fresh"
    # Cached afterwards: no second API call.
    assert manager._ensure_p2p_key() == "fresh"
    assert len(FakeHttpApi.calls) == 2


def test_dsk_key_fetch_failure_is_a_setup_error():
    manager, _ = _manager(entry=FakeEntry(p2p_key=""))
    FakeHttpApi.replies = [OSError("network down")]
    with pytest.raises(cm.CameraSetupError):
        manager._ensure_p2p_key()
    FakeHttpApi.replies = [{"dsk_keys": []}]
    with pytest.raises(cm.CameraSetupError):
        manager._ensure_p2p_key()


def test_connect_uses_stored_ip():
    api_cls = FakeApiCls(reachable=("10.0.0.5",))
    manager, _ = _manager(api_cls=api_cls)
    api = manager._connect()
    assert api.state == PPPPState.Connected and api.host == "10.0.0.5"
    assert api_cls.broadcasts == []
    assert manager.hass.config_entries.updates == []


def test_connect_falls_back_to_lan_search_and_writes_ip_back():
    api_cls = FakeApiCls(reachable=("10.0.0.9",), broadcast_reply=(DUID, "10.0.0.9"))
    entry = FakeEntry()
    manager, _ = _manager(entry=entry, api_cls=api_cls)
    api = manager._connect()
    assert [a.host for a in api_cls.opened] == ["10.0.0.5", "10.0.0.9"]
    assert api_cls.opened[0].sock.closed  # failed attempt released its socket
    assert api_cls.broadcasts[0].sock.closed
    assert api.host == "10.0.0.9" and api.state == PPPPState.Connected
    assert entry.data["printer_ip"] == "10.0.0.9"


def test_lan_search_ignores_other_printers():
    api_cls = FakeApiCls(reachable=(), broadcast_reply=("EUPRAKM-999999-ZZZZZ", "10.0.0.7"))
    manager, _ = _manager(api_cls=api_cls)
    with pytest.raises(cm.CameraSetupError):
        manager._connect()


# ========================================================= worker thread


def test_worker_thread_end_to_end():
    api_cls = FakeApiCls()
    manager, popen = _manager(api_cls=api_cls)
    asyncio.run(manager.async_start())
    try:
        assert _wait_for(lambda: manager.connected)
        api = api_cls.opened[-1]
        assert _wait_for(lambda: bool(popen.procs))
        proc = popen.procs[-1]
        api.push_video(b"h264")
        assert _wait_for(lambda: proc.written == b"h264")
        proc.stdout.feed(JPEG_A)
        assert _wait_for(lambda: manager.latest_jpeg() == JPEG_A)
        manager.set_light(True)
        assert _wait_for(lambda: LIGHT_SWITCH in api.command_types())
    finally:
        asyncio.run(manager.async_stop())
    assert manager._thread is None
    assert api.command_types()[-1] == CLOSE_LIVE
    assert any(isinstance(p, PktClose) for p in api.sent)
    assert proc.terminated and api.sock.closed
    assert not manager.connected


def test_worker_without_ffmpeg_disables_camera():
    manager, popen = _manager(ffmpeg=None)
    manager._run()  # returns immediately
    assert manager.ffmpeg_missing
    assert popen.procs == []
    assert not manager.connected


# ============================================================== entities


class FakeManager:
    def __init__(self) -> None:
        self.connected = True
        self.current_light: bool | None = None
        self.current_mode = 1
        self.frame: bytes | None = None
        self.calls: list = []
        self.listeners: list = []

    def latest_jpeg(self):
        return self.frame

    def set_light(self, on: bool) -> None:
        self.calls.append(("light", on))
        self.current_light = on

    def set_resolution(self, mode: int) -> None:
        self.calls.append(("mode", mode))
        self.current_mode = mode

    def async_add_listener(self, cb):
        self.listeners.append(cb)
        return lambda: None


class FakeCoordinator:
    def __init__(self) -> None:
        self.data = PrinterState(online=True)

    def async_add_listener(self, cb):
        return lambda: None


def test_camera_entity_availability_and_image():
    mgr = FakeManager()
    cam = camera_platform.AnkerMakeCamera(FakeEntry(), FakeCoordinator(), mgr)
    assert cam.unique_id == "SN123_camera"
    assert cam.name == "Camera"
    assert cam.icon == "mdi:camera"
    assert cam.device_info["identifiers"] == {("ankermake", "SN123")}
    assert cam.available is False
    assert cam.is_streaming is False
    assert asyncio.run(cam.async_camera_image()) is None

    mgr.frame = JPEG_A
    assert cam.available is True
    assert cam.is_streaming is True
    assert asyncio.run(cam.async_camera_image(width=320, height=240)) == JPEG_A


def test_light_switch_maps_to_manager():
    mgr = FakeManager()
    sw = switch_platform.AnkerMakeCameraLightSwitch(FakeEntry(), FakeCoordinator(), mgr)
    assert sw.unique_id == "SN123_camera_light"
    assert sw.name == "Camera light"
    assert sw.is_on is None and sw.assumed_state
    asyncio.run(sw.async_turn_on())
    assert sw.is_on is True
    asyncio.run(sw.async_turn_off())
    assert sw.is_on is False
    assert mgr.calls == [("light", True), ("light", False)]
    assert sw.available is True
    mgr.connected = False
    assert sw.available is False


def test_resolution_select_maps_options():
    mgr = FakeManager()
    sel = select_platform.AnkerMakeCameraResolutionSelect(FakeEntry(), FakeCoordinator(), mgr)
    assert sel.unique_id == "SN123_camera_resolution"
    assert sel.name == "Camera resolution"
    assert sel.options == ["sd", "hd"]
    assert sel.current_option == "hd"
    asyncio.run(sel.async_select_option("sd"))
    assert mgr.calls == [("mode", 0)]
    assert sel.current_option == "sd"
    asyncio.run(sel.async_select_option("hd"))
    assert mgr.calls[-1] == ("mode", 1)


def test_camera_entities_listen_to_manager():
    mgr = FakeManager()
    sw = switch_platform.AnkerMakeCameraLightSwitch(FakeEntry(), FakeCoordinator(), mgr)
    sw.async_on_remove = lambda remove: None
    asyncio.run(sw.async_added_to_hass())
    assert mgr.listeners == [sw._handle_coordinator_update]


def test_pipeline_write_after_death_reports_false():
    popen = FakePopen()
    frames: list[bytes] = []
    pipe = cm.FfmpegPipeline("ffmpeg", frames.append, popen=popen)
    pipe.start()
    proc = popen.procs[0]
    assert pipe.write(b"a") is True
    assert _wait_for(lambda: proc.written == b"a")
    proc.returncode = 1
    assert pipe.write(b"b") is False
    assert not pipe.alive
    threads = list(pipe._threads)
    pipe.stop()
    assert proc.stdin.closed
    assert not any(t.is_alive() for t in threads)


# ============================================== config flow: DSK key capture

from custom_components.ankermake import config_flow  # noqa: E402
from libflagship.httpapi import APIError  # noqa: E402


class _FlowHass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


def _patch_http(monkeypatch, dsk_reply):
    class Passport:
        def __init__(self, **kwargs):
            pass

        def profile(self):
            return {"user_id": "uid-1", "email": "a@b.c"}

    class App:
        def __init__(self, **kwargs):
            pass

        def query_fdm_list(self):
            return [
                {"station_sn": "SN2", "station_id": 2, "p2p_did": DUID},
                {"station_sn": "SN123", "station_id": 1, "p2p_did": DUID,
                 "ip_addr": "10.0.0.5", "station_name": "My M5"},
            ]

        def equipment_get_dsk_keys(self, station_sns):
            assert station_sns == ["SN123", "SN2"]
            if isinstance(dsk_reply, Exception):
                raise dsk_reply
            return dsk_reply

    monkeypatch.setattr(config_flow, "AnkerHTTPPassportApiV1", Passport)
    monkeypatch.setattr(config_flow, "AnkerHTTPAppApiV1", App)


def test_config_flow_captures_dsk_key(monkeypatch):
    _patch_http(monkeypatch, {"dsk_keys": [{"station_sn": "SN123", "dsk_key": "k1"}]})
    flow = config_flow.AnkerMakeConfigFlow()
    flow.hass = _FlowHass()
    profile, printers = asyncio.run(flow._async_fetch_printers("tok", "eu"))
    assert [p["station_sn"] for p in printers] == ["SN123", "SN2"]
    assert printers[0][config_flow.DSK_KEY_FIELD] == "k1"
    assert printers[1][config_flow.DSK_KEY_FIELD] is None
    data = config_flow._build_entry_data(
        {"auth_token": "tok", "region": "eu", "profile": profile}, printers[0]
    )
    assert data["p2p_key"] == "k1"
    assert data["p2p_duid"] == DUID and data["printer_ip"] == "10.0.0.5"
    assert "***" not in json.dumps(data)


def test_config_flow_survives_dsk_key_failure(monkeypatch):
    _patch_http(monkeypatch, APIError("denied"))
    flow = config_flow.AnkerMakeConfigFlow()
    flow.hass = _FlowHass()
    _profile, printers = asyncio.run(flow._async_fetch_printers("tok", "eu"))
    assert len(printers) == 2
    assert all(p[config_flow.DSK_KEY_FIELD] is None for p in printers)


def test_options_flow_keeps_stored_camera_key_and_ip():
    class Entries:
        def __init__(self):
            self.updated = None

        def async_update_entry(self, entry, data, title):
            self.updated = data

        def async_schedule_reload(self, entry_id):
            pass

    class Hass:
        config_entries = Entries()

    class Entry:
        entry_id = "e1"
        title = "My M5"
        data = {"printer_sn": "SN123", "password": "pw",
                "p2p_key": "stored", "printer_ip": "10.0.0.9"}

    class Flow(config_flow.AnkerMakeOptionsFlow):
        config_entry = Entry

    flow = Flow()
    flow.hass = Hass()
    flow.flow_id = "f1"
    flow.handler = "e1"
    flow._resolved = {"auth_token": "tok", "region": "eu",
                      "profile": {"user_id": "uid-1", "email": "a@b.c"}}
    asyncio.run(flow._async_create_for_printer(
        {"station_sn": "SN123", config_flow.DSK_KEY_FIELD: None, "ip_addr": None}
    ))
    assert Hass.config_entries.updated["p2p_key"] == "stored"
    assert Hass.config_entries.updated["printer_ip"] == "10.0.0.9"
