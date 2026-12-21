#!/usr/bin/env python3
"""Standalone AnkerMake M5 printer smoke test (no Home Assistant imports).

Connects to the AnkerMake cloud (HTTPS API + MQTT), requests the printer
status and prints every state change for ``--duration`` seconds, then prints
a final ``PrinterState`` summary.

Usage examples::

    python scripts/smoke_test.py --login-json "%LOCALAPPDATA%\\Ankermake\\AnkerMake_64bit_fp\\login.json"
    python scripts/smoke_test.py --auth-token TOKEN --region us --sn ABC123 --duration 60
    python scripts/smoke_test.py --email you@example.com --password *** --duration 60

Requires the vendored ``libflagship`` (``custom_components/ankermake/libflagship``)
and the integration's ``models``/``const`` modules; both are pure Python.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# --- sys.path setup ---------------------------------------------------------
# Project root: so `custom_components.ankermake` resolves (namespace package).
# Integration dir: so `import libflagship...` resolves to the vendored copy
# (its modules use absolute `from libflagship.x import y` imports).
ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = ROOT / "custom_components" / "ankermake"
for path in (str(INTEGRATION_DIR), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from custom_components.ankermake import const, models  # noqa: E402
from custom_components.ankermake.models import PrinterState  # noqa: E402

try:
    import libflagship.httpapi  # noqa: E402
    import libflagship.logincache  # noqa: E402
    import libflagship.mqttapi  # noqa: E402
    from libflagship.util import unhex  # noqa: E402

    LIBFLAGSHIP_OK = True
    LIBFLAGSHIP_ERROR = ""
except ImportError as err:  # pragma: no cover - vendored copy missing
    LIBFLAGSHIP_OK = False
    LIBFLAGSHIP_ERROR = str(err)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="smoke_test",
        description="Standalone AnkerMake M5 printer smoke test (no Home Assistant).",
    )
    creds = parser.add_mutually_exclusive_group(required=False)
    creds.add_argument(
        "--login-json",
        metavar="PATH",
        help="Path to the AnkerMake Slicer login.json file.",
    )
    creds.add_argument(
        "--auth-token",
        metavar="TOKEN",
        help="AnkerMake/eufyMake API auth token by itself.",
    )
    creds.add_argument(
        "--email",
        metavar="EMAIL",
        default=None,
        help="Account email for a direct login (use with --password).",
    )
    parser.add_argument(
        "--password",
        metavar="PASSWORD",
        default=None,
        help="Account password for the direct login (use with --email).",
    )
    parser.add_argument(
        "--region",
        choices=list(const.REGIONS),
        default=None,
        help="MQTT/API region (default: derived from login.json, else 'eu').",
    )
    parser.add_argument(
        "--sn",
        metavar="SERIAL",
        default=None,
        help="Printer station serial number (pick a printer when several).",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=30,
        metavar="SECONDS",
        help="How long to listen for state changes (default: 30).",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate validation (API and MQTT).",
    )
    return parser.parse_args()


def _login_with_captcha(
    email: str, password: str, region: str, verify: bool
) -> tuple[str, str]:
    """Direct /v2/passport login; prompts for the captcha answer if asked."""
    from libflagship.httpapi import APIError, AnkerHTTPPassportApiV2

    captcha_id: str | None = None
    captcha_answer: str | None = None
    while True:
        api = AnkerHTTPPassportApiV2(region=region, verify=verify)
        try:
            data = api.login(
                email, password, captcha_id=captcha_id, captcha_answer=captcha_answer
            )
        except APIError as err:
            jsn = getattr(err, "json", None)
            cap = jsn.get("data") if isinstance(jsn, dict) else None
            if isinstance(cap, dict) and "captcha_id" in cap:
                print(f"[*] Captcha required: {cap.get('item')}")
                captcha_id = str(cap["captcha_id"])
                captcha_answer = input("Captcha answer: ").strip()
                continue
            sys.exit(f"ERROR: login failed: {err}")
        return (
            str(data.get("auth_token") or ""),
            libflagship.logincache.guess_region(str(data.get("ab_code") or "")),
        )


def resolve_credentials(args: argparse.Namespace) -> tuple[str, str]:
    """Return (auth_token, region) from the CLI arguments."""
    if args.login_json:
        path = Path(args.login_json).expanduser()
        if not path.is_file():
            sys.exit(f"ERROR: login.json not found: {path}")
        cache = libflagship.logincache.load(path.read_text(encoding="utf-8"))["data"]
        token = cache.get("auth_token")
        if not token:
            sys.exit(f"ERROR: no auth_token in {path}")
        region = args.region or libflagship.logincache.guess_region(
            cache.get("ab_code", "")
        )
        return token, region
    if args.auth_token:
        return args.auth_token, args.region or "eu"
    if args.email and args.password:
        return _login_with_captcha(
            args.email, args.password, args.region or "eu", not args.insecure
        )
    if args.email or args.password:
        sys.exit("ERROR: --email and --password must be used together.")
    sys.exit("ERROR: provide --login-json, --auth-token, or --email + --password.")


def find_printer(printers: list[dict], sn: str | None) -> dict | None:
    """Pick the printer matching ``sn``, or the first one."""
    printers = sorted(printers, key=lambda p: p.get("station_id", 0))
    if not sn:
        return printers[0] if printers else None
    for printer in printers:
        if printer.get("station_sn") == sn:
            return printer
    return None


def main() -> int:
    args = parse_args()

    if not LIBFLAGSHIP_OK:
        sys.exit(
            f"ERROR: vendored libflagship not importable ({LIBFLAGSHIP_ERROR}).\n"
            f"Expected it at {INTEGRATION_DIR / 'libflagship'}."
        )

    auth_token, region = resolve_credentials(args)
    print(f"[*] Region: {region}")

    # --- HTTPS API: profile + printer list + dsk keys -----------------------
    # Mirrors cli/config.py:load_config_from_api in the upstream repo.
    print("[*] Requesting profile data..")
    ppapi = libflagship.httpapi.AnkerHTTPPassportApiV1(
        auth_token=auth_token, region=region, verify=not args.insecure
    )
    try:
        profile = ppapi.profile()
    except libflagship.httpapi.APIError as err:
        sys.exit(
            f"ERROR: API request failed: {err}\n"
            "Hint: the auth token may be expired or the region wrong — "
            "re-login in the AnkerMake Slicer and refresh login.json."
        )
    user_id = profile["user_id"]
    email = profile["email"]

    print("[*] Requesting printer list..")
    appapi = libflagship.httpapi.AnkerHTTPAppApiV1(
        auth_token=auth_token, region=region, verify=not args.insecure
    )
    printers = appapi.query_fdm_list() or []
    if not printers:
        sys.exit("ERROR: no printers found on this account.")

    if not args.sn:
        print("[*] Printers on account:")
        for printer in printers:
            print(
                f"    {printer.get('station_sn')}  "
                f"{printer.get('station_name')} ({printer.get('station_model')})"
            )

    printer = find_printer(printers, args.sn)
    if printer is None:
        sys.exit(f"ERROR: could not find printer with sn [{args.sn}].")
    station_sn = printer["station_sn"]
    print(f"[*] Using printer: {printer.get('station_name')} [{station_sn}]")

    # Per-printer MQTT key (dsk keys fetched for completeness, as upstream does).
    try:
        appapi.equipment_get_dsk_keys(station_sns=[station_sn])
    except Exception as err:  # not fatal for the MQTT smoke test
        print(f"[!] dsk keys request failed (non-fatal): {err}")

    mqtt_key = unhex(printer["secret_key"])
    mqtt_username = f"eufy_{user_id}"
    mqtt_password = email  # yes, the MQTT password is the account email

    # --- MQTT ----------------------------------------------------------------
    ca_certs = INTEGRATION_DIR / "ssl" / "ankermake-mqtt.crt"
    if not ca_certs.is_file():
        print(f"[!] CA bundle missing ({ca_certs}); connecting without verification.")
    verify = not args.insecure and ca_certs.is_file()

    print("[*] Connecting to MQTT..")
    client = libflagship.mqttapi.AnkerMQTTBaseClient.login(
        station_sn,
        mqtt_username,
        mqtt_password,
        mqtt_key,
        ca_certs=str(ca_certs) if ca_certs.is_file() else None,
        verify=verify,
    )
    client.connect(server=const.MQTT_SERVERS[region], port=const.MQTT_PORT, timeout=60)
    print("[*] Connected. Requesting printer status..")

    state = PrinterState()
    state.online = True
    client.query({"commandType": models.CMD_APP_QUERY_STATUS, "value": 0})

    # --- Listen loop ----------------------------------------------------------
    end = time.time() + args.duration
    changes = 0
    try:
        while time.time() < end:
            for _msg, body in client.fetch(timeout=1.0):
                before = state.as_dict()
                for obj in body:
                    if models.apply_mqtt_message(state, obj):
                        after = state.as_dict()
                        diff = {
                            key: (before.get(key), after.get(key))
                            for key in after
                            if before.get(key) != after.get(key)
                        }
                        if diff:
                            changes += 1
                            stamp = time.strftime("%H:%M:%S")
                            pretty = ", ".join(
                                f"{k}: {old!r} -> {new!r}" for k, (old, new) in diff.items()
                            )
                            print(f"[{stamp}] {pretty}")
    except KeyboardInterrupt:
        print("\n[*] Interrupted.")
    finally:
        try:
            client._mqtt.disconnect()
        except Exception:
            pass

    # --- Summary ---------------------------------------------------------------
    print(f"\n[*] Done. {changes} state change(s) observed in {args.duration}s.")
    print("[*] Final PrinterState:")
    for key, value in state.as_dict().items():
        print(f"    {key:>16}: {value!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())