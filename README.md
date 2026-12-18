# ESPHome e-paper desk dashboard

A battery-powered calendar, weather and London transport display. The board sends
room temperature, humidity and battery voltage to a Python server on your LAN or
behind an HTTPS proxy. The server returns a monochrome PNG sized for the panel.
Calendar credentials stay on the server, and the board skips the panel refresh if
the image hasn't changed.

| Agenda | Upcoming days | TfL departures |
| :---: | :---: | :---: |
| ![Next event and room readings](docs/screenshots/auto.png) | ![Six days with events](docs/screenshots/week.png) | ![Next trains and service status](docs/screenshots/tfl.png) |

These previews use fictional events, readings and departures. Home Assistant is optional.

## Supported hardware

| Board | Panel | Board ID |
| --- | --- | --- |
| [Waveshare ESP32-S3-ePaper-1.54](https://docs.waveshare.com/ESP32-S3-ePaper-1.54) | 200 × 200 monochrome V2 | [`waveshare-epaper-154`](firmware/boards/waveshare-epaper-154/hardware.yaml) |

One renderer can serve [multiple displays](#multiple-displays). This is the only
board profile currently included. See [Adding hardware](docs/adding-hardware.md)
to contribute another board or panel layout.

## Where to run each part

The renderer and the machine you use to flash the board can be separate hosts.
Clone the repository on each machine you use and run commands from the repository root.

- **Renderer host:** Run [Python on your LAN](#1-try-the-renderer), use
  [Docker or Podman](#run-with-docker-or-podman), or deploy to [Northflank](docs/northflank.md).
  Keep calendar credentials here, in `renderer/.env` or your hosting provider's secrets.
- **Flashing machine:** Go straight to [Flash the board](#3-flash-the-board) if the
  renderer is running elsewhere. Use `secrets.yaml` and optionally `local/settings.yaml`.
  You don't need `renderer/.env`, the renderer's Python dependencies or systemd.

## 1. Try the renderer

The launcher runs `python3` from your `PATH`. If your system already has Python 3.11+,
[the Python dependencies](renderer/requirements.txt) and DejaVu Sans, skip installation.
On Fedora, install missing packages with:

```sh
sudo dnf install python3-icalendar python3-pillow python3-dateutil dejavu-sans-fonts
```

**Optional:** If you prefer isolated Python packages or your distribution doesn't
provide compatible versions, install DejaVu Sans separately (`fonts-dejavu-core` on
Debian/Ubuntu), then create and activate a virtual environment:

```sh
python3 -m venv renderer/.venv
. renderer/.venv/bin/activate
python3 -m pip install -r renderer/requirements.txt
```

If you use a virtual environment, activate it in each new shell. To render a preview:

```sh
./renderer/run.example.sh --render preview.png --now 2026-11-02T08:00 --t 21.5 --rh 45 --bat 3.92
```

The launcher writes this preview to `renderer/preview.png`. The default layout is
`200x200`; `--help` lists the available `--layout` choices for previews. To run the
renderer tests without fetching live data, use `python3 -m unittest`.

With no `CALENDAR_ICS_URL`, the renderer uses demo events. It still requests live TfL
and Open-Meteo data. For the server, run `./renderer/run.example.sh` and open
[the local dashboard](http://127.0.0.1:8080/dashboard_200x200.png). Add `?view=week`
or `?view=tfl` to switch views. Stop the server with Ctrl+C.

## 2. Configure the server

```sh
test -e renderer/.env || cp renderer/.env.example renderer/.env
chmod 600 renderer/.env
```

Edit `renderer/.env`. The [example](renderer/.env.example) uses Westminster as a public sample location.

- `RENDERER_BIND`, `RENDERER_PORT`: the defaults (`127.0.0.1:8080`) only allow access
  from the server itself. Use a private LAN address for direct access from the board.
- `RENDERER_API_KEY`: [require a Bearer token](#protect-the-renderer-with-an-api-key)
  on every dashboard and health request. Required for `0.0.0.0` and public addresses.
- `CALENDAR_ICS_URL`: a private iCalendar feed URL, or several separated by commas.
  For Google Calendar, use **Settings → your calendar → Integrate calendar → Secret address in iCal format**.
  Anyone with the URL can read the feed. Keep it out of the firmware and screenshots.
- `DEPARTURE_STOPS`, `DEPARTURE_DIRECTION`, `WALK_MINUTES`: TfL StopPoint IDs,
  optional direction and minimum time to reach the stop. `COMMUTE_WINDOW` can add
  departures to the agenda during selected hours.
- `WEATHER_LAT`, `WEATHER_LON`: forecast coordinates. The renderer and firmware
  both use `Europe/London` for local time.

Run `./renderer/run.example.sh` to start the server. The launcher sources
`renderer/.env` as shell code, so use only a file you control.
`--bind` and `--port` override the file. Running `renderer/renderer.py` directly reads
the process environment, not the file.

### Protect the renderer with an API key

**An API key is not encryption.** The renderer speaks plain HTTP. For remote access,
put it behind a trusted HTTPS reverse proxy or managed HTTPS ingress, and keep its
HTTP port private. Forward `Authorization`, disable shared caching and rate-limit
requests. Never log the header or put keys in URLs. A private bind address alone
doesn't protect a service exposed through a proxy.

1. Generate a dedicated key with `openssl rand -hex 32`. Don't reuse the ESPHome API/OTA key.
2. Set `RENDERER_API_KEY` to the raw output in `renderer/.env` or a cloud runtime
   secret. Restart the renderer. Empty, malformed or shorter-than-32-character keys
   prevent startup. Omit the variable entirely for unauthenticated local use only.
3. [Configure the board](#authenticate-the-board) with the same key. If your hosting
   platform uses Basic Auth, it competes for the same `Authorization` header; use
   Bearer authentication here instead of stacking both on the same endpoint.

Both `GET` and `HEAD` on `/dashboard_200x200.png` and `/healthz` return `401` without
valid credentials. Configure monitoring to send the header too. To test from the
server using a trusted `renderer/.env` without putting the key in the command line:

```sh
( . ./renderer/.env
  printf 'Authorization: Bearer %s\n' "$RENDERER_API_KEY" | curl -fsS -H @- https://dashboard.example.com/healthz
)
```

Without a key, anyone who can reach the server can read the calendar image and stop
IDs. Restrict access to a trusted network. `--dump` prints private events locally.

### Run with Docker or Podman

From the repository root, [configure `renderer/.env`](#2-configure-the-server) with
an [API key](#protect-the-renderer-with-an-api-key). The container listens on
`0.0.0.0:8080` internally, so it requires a key even when published only on localhost.
Use `podman` instead of `docker` if preferred.

```sh
docker build -t epaper-renderer ./renderer
(
  set -a
  . ./renderer/.env
  docker run --rm -p 127.0.0.1:8080:8080 \
    -e RENDERER_API_KEY -e CALENDAR_ICS_URL -e TFL_APP_KEY \
    -e DEPARTURE_STOPS -e DEPARTURE_DIRECTION -e WALK_MINUTES \
    -e COMMUTE_WINDOW -e TFL_LINES -e WEATHER_LAT -e WEATHER_LON \
    epaper-renderer
)
```

This passes only the listed settings at runtime, not the launcher's bind address or
port. Test from another terminal using the [authenticated curl example](#protect-the-renderer-with-an-api-key)
with `http://127.0.0.1:8080/healthz`. For board access, put an HTTPS proxy in front
of that local port. For keyless HTTP on a trusted LAN, use the Python launcher instead.

### Optional: run at login with systemd

The service uses `python3` from systemd's `PATH`, not a virtual environment activated
in your shell. Make sure the dependencies are available to that interpreter.
Stop any manually started renderer first. From the checkout, link the user service
using its **absolute path** so it can find the launcher and `renderer/.env`:

```sh
systemctl --user enable --now "$PWD/renderer/epaper-renderer.service"
systemctl --user status epaper-renderer.service
```

Restart with `systemctl --user restart epaper-renderer.service` after changing `renderer/.env`.
For an always-on host, `loginctl enable-linger "$USER"` lets user services run before
login and after logout.

## 3. Flash the board

The configuration targets the 8 MB ESP32-S3 board with the 1.54-inch V2 monochrome
panel and SHTC3 sensor. Check the [schematic](https://docs.waveshare.com/ESP32-S3-ePaper-1.54/Resources-And-Documents)
before adapting the GPIO assignments, especially the power latch and switched sensor rail.

```sh
test -e secrets.yaml || cp secrets.example.yaml secrets.yaml
chmod 600 secrets.yaml
openssl rand -base64 32
```

Enter your Wi-Fi credentials in `secrets.yaml`, paste the generated key as
`epaper_api_key`, and set `dashboard_url` to the full PNG URL on your LAN or HTTPS
proxy. Keep `epaper_api_key` for Home Assistant and encrypted OTA updates. It is
separate from the [renderer API key](#protect-the-renderer-with-an-api-key).

### Authenticate the board

If you enabled `RENDERER_API_KEY`, set the final HTTPS URL and the **same** key
prefixed with `Bearer` and a space in `secrets.yaml`:

```yaml
dashboard_url: "https://dashboard.example.com/dashboard_200x200.png"
dashboard_authorization: "Bearer <paste the generated key here>"
```

Create `local/` if necessary and add this line to `local/settings.yaml`:

```yaml
dashboard_authorization: !secret dashboard_authorization
```

The board sends this header only over HTTPS, verifies certificates and disables
redirects when authentication is configured. The key is embedded in the firmware.
To rotate it, change both copies, restart the renderer and reflash.

### Optional: override the schedule

`secrets.yaml` is required. **No settings file is needed for the default LAN setup.**
The defaults are a 15-minute sleep/refresh interval, a 5-minute awake window and
a 01:00–06:00 night pause.
To change them without editing tracked files:

```sh
mkdir -p local
test -e local/settings.yaml || cp settings.example.yaml local/settings.yaml
```

Uncomment only the keys you want to override. For example, to change the refresh
interval, add this line to `local/settings.yaml`:

```yaml
sleep_duration: 30min
```

`awake_window` also accepts ESPHome durations such as `10min`. Set `night_start_hour`
and `night_end_hour` to local hours (integers 0–23); equal values disable the pause.
ESPHome merges YAML files in `local/`, so reserve it for firmware overrides. Removing a key
restores its default. Reflash after changing firmware settings.

### Install the firmware

All boards use [`agenda.yaml`](agenda.yaml). The default is `waveshare-epaper-154`.
Select a different hardware profile with `--board ID` in the launcher or `-s board_id ID`
before the ESPHome command. Check the board ID against your hardware before flashing:
the launcher lists available profiles but cannot identify the connected board.

Use ESPHome **2026.10.1** to match the bundled display driver. First flash over USB;
replace `/dev/ttyACM0` with the board's serial device. With the ESPHome CLI installed:

```sh
esphome config agenda.yaml
esphome -s board_id waveshare-epaper-154 run agenda.yaml --device /dev/ttyACM0
```

Alternatively, use [flash.sh](flash.sh) with rootless Podman on Linux. It runs the
pinned ESPHome version without mounting the whole checkout. Firmware inputs,
including `secrets.yaml` and `local/` if present, are mounted read-only. The
renderer's `.env` stays outside the container.

`flash.sh` uses two directories under `$XDG_CACHE_HOME` (default `~/.cache`):

- **`esphome/`** mounts at `/cache` with `:z` for toolchains and downloaded packages.
  Share it only with trusted projects: they can modify the tools that build your firmware.
- **`esphome-epaper-agenda/`** mounts at `/config/.esphome` with `:Z`. This owner-only
  directory holds firmware, metadata and `ccache` objects, which can contain credentials.
  All checkouts share it, so run only one build at a time.

Running the ESPHome CLI directly still uses `.esphome/` in the checkout.

```sh
./flash.sh --list                  # List board IDs; no secrets or Podman required
./flash.sh                         # Default board, USB on /dev/ttyACM0
./flash.sh --board waveshare-epaper-154 --device /dev/ttyACM1
```

For subsequent OTA uploads, wake the board with **PWR** and replace the example
address with the board's IP. `--ota` skips USB passthrough:

```sh
./flash.sh --board waveshare-epaper-154 --ota --device 192.0.2.20
```

With the ESPHome CLI, use the board's IP instead of the serial device after `--device`.

**Never share `secrets.yaml`, `local/`, `renderer/.env`, the private project cache or compiled firmware.** The build
includes Wi-Fi credentials and the API key. Git ignore rules don't protect a ZIP of
your working directory.

## Multiple displays

The board ID selects hardware, not a physical device. By default `device_name` is
the board ID. Give each display a unique `device_name`, especially when using two
of the same model. In `local/settings.yaml`:

```yaml
device_name: office-display
friendly_name: Office Display
```

Alternatively, when flashing several boards from one checkout, override the names
on the command line. Repeat the same overrides for that board on future builds:

```sh
esphome -s device_name kitchen-display -s friendly_name 'Kitchen Display' run agenda.yaml --device /dev/ttyACM0
```

Each board sends its ESPHome name in `X-Device-ID`. Forward this header through
any proxy so that boards sharing an IP address keep separate sensor rounding
history. Older firmware still works: without the header, the renderer uses the
client IP. Update the renderer first and reflash each board to use named IDs.

**Names are not credentials.** All displays on one renderer share the same feeds
and, if enabled, the same renderer API key. Use separate renderer instances for
private calendars that must not be shared. The CLI example also reuses the local
Wi-Fi and ESPHome API/OTA secrets; use separate checkouts for distinct secrets.

## Updating

In each checkout you want to update, run:

```sh
git pull --ff-only
```

This updates the code only. It doesn't install dependencies, restart services or
flash the board. Keep your existing private settings and keys.

### Firmware

On the flashing machine, [flash over USB or OTA](#install-the-firmware) when you
want to apply firmware changes. Skip the renderer steps if it runs elsewhere.

### Renderer

On the renderer host, follow the steps for your deployment:

- **Python:** If the [requirements](renderer/requirements.txt) changed, update the
  affected packages with your distribution's package manager. If using a virtual
  environment, activate it and run `python3 -m pip install -r renderer/requirements.txt` instead.
  To apply renderer changes, stop the running process and start it again with
  `./renderer/run.example.sh`. If you opted into the [systemd user service](#optional-run-at-login-with-systemd),
  use `systemctl --user restart epaper-renderer.service` instead.
- **Docker or Podman:** [Rebuild the image and recreate the container](#run-with-docker-or-podman).
- **Northflank:** [Deploy the updated Git branch](docs/northflank.md#updates).

## Daily use

- **BOOT** cycles through agenda, upcoming days and departures. **PWR** refreshes
  and keeps the board awake for the configured update window.
- If Wi-Fi or the server is unreachable, the board keeps the last image for one
  failure, then shows local readings. With no previous image it falls back immediately.
- A stalled download is cancelled after 30 seconds. An interrupted OTA upload lets
  the board resume its normal sleep schedule. Active uploads still prevent sleep.
- With a critical battery reading (above 2.5 V and below 3.3 V), the board schedules
  at least two hours of sleep, even if the night pause ends sooner.
- In Home Assistant, turn **Deep Sleep Mode** off to keep the board awake. It continues
  sampling local readings at the configured interval while Wi-Fi reconnects. Use the
  `refresh_dashboard` action to request a fresh image while connected.

## Licence

This project as a whole, including the original code, configuration, documentation
and screenshots, is licensed under the [GNU General Public License, version 3 only](LICENSE)
(`GPL-3.0-only`).

The bundled ESPHome driver retains its [upstream notices](components/waveshare_epaper/LICENSE):
GPLv3 for C++ and MIT for the Python files. Third-party data is subject to the terms below.

## Driver and data credits

[`components/waveshare_epaper/`](components/waveshare_epaper/) is based on
[ESPHome 2026.10.1](https://github.com/esphome/esphome/tree/2026.10.1/esphome/components/waveshare_epaper).
The local driver waits for the 1.54-inch V2 panel to finish refreshing **before**
sending the deep-sleep command and avoids putting it to sleep twice. BUSY stays
high while the panel sleeps. If BUSY times out (2.5 seconds), the board keeps the
last confirmed image hash and retries with a full refresh on the next update.

- Powered by [TfL Open Data](https://tfl.gov.uk/corporate/terms-and-conditions/transport-data-service).
  Contains OS data © Crown copyright and database rights 2016 and Geomni UK Map data © and database rights 2019.
- Weather data by [Open-Meteo](https://open-meteo.com/) under
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The dashboard rounds temperatures
  and draws weather icons. The [free API](https://open-meteo.com/en/terms) is for non-commercial use.
