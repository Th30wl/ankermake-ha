"""Camera session for the AnkerMake M5 integration.

The M5 camera is not on the cloud MQTT link: it streams H.264 over the PPPP
LAN protocol (UDP, printer port 32108). This module owns that session and an
ffmpeg pipeline that turns the H.264 stream into JPEG stills:

    printer --PPPP/UDP--> worker thread --H.264--> ffmpeg --MJPEG--> reader
                                                                     thread
                                                    latest JPEG <----/

Threading model (mirrors ``coordinator.py``)
--------------------------------------------
- One daemon worker thread owns the PPPP api object: it connects (directed
  LAN connect, broadcast discovery fallback), pumps UDP packets (ACKs keep the
  printer streaming), forwards video frames to ffmpeg, sends the live-view
  commands and recovers from stalls. No asyncio inside the worker.
- ``FfmpegPipeline`` runs two helper threads (stdin writer, stdout reader);
  the reader keeps ONLY the latest JPEG under a lock.
- The event loop talks to the manager through plain methods
  (``latest_jpeg``, ``set_light``, ``set_resolution``); commands are queued for
  the worker. Listener callbacks are dispatched onto the event loop with
  ``hass.loop.call_soon_threadsafe``; config entry write-backs (discovered IP,
  fetched DSK key) are applied on the event loop the same way.

The printer accepts exactly ONE PPPP session at a time; this manager is the
only PPPP user in the integration.

``MjpegSplitter`` / ``build_ffmpeg_command`` / ``find_ffmpeg`` are pure
helpers without Home Assistant dependencies.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

# Make the vendored libflagship package importable (same as coordinator.py).
_VENDOR_DIR = str(Path(__file__).parent)
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

from libflagship.httpapi import AnkerHTTPAppApiV1
from libflagship.pppp import (
    Duid,
    P2PCmdType,
    P2PSubCmdType,
    PktClose,
    PktLanSearch,
    PktPunchPkt,
    Xzyh,
)
from libflagship.ppppapi import AnkerPPPPAsyncApi, PPPPState

from .const import (
    CAMERA_FPS,
    CAMERA_FRAME_MAX_AGE,
    CAMERA_INITIAL_FRAME_TIMEOUT,
    CAMERA_LIVE_REFRESH_COOLDOWN,
    CAMERA_MODE_HD,
    CAMERA_MODE_SD,
    CAMERA_PPPP_CONNECT_TIMEOUT,
    CAMERA_STALL_MAX_RETRIES,
    CAMERA_STALL_TIMEOUT,
    CONF_AUTH_TOKEN,
    CONF_P2P_DUID,
    CONF_P2P_KEY,
    CONF_PRINTER_IP,
    CONF_PRINTER_SN,
    CONF_REGION,
    CONF_USER_ID,
)
from .models import extract_dsk_key

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# --- JPEG / ffmpeg ------------------------------------------------------------
JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"
MJPEG_MAX_BUFFER = 4 * 1024 * 1024   # drop a partial frame beyond this size
MJPEG_READ_CHUNK = 64 * 1024
FFMPEG_FALLBACK_PATH = "/usr/bin/ffmpeg"
FFMPEG_STOP_TIMEOUT = 2.0            # terminate -> wait -> kill
FFMPEG_RESTART_MIN_INTERVAL = 2.0    # s between two decoder restarts
FFMPEG_WRITE_QUEUE = 512             # H.264 chunks buffered for ffmpeg stdin

# --- PPPP session -----------------------------------------------------------
POLL_TIMEOUT = 0.05                  # blocking part of one pump iteration
POLL_DRAIN_MAX = 4096                # non-blocking polls per iteration
RX_GAP_MAX_QUEUED = 8                # realtime gap skip on the video channel
XZYH_HEADER_LEN = 16
XZYH_MAX_LEN = 4 * 1024 * 1024       # larger "lengths" mean a desynced stream
VIDEO_CHANNEL = 1
LIVE_RESTART_GAP = 0.25              # s between CLOSE_LIVE and START_LIVE
CLOSE_FLUSH_TIME = 0.2               # s to pump after CLOSE_LIVE on shutdown
LAN_SEARCH_TIMEOUT = 2.0
LAN_SEARCH_ATTEMPTS = 3
STOP_JOIN_TIMEOUT = 10

# Reconnect backoff (same shape as the MQTT coordinator).
BACKOFF_SCHEDULE = (5, 10, 20, 30)
BACKOFF_CAP = 60
BACKOFF_RESET_UPTIME = 60

_PARSE_ERRORS = (ValueError, AssertionError, IndexError, struct.error)


class CameraSetupError(Exception):
    """The camera session cannot be started (missing key/duid, no printer)."""


class _ReconnectNeeded(Exception):
    """Stall recovery exhausted: tear the PPPP session down and reconnect."""


# ============================================================ pure helpers


class MjpegSplitter:
    """Split a raw MJPEG byte stream into JPEG frames by SOI/EOI markers.

    Bytes before the first SOI are discarded; a frame whose EOI does not show
    up within ``max_buffer`` bytes is dropped rather than buffered forever.
    """

    def __init__(self, max_buffer: int = MJPEG_MAX_BUFFER) -> None:
        self._buf = bytearray()
        self._max_buffer = max_buffer

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add ``chunk``; return every frame completed by it (in order)."""
        buf = self._buf
        buf.extend(chunk)
        frames: list[bytes] = []
        while True:
            start = buf.find(JPEG_SOI)
            if start < 0:
                # Keep one byte: it may be the 0xFF of a split SOI marker.
                if len(buf) > 1:
                    del buf[:-1]
                break
            end = buf.find(JPEG_EOI, start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                if len(buf) > self._max_buffer:
                    buf.clear()
                break
            frames.append(bytes(buf[start : end + 2]))
            del buf[: end + 2]
        return frames

    @property
    def buffered(self) -> int:
        """Bytes currently held back (incomplete frame)."""
        return len(self._buf)


def find_ffmpeg() -> str | None:
    """Locate the ffmpeg binary (PATH first, then the HA container path)."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    if os.path.isfile(FFMPEG_FALLBACK_PATH) and os.access(FFMPEG_FALLBACK_PATH, os.X_OK):
        return FFMPEG_FALLBACK_PATH
    return None


def build_ffmpeg_command(ffmpeg_path: str, fps: int = CAMERA_FPS) -> list[str]:
    """ffmpeg: raw H.264 on stdin -> MJPEG (image2pipe) on stdout."""
    return [
        ffmpeg_path,
        "-loglevel", "error",
        "-nostdin",
        "-f", "h264",
        "-i", "pipe:0",
        "-an", "-sn", "-dn",
        "-r", str(fps),
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-q:v", "5",
        "pipe:1",
    ]


def build_api_command(sub_cmd: int, **kwargs: Any) -> bytes:
    """JSON body of a PPPP ``P2P_JSON_CMD`` (see web/service/pppp.py)."""
    return json.dumps({"commandType": int(sub_cmd), **kwargs}).encode()


# ========================================================== ffmpeg pipeline


class FfmpegPipeline:
    """One ffmpeg process: H.264 in via a writer thread, JPEGs out via a reader.

    ``write`` never blocks the PPPP worker: chunks go through a bounded queue
    (dropped when full). Once ffmpeg dies or a write fails, ``alive`` turns
    False and the owner starts a fresh pipeline.
    """

    def __init__(
        self,
        ffmpeg_path: str,
        on_frame: Callable[[bytes], None],
        *,
        popen: Callable[..., Any] = subprocess.Popen,
        fps: int = CAMERA_FPS,
    ) -> None:
        self._cmd = build_ffmpeg_command(ffmpeg_path, fps)
        self._on_frame = on_frame
        self._popen = popen
        self._proc: Any = None
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=FFMPEG_WRITE_QUEUE)
        self._dead = threading.Event()
        self._threads: list[threading.Thread] = []
        self.dropped_chunks = 0

    @property
    def proc(self) -> Any:
        """The ffmpeg process (None before ``start``)."""
        return self._proc

    @property
    def alive(self) -> bool:
        """True while ffmpeg runs and its pipes work."""
        proc = self._proc
        return proc is not None and not self._dead.is_set() and proc.poll() is None

    def start(self) -> None:
        """Spawn ffmpeg and the two pipe threads. Raises OSError on failure."""
        self._proc = self._popen(
            self._cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        for target, name in (
            (self._write_loop, "ankermake-ffmpeg-writer"),
            (self._read_loop, "ankermake-ffmpeg-reader"),
        ):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()

    def write(self, data: bytes) -> bool:
        """Queue H.264 bytes for ffmpeg; False if the pipeline is dead."""
        if not self.alive:
            return False
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            self.dropped_chunks += 1
        return True

    def _write_loop(self) -> None:
        stdin = self._proc.stdin
        try:
            while True:
                chunk = self._queue.get()
                if chunk is None:
                    return
                stdin.write(chunk)
                stdin.flush()
        except (OSError, ValueError) as err:
            # BrokenPipe (ffmpeg exited) or the pipe was closed under us.
            if not self._dead.is_set():
                _LOGGER.debug("AnkerMake camera: ffmpeg stdin failed: %s", err)
        finally:
            self._dead.set()

    def _read_loop(self) -> None:
        stdout = self._proc.stdout
        read = getattr(stdout, "read1", None) or stdout.read
        splitter = MjpegSplitter()
        try:
            while True:
                chunk = read(MJPEG_READ_CHUNK)
                if not chunk:
                    return  # EOF: ffmpeg exited
                for frame in splitter.feed(chunk):
                    self._on_frame(frame)
        except (OSError, ValueError) as err:
            if not self._dead.is_set():
                _LOGGER.debug("AnkerMake camera: ffmpeg stdout failed: %s", err)
        finally:
            self._dead.set()

    def stop(self) -> None:
        """Close stdin, terminate ffmpeg (terminate -> wait 2 s -> kill), join."""
        self._dead.set()
        # Unblock the writer (drop pending chunks to make room for the sentinel).
        while True:
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=FFMPEG_STOP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=FFMPEG_STOP_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        _LOGGER.warning("AnkerMake camera: ffmpeg did not exit")
                except OSError:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except (OSError, ValueError):
                pass
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current:
                thread.join(FFMPEG_STOP_TIMEOUT)
        self._threads = []


# ============================================================ the manager


class CameraManager:
    """Own the PPPP camera session and the ffmpeg decoder for one printer."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        api_cls: Any = AnkerPPPPAsyncApi,
        http_api_cls: Any = AnkerHTTPAppApiV1,
        popen: Callable[..., Any] = subprocess.Popen,
        ffmpeg_finder: Callable[[], str | None] = find_ffmpeg,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the manager (no I/O; ``async_start`` spawns the worker)."""
        self.hass = hass
        self._entry = entry
        self._api_cls = api_cls
        self._http_api_cls = http_api_cls
        self._popen = popen
        self._ffmpeg_finder = ffmpeg_finder
        self._clock = clock

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._commands: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._listeners: list[Callable[[], None]] = []
        self._notify_scheduled = False

        # Latest decoded frame (written by the ffmpeg reader thread).
        self._frame_lock = threading.Lock()
        self._latest_jpeg: bytes | None = None
        self._latest_at = 0.0
        self._was_fresh = False

        # Desired state (set from the event loop, applied by the worker).
        self._mode = CAMERA_MODE_HD
        self._light: bool | None = None

        # Worker-owned session state.
        self._api: Any = None
        self._pipeline: FfmpegPipeline | None = None
        self._ffmpeg_path: str | None = None
        self._pipeline_started_at = 0.0
        self._p2p_key: str | None = None
        self._connected = False
        self.ffmpeg_missing = False
        self._reset_live_state()

    # ------------------------------------------------------------ public API

    @property
    def connected(self) -> bool:
        """True while a PPPP session to the printer is up."""
        return self._connected

    @property
    def current_mode(self) -> int:
        """Selected live-view mode (``CAMERA_MODE_SD`` / ``CAMERA_MODE_HD``)."""
        return self._mode

    @property
    def current_light(self) -> bool | None:
        """Last light state set through HA (None = never set, unknown)."""
        return self._light

    def latest_jpeg(self) -> bytes | None:
        """Most recent JPEG frame, or None if none arrived within the max age."""
        with self._frame_lock:
            if self._latest_jpeg is None:
                return None
            if self._clock() - self._latest_at > CAMERA_FRAME_MAX_AGE:
                return None
            return self._latest_jpeg

    def set_light(self, on: bool) -> None:
        """Switch the chamber light (applied now or on the next session)."""
        self._light = bool(on)
        self._commands.put(("light", self._light))
        self._notify()

    def set_resolution(self, mode: int) -> None:
        """Select SD (0) or HD (1) live view."""
        if mode not in (CAMERA_MODE_SD, CAMERA_MODE_HD):
            raise ValueError(f"Unsupported camera mode {mode!r}")
        self._mode = mode
        self._commands.put(("mode", mode))
        self._notify()

    # ------------------------------------------------------------- listeners

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener (called on the event loop); returns the remover."""
        self._listeners.append(listener)

        def _remove() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return _remove

    def _notify(self) -> None:
        """Schedule one coalesced listener update on the event loop."""
        if self._notify_scheduled:
            return
        self._notify_scheduled = True
        if not self._call_soon(self._flush_listeners):
            self._notify_scheduled = False

    def _flush_listeners(self) -> None:
        self._notify_scheduled = False
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one bad listener must not stop the rest
                _LOGGER.exception("AnkerMake camera listener failed")

    def _call_soon(self, callback: Callable[[], None]) -> bool:
        """Run ``callback`` on the event loop (thread-safe); False if closed."""
        loop = self.hass.loop
        if loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(callback)
        except RuntimeError:
            return False  # loop shutting down
        return True

    def _update_entry(self, changes: dict[str, Any]) -> None:
        """Write ``changes`` into the config entry data (on the event loop)."""
        entry = self._entry

        def _apply() -> None:
            data = {**entry.data, **changes}
            if data != dict(entry.data):
                self.hass.config_entries.async_update_entry(entry, data=data)

        self._call_soon(_apply)

    # ------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        """Spawn the camera worker thread."""
        sn = self._entry.data.get(CONF_PRINTER_SN, "printer")
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"ankermake-camera-{sn}", daemon=True
        )
        self._thread.start()

    async def async_stop(self) -> None:
        """Stop the worker (it sends CLOSE_LIVE and stops ffmpeg on its way out)."""
        await self.hass.async_add_executor_job(self.stop)

    def stop(self, timeout: float = STOP_JOIN_TIMEOUT) -> None:
        """Blocking stop: signal the worker and wait for it (bounded)."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                _LOGGER.debug("AnkerMake camera worker still running after stop")
        self._thread = None

    # ---------------------------------------------------------------- worker

    def _run(self) -> None:
        """Worker thread: session, reconnect with backoff, until stopped."""
        self._ffmpeg_path = self._ffmpeg_finder()
        if not self._ffmpeg_path:
            self.ffmpeg_missing = True
            _LOGGER.warning(
                "AnkerMake camera disabled: ffmpeg was not found "
                "(PATH or %s)", FFMPEG_FALLBACK_PATH
            )
            self._notify()
            return

        attempt = 0
        while not self._stop.is_set():
            started = time.monotonic()
            api = None
            try:
                key = self._ensure_p2p_key()
                api = self._connect()
                self._run_session(api, key)
            except CameraSetupError as err:
                if not self._stop.is_set():
                    _LOGGER.warning("AnkerMake camera unavailable: %s", err)
            except _ReconnectNeeded:
                _LOGGER.warning("AnkerMake camera: stall recovery exhausted, reconnecting")
            except Exception as err:  # noqa: BLE001 - keep the worker alive
                if not self._stop.is_set():
                    _LOGGER.warning(
                        "AnkerMake camera session ended: %s", err or type(err).__name__
                    )
            finally:
                self._end_session(api)

            if self._stop.is_set():
                break
            if time.monotonic() - started >= BACKOFF_RESET_UPTIME:
                attempt = 0
            delay = BACKOFF_SCHEDULE[attempt] if attempt < len(BACKOFF_SCHEDULE) else BACKOFF_CAP
            attempt += 1
            _LOGGER.debug("AnkerMake camera reconnecting in %s s", delay)
            self._wait(delay)
        _LOGGER.debug("AnkerMake camera worker stopped")

    def _wait(self, delay: float) -> None:
        """Sleep up to ``delay`` s (stop-aware), keeping availability fresh."""
        deadline = time.monotonic() + delay
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, 1.0))
            self._check_fresh()

    # ------------------------------------------------------ DSK key / address

    def _ensure_p2p_key(self) -> str:
        """Return the live-view key; fetch (and store) it when the entry lacks it."""
        key = self._p2p_key or self._entry.data.get(CONF_P2P_KEY)
        if key:
            self._p2p_key = str(key)
            return self._p2p_key
        data = self._entry.data
        sn = str(data.get(CONF_PRINTER_SN) or "")
        token = data.get(CONF_AUTH_TOKEN)
        if not sn or not token:
            raise CameraSetupError("no printer serial / auth token to fetch the camera key")
        api = self._http_api_cls(auth_token=token, region=data.get(CONF_REGION) or "eu")
        try:
            response = api.equipment_get_dsk_keys(station_sns=[sn])
        except Exception as err:  # noqa: BLE001 - APIError, requests errors, ...
            raise CameraSetupError(f"could not fetch the camera key: {err}") from err
        key = extract_dsk_key(response, sn)
        if not key:
            raise CameraSetupError("the AnkerMake API returned no camera key")
        self._p2p_key = key
        self._update_entry({CONF_P2P_KEY: key})
        _LOGGER.info("AnkerMake camera: fetched and stored the PPPP key")
        return key

    def _connect(self) -> Any:
        """Open the PPPP session: stored IP first, then LAN discovery."""
        data = self._entry.data
        duid = str(data.get(CONF_P2P_DUID) or "")
        if not duid:
            raise CameraSetupError("the printer has no PPPP device id (p2p_duid)")
        ip = str(data.get(CONF_PRINTER_IP) or "").strip()
        if ip:
            try:
                return self._open_session(duid, ip)
            except OSError as err:
                _LOGGER.info(
                    "AnkerMake camera: PPPP connect to %s failed (%s); "
                    "trying LAN discovery", ip, err or type(err).__name__,
                )
        if self._stop.is_set():
            raise CameraSetupError("stopped")
        found = self._lan_search(duid)
        if not found:
            raise CameraSetupError(
                "printer not found on the LAN (needs UDP 32108 to the printer)"
            )
        if found == ip:
            raise ConnectionError(f"printer at {ip} did not accept a PPPP session")
        api = self._open_session(duid, found)
        _LOGGER.info("AnkerMake camera: printer found at %s (was %s)", found, ip or "unset")
        self._update_entry({CONF_PRINTER_IP: found})
        return api

    def _open_session(self, duid: str, ip: str) -> Any:
        """Directed PPPP LAN handshake; returns a Connected api or raises OSError."""
        api = self._api_cls.open_lan(Duid.from_string(duid), host=ip)
        try:
            api.connect_lan_search()
            deadline = time.monotonic() + CAMERA_PPPP_CONNECT_TIMEOUT
            while api.state != PPPPState.Connected:
                if self._stop.is_set():
                    raise ConnectionAbortedError("stopping")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("PPPP handshake timed out")
                try:
                    api.process(api.recv(timeout=min(remaining, 0.5)))
                except TimeoutError:
                    continue
                except _PARSE_ERRORS:
                    continue
        except BaseException:
            _close_socket(api)
            raise
        return api

    def _lan_search(self, duid: str) -> str | None:
        """Broadcast a PPPP LAN search; return the IP answering for ``duid``."""
        try:
            api = self._api_cls.open_broadcast()
        except OSError as err:
            _LOGGER.debug("AnkerMake camera: LAN search unavailable: %s", err)
            return None
        api.state = PPPPState.Connected  # lets send()/recv() run on the raw socket
        try:
            per_attempt = LAN_SEARCH_TIMEOUT / LAN_SEARCH_ATTEMPTS
            for _ in range(LAN_SEARCH_ATTEMPTS):
                if self._stop.is_set():
                    return None
                api.send(PktLanSearch())
                deadline = time.monotonic() + per_attempt
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        msg = api.recv(timeout=max(0.05, remaining))
                    except TimeoutError:
                        break
                    except _PARSE_ERRORS:
                        continue
                    if isinstance(msg, PktPunchPkt) and str(msg.duid) == duid:
                        return str(api.addr[0])
        except OSError as err:
            _LOGGER.debug("AnkerMake camera: LAN search failed: %s", err)
        finally:
            _close_socket(api)
        return None

    # --------------------------------------------------------------- session

    def _reset_live_state(self) -> None:
        self._live_started_at: float | None = None
        self._last_frame_at: float | None = None
        self._last_refresh_at = 0.0
        self._stall_tries = 0

    def _run_session(self, api: Any, key: str) -> None:
        """Run one connected session until stop / link loss / stall exhaustion."""
        self._begin_session(api, key)
        while not self._stop.is_set():
            self._session_iteration(api)

    def _begin_session(self, api: Any, key: str) -> None:
        """Session is up: start ffmpeg, START_LIVE, re-apply mode and light."""
        self._api = api
        self._p2p_key = key
        self._connected = True
        _LOGGER.info("AnkerMake camera: PPPP session established")
        # Queued commands are superseded by re-applying the desired state.
        while True:
            try:
                self._commands.get_nowait()
            except queue.Empty:
                break
        self._start_pipeline()
        self._start_live(api)
        if self._light is not None:
            self._send_light(api, self._light)
        self._notify()

    def _session_iteration(self, api: Any, now: float | None = None) -> None:
        """One pump step: UDP in/out, frames, commands, ffmpeg and stall checks."""
        if self._poll(api, POLL_TIMEOUT) is not None:
            for _ in range(POLL_DRAIN_MAX):
                if self._poll(api, 0) is None:
                    break
        if api.state != PPPPState.Connected:
            raise ConnectionError("PPPP session disconnected")
        chans = api.chans
        if len(chans) > VIDEO_CHANNEL:
            chans[VIDEO_CHANNEL].skip_rx_gap(max_queued=RX_GAP_MAX_QUEUED)
        self._drain_channels(api)
        self._process_commands(api)
        self._check_pipeline()
        self._check_stall(api, self._clock() if now is None else now)
        self._check_fresh()

    def _end_session(self, api: Any) -> None:
        """Tear down: CLOSE_LIVE, PPPP CLOSE, socket, ffmpeg (all best effort)."""
        was_connected = self._connected
        self._connected = False
        self._api = None
        if api is not None:
            if getattr(api, "state", None) == PPPPState.Connected:
                try:
                    self._api_command(api, P2PSubCmdType.CLOSE_LIVE)
                    # send_xzyh only queues; pump so it actually goes out.
                    for _ in range(_poll_count(CLOSE_FLUSH_TIME)):
                        self._poll(api, POLL_TIMEOUT)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("AnkerMake camera: CLOSE_LIVE failed", exc_info=True)
                try:
                    api.send(PktClose())
                except Exception:  # noqa: BLE001
                    pass
            try:
                api.state = PPPPState.Disconnected
            except Exception:  # noqa: BLE001
                pass
            _close_socket(api)
        self._stop_pipeline()
        self._reset_live_state()
        if was_connected:
            _LOGGER.info("AnkerMake camera: PPPP session closed")
        self._check_fresh()
        self._notify()

    def _poll(self, api: Any, timeout: float) -> Any:
        """One api.poll(); malformed datagrams are skipped, link errors raise."""
        try:
            return api.poll(timeout=timeout)
        except _PARSE_ERRORS as err:
            _LOGGER.debug("AnkerMake camera: ignoring malformed PPPP packet: %s", err)
            return None

    # --------------------------------------------------------- live commands

    def _api_command(self, api: Any, sub_cmd: int, **kwargs: Any) -> None:
        api.send_xzyh(
            build_api_command(sub_cmd, **kwargs), cmd=P2PCmdType.P2P_JSON_CMD, block=False
        )

    def _start_live(self, api: Any) -> None:
        self._api_command(
            api,
            P2PSubCmdType.START_LIVE,
            data={"encryptkey": self._p2p_key, "accountId": self._entry.data.get(CONF_USER_ID)},
        )
        self._api_command(api, P2PSubCmdType.LIVE_MODE_SET, data={"mode": self._mode})
        self._live_started_at = self._clock()
        self._last_frame_at = None

    def _send_light(self, api: Any, on: bool) -> None:
        self._api_command(api, P2PSubCmdType.LIGHT_STATE_SWITCH, data={"open": bool(on)})

    def _process_commands(self, api: Any) -> None:
        while True:
            try:
                kind, value = self._commands.get_nowait()
            except queue.Empty:
                return
            if kind == "light":
                self._send_light(api, value)
            elif kind == "mode":
                self._api_command(api, P2PSubCmdType.LIVE_MODE_SET, data={"mode": value})

    def _check_stall(self, api: Any, now: float) -> None:
        """No frames -> CLOSE_LIVE + START_LIVE; too many tries -> reconnect."""
        if self._last_frame_at is not None:
            stalled = now - self._last_frame_at > CAMERA_STALL_TIMEOUT
        elif self._live_started_at is not None:
            stalled = now - self._live_started_at > CAMERA_INITIAL_FRAME_TIMEOUT
        else:
            stalled = False
        if not stalled or now - self._last_refresh_at < CAMERA_LIVE_REFRESH_COOLDOWN:
            return
        if self._stall_tries >= CAMERA_STALL_MAX_RETRIES:
            raise _ReconnectNeeded
        self._stall_tries += 1
        self._last_refresh_at = now
        _LOGGER.info(
            "AnkerMake camera: no video, restarting live view (attempt %s/%s)",
            self._stall_tries, CAMERA_STALL_MAX_RETRIES,
        )
        self._api_command(api, P2PSubCmdType.CLOSE_LIVE)
        self._pump_for(api, LIVE_RESTART_GAP)
        self._start_live(api)

    def _pump_for(self, api: Any, seconds: float) -> None:
        """Keep ACKing/draining for about ``seconds`` (bounded poll count)."""
        for _ in range(_poll_count(seconds)):
            if self._stop.is_set():
                return
            self._poll(api, POLL_TIMEOUT)
            self._drain_channels(api)

    # ------------------------------------------------------------ video data

    def _drain_channels(self, api: Any) -> None:
        """Read every complete XZYH message from every channel."""
        for index, chan in enumerate(api.chans):
            while True:
                msg = self._read_xzyh(chan)
                if msg is None:
                    break
                self._handle_xzyh(index, msg)

    @staticmethod
    def _read_xzyh(chan: Any) -> Any:
        """Pop one complete XZYH message off a channel (None if incomplete)."""
        with chan.lock:
            while True:
                hdr = chan.peek(XZYH_HEADER_LEN, timeout=0)
                if not hdr:
                    return None
                msg = None
                if hdr[:4] == b"XZYH":
                    try:
                        msg = Xzyh.parse(hdr)[0]
                    except _PARSE_ERRORS:
                        msg = None
                if msg is None or msg.len > XZYH_MAX_LEN:
                    # Garbage / lost packets: skip to the next XZYH marker.
                    if chan.rx.resync(b"XZYH"):
                        continue
                    return None
                pkt = chan.read(msg.len + XZYH_HEADER_LEN, timeout=0)
                if not pkt:
                    return None
                msg.data = pkt[XZYH_HEADER_LEN:]
                return msg

    def _handle_xzyh(self, chan: int, msg: Any) -> None:
        if chan != VIDEO_CHANNEL or msg.cmd != P2PCmdType.APP_CMD_VIDEO_FRAME:
            _LOGGER.debug("AnkerMake camera: ignoring XZYH cmd %r on channel %s", msg.cmd, chan)
            return
        self._last_frame_at = self._clock()
        self._stall_tries = 0
        pipeline = self._pipeline
        if pipeline is not None and msg.data:
            pipeline.write(bytes(msg.data))

    # ---------------------------------------------------------- ffmpeg/frames

    def _on_jpeg(self, jpeg: bytes) -> None:
        """ffmpeg reader thread: keep only the newest frame."""
        with self._frame_lock:
            self._latest_jpeg = jpeg
            self._latest_at = self._clock()

    def _start_pipeline(self) -> None:
        self._stop_pipeline()
        pipeline = FfmpegPipeline(self._ffmpeg_path or "ffmpeg", self._on_jpeg, popen=self._popen)
        self._pipeline_started_at = self._clock()
        try:
            pipeline.start()
        except OSError as err:
            _LOGGER.warning("AnkerMake camera: could not start ffmpeg: %s", err)
            return
        self._pipeline = pipeline

    def _stop_pipeline(self) -> None:
        pipeline, self._pipeline = self._pipeline, None
        if pipeline is not None:
            pipeline.stop()

    def _check_pipeline(self) -> None:
        """Restart a dead ffmpeg (rate-limited); the decoder resyncs mid-stream."""
        pipeline = self._pipeline
        if pipeline is not None and pipeline.alive:
            return
        if self._clock() - self._pipeline_started_at < FFMPEG_RESTART_MIN_INTERVAL:
            return
        if pipeline is not None:
            _LOGGER.info("AnkerMake camera: ffmpeg exited, restarting the decoder")
        self._start_pipeline()

    def _check_fresh(self) -> None:
        """Notify listeners when a fresh picture appears or goes stale."""
        fresh = self.latest_jpeg() is not None
        if fresh != self._was_fresh:
            self._was_fresh = fresh
            self._notify()


def _poll_count(seconds: float) -> int:
    """Number of ``POLL_TIMEOUT`` polls covering ``seconds`` (at least one)."""
    return max(1, round(seconds / POLL_TIMEOUT))


def _close_socket(api: Any) -> None:
    """Best-effort close of a PPPP api's UDP socket."""
    sock = getattr(api, "sock", None)
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass
