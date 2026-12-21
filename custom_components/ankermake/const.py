"""Constants for the AnkerMake M5 integration."""
from __future__ import annotations

DOMAIN = "ankermake"

PLATFORMS = ["sensor", "number", "button"]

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
CONF_PRINTER_IP = "printer_ip"      # informational (PPPP/LAN, future use)
CONF_P2P_DUID = "p2p_duid"          # informational (PPPP/LAN, future use)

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

# --- Misc --------------------------------------------------------------------
ENTRY_VERSION = 1
