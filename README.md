# AnkerMake M5 — Home Assistant integration

Home Assistant custom integration for the **AnkerMake M5** 3D printer
(domain `ankermake`). It talks to the AnkerMake/eufyMake cloud over
[libflagship](https://github.com/Ankermgmt/ankermake-m5-protocol) (HTTPS API
for setup + MQTT push for live state) — no LAN mode required.

## Features

- Live printer status, temperatures, print progress, layer and speed sensors
- Nozzle/bed target temperature control (number entities)
- Print control buttons: pause / resume / stop / restart
- **Live camera** over the LAN (PPPP): still-image camera entity at ~5 fps,
  chamber light switch and camera resolution selector (SD 848×480 / HD 720p)
- `ankermake.print_control` and `ankermake.send_gcode` services
- One device per printer, with firmware version and error code diagnostics
- Managed by the Home Assistant **Marketplace** — updates come from GitHub

## Entities

All entities belong to a single "AnkerMake M5" device (identified by the
printer's serial number). Entities are unavailable while the printer is
offline.

| Entity | Type | Notes |
|---|---|---|
| Print state | sensor | `offline` / `idle` / `printing` / `paused` / `heating` / `finished` / `error`; icon follows the status |
| Nozzle temperature | sensor | °C, measurement |
| Bed temperature | sensor | °C, measurement |
| Print progress | sensor | % of the active job |
| Print elapsed time | sensor | duration |
| Print time remaining | sensor | duration |
| Current layer | sensor | measurement |
| Total layers | sensor | measurement |
| Print speed | sensor | mm/s |
| Firmware version | sensor | diagnostic |
| Error code | sensor | diagnostic |
| Nozzle target temperature | number | 0–260 °C, box input |
| Bed target temperature | number | 0–100 °C, box input |
| Pause print | button | sends print-control pause |
| Resume print | button | sends print-control resume |
| Stop print | button | sends print-control stop |
| Restart print | button | sends print-control restart |
| Camera | camera | live JPEG stream from the printer's LAN camera (PPPP) |
| Camera light | switch | chamber light on/off |
| Camera resolution | select | SD 848×480 / HD 720p |
| Update | update | Marketplace update entity for this integration |

## Installation

### Manual

1. Copy the `custom_components/ankermake` folder into your Home Assistant
   config directory, so that you end up with
   `<config>/custom_components/ankermake/manifest.json`.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for
   **"AnkerMake M5"**.

### Home Assistant Marketplace (recommended — HA 2026.11+)

The integration is published on GitHub and managed by the built-in
**Marketplace** integration, so updates arrive through Home Assistant:

1. **Settings → Marketplace** (first time: connect GitHub when prompted).
2. **Add from link** → `https://github.com/Th30wl/ankermake-ha`
   (public mirror of [StudioProLLC/ankermake-ha](https://github.com/StudioProLLC/ankermake-ha)).
3. Install **AnkerMake M5**, restart HA, then add the integration
   (**Settings → Devices & Services → Add Integration → AnkerMake M5**).

The Marketplace needs a **public** GitHub repository — hence the mirror.
Publish to both remotes with `scripts/publish.sh` (see *Updating* below).

## Updating

```bash
# bump "version" in custom_components/ankermake/manifest.json first
./scripts/publish.sh 0.3.0
```

The script tags the release, pushes to `origin` (StudioProLLC) **and** the
public mirror (Th30wl), and cuts a GitHub release on both. Then update from
HA: **Settings → Updates → AnkerMake M5 → Install**, and restart HA.
(The `update.ankermake_m5` entity reflects the state; a Marketplace
automation can install updates automatically.)

## Credentials

The config flow accepts any of these:

- **Email + password (easiest):** log in directly from the integration — no
  files needed. The password is stored on the entry, so the options flow can
  silently re-login when the token expires. A captcha step appears if the API
  asks for one.
- **AnkerMake Slicer (Windows):** the slicer caches a `login.json` file at
  `%LOCALAPPDATA%\Ankermake\AnkerMake_64bit_fp\login.json` (or
  `%LOCALAPPDATA%\Ankermake\login.json`). Paste its full contents into the
  *login.json* field of the config flow.
- **eufyMake Studio (newer accounts):** the equivalent file is
  `%APPDATA%\eufyMake Studio 3D Profile\cache\offline\user_info\login_info.json`
  (3D-printer profile; non-3D profiles use `eufyMake Studio Profile`). Paste its
  full contents into the *login.json* field — the config flow understands both
  formats — or just the auth token by itself into the *auth token* field.
- The region (`eu` / `us`) is derived automatically from `login.json` or a
  successful login when possible; otherwise pick it manually.

## Config flow walkthrough

1. **Settings → Devices & Services → Add Integration → AnkerMake M5**.
2. Enter your account **email + password** (or paste `login.json` contents /
   type an auth token), and pick the region if nothing derives it.
3. Solve the captcha if the API asks for one (the image is shown inline).
4. Submit — the integration validates the credentials against the API, fetches
   your profile and printer list, and (for one printer) creates the device
   immediately. With several printers you get a selection step.
5. If the token later expires: open the entry's **Configure** and submit the
   form **empty** — it re-logs in silently with the stored password (see
   troubleshooting).

## Services

### `ankermake.print_control`

Control the active print job.

```yaml
service: ankermake.print_control
data:
  action: pause   # pause | resume | stop | restart
```

### `ankermake.send_gcode`

Send a raw G-code command to the printer; the response is logged.

```yaml
service: ankermake.send_gcode
data:
  command: "M105"
```

## Automation examples

### Notify when a print finishes

```yaml
automation:
  - alias: AnkerMake print finished
    triggers:
      - trigger: state
        entity_id: sensor.print_state
        to: "finished"
    actions:
      - action: notify.persistent_notification
        data:
          title: "AnkerMake M5"
          message: "Print finished!"
```

(Adjust `sensor.print_state` to your entity id — with multiple printers HA
suffixes it, e.g. `sensor.ankermake_m5_print_state`.)

### Pause when the bedroom gets too warm

```yaml
automation:
  - alias: AnkerMake pause on heat
    triggers:
      - trigger: numeric_state
        entity_id: sensor.nozzle_temp
        above: 30
    conditions:
      - condition: state
        entity_id: sensor.print_state
        state: "printing"
    actions:
      - action: ankermake.print_control
        data:
          action: pause
```

### Preheat before a print (manual trigger)

```yaml
automation:
  - alias: AnkerMake preheat PLA
    triggers:
      - trigger: state
        entity_id: input_boolean.preheat_pla
        to: "on"
    actions:
      - action: number.set_value
        target:
          entity_id: number.nozzle_target_temperature
        data:
          value: 210
      - action: number.set_value
        target:
          entity_id: number.bed_target_temperature
        data:
          value: 60
```

## Troubleshooting

- **"Invalid auth" during setup** — the token expired or the account changed.
  Log in again in the AnkerMake Slicer (which refreshes `login.json`), then
  re-run the config flow (entry → **Configure**) with the new contents.
- **Entities unavailable / printer offline** — check the printer is powered on
  and connected to WiFi; the integration uses the cloud MQTT broker, so an
  internet outage also shows the printer as offline. It reconnects
  automatically with backoff.
- **Stale temperatures** — the printer only pushes status changes; if it has
  been idle for a while, wake it up (or start/stop a print) to force an
  update.
- **Token expiry in general** — AnkerMake tokens are long-lived but not
  immortal. If the integration was set up with email + password, just open
  the entry's **Configure** and submit the form empty: it re-logs in silently
  and stores a fresh token. Otherwise refresh `login.json` (Slicer/eufyMake
  Studio) or paste a new token.

## Standalone smoke test

`scripts/smoke_test.py` exercises the full cloud path (API + MQTT) without
Home Assistant:

```bash
.venv/Scripts/python.exe scripts/smoke_test.py --login-json "%LOCALAPPDATA%\Ankermake\AnkerMake_64bit_fp\login.json" --duration 30
# or
.venv/Scripts/python.exe scripts/smoke_test.py --auth-token TOKEN --region eu --sn <SERIAL>
# or (direct login, same as the config flow)
.venv/Scripts/python.exe scripts/smoke_test.py --email you@example.com --password *** --duration 30
```

It prints every state change it observes and a final `PrinterState` summary.

## Roadmap

v0.2 added the LAN (PPPP) camera: live stream, chamber light and resolution
selector. Still planned: G-code file upload over PPPP and richer print
controls — note the printer allows a single PPPP session, so file transfer
will contend with the camera while a print runs.