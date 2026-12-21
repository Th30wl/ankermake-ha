"""Constants for the AnkerMake M5 integration."""
from __future__ import annotations

DOMAIN = "ankermake"

PLATFORMS = ["sensor", "number", "button", "camera", "switch", "select"]

# --- Config entry data keys -------------------------------------------------
CONF_AUTH_TOKEN = "auth_token"      # AnkerMake/eufyMake API auth token
CONF_REGION = "region"              # "eu" or "us"
CONF_USER_ID = "user_id"            # from HTTPS API profile
CONF_EMAIL = "email"                # from HTTPS API profile (also MQTT password)
CONF_PRINTER_SN = "printer_sn"      # station serial number (unique id)
CONF_PRINTER_NAME = "printer_name"
CONF_PRINTER_MODEL = "printer_model"
CONF_MQTT_KEY = "mqtt_key"          # per-printer AES key, hex-encoded
CONF_MQTT_USERNAME = "mqtt_username"  # "eufy_<user_id>"
CONF_MQTT_PASSWORD = "mqtt_password"   # account email
CONF_PASSWORD = "password"         # account password (only stored after a direct login)
CONF_PRINTER_IP = "printer_ip"      # PPPP/LAN address (camera; refreshed by LAN discovery)
CONF_P2P_DUID = "p2p_duid"          # PPPP device id (camera)
CONF_P2P_KEY = "p2p_key"            # PPPP DSK key = live-view "encryptkey" (camera)

# --- MQTT broker ------------------------------------------------------------
REGIONS = ("eu", "us")
MQTT_SERVERS = {
    "eu": "make-mqtt-eu.ankermake.com",
    "us": "make-mqtt.ankermake.com",
}
MQTT_PORT = 8789

# --- Services ----------------------------------------------------------------
SERVICE_PRINT_CONTROL = "print_control"
SERVICE_SEND_GCODE = "send_gcode"
ATTR_ACTION = "action"    # pause | resume | stop | restart
ATTR_COMMAND = "command"  # raw gcode string

# --- Camera (PPPP over LAN UDP + ffmpeg H.264 -> MJPEG) ----------------------
# hass.data key holding {entry_id: CameraManager}.
CAMERA_DATA_KEY = "ankermake_camera"
CAMERA_FPS = 5                      # ffmpeg output rate (JPEG frames per second)
CAMERA_FRAME_MAX_AGE = 10.0         # s; older frames count as "no picture"
CAMERA_STALL_TIMEOUT = 5.0          # s without a frame after video was flowing
CAMERA_INITIAL_FRAME_TIMEOUT = 8.0  # s to wait for the first frame after START_LIVE
CAMERA_LIVE_REFRESH_COOLDOWN = 4.0  # s between two CLOSE_LIVE/START_LIVE refreshes
CAMERA_STALL_MAX_RETRIES = 2        # refreshes before a full PPPP reconnect
CAMERA_PPPP_CONNECT_TIMEOUT = 8.0   # s for the PPPP LAN handshake
CAMERA_MODE_SD = 0                  # LIVE_MODE_SET mode: 848x480
CAMERA_MODE_HD = 1                  # LIVE_MODE_SET mode: 1280x720
CAMERA_RESOLUTIONS = {"sd": CAMERA_MODE_SD, "hd": CAMERA_MODE_HD}

# --- Misc --------------------------------------------------------------------
ENTRY_VERSION = 1
