# ESPHome e-paper desk dashboard

A battery-powered calendar, weather and London transport display for the
[Waveshare ESP32-S3-ePaper-1.54](https://docs.waveshare.com/ESP32-S3-ePaper-1.54).
The board sends room temperature, humidity and battery voltage to a Python server on
your local network. The server returns a 200 × 200 monochrome PNG. Calendar credentials
stay on the server, and the board skips the panel refresh if the image hasn't changed.

| Agenda | Upcoming days | TfL departures |
| :---: | :---: | :---: |
| ![Next event and room readings](docs/screenshots/auto.png) | ![Six days with events](docs/screenshots/week.png) | ![Next trains and service status](docs/screenshots/tfl.png) |

These previews use fictional events, readings and departures. Home Assistant is optional.

## 1. Try the renderer

Use a Linux host with Python 3.11+ and DejaVu Sans (including the condensed faces if
available). Install `fonts-dejavu-core` on Debian/Ubuntu or `dejavu-sans-fonts` on Fedora.
Clone this repository with Git so you can [pull updates](#updating). All commands below
run from the repository root. The server lives in [`renderer/`](renderer/); the ESPHome
firmware stays at the root.

```sh
python3 -m venv renderer/.venv
renderer/.venv/bin/python -m pip install -r renderer/requirements.txt
./renderer/run.example.sh --render preview.png --now 2026-11-02T08:00 --t 21.5 --rh 45 --bat 3.92
```

The launcher writes this preview to `renderer/preview.png`.

With no `CALENDAR_ICS_URL`, the renderer uses demo events. It still requests live TfL
and Open-Meteo data. For the server, run `./renderer/run.example.sh` and open
[the local dashboard](http://127.0.0.1:8080/dashboard_200x200.png). Add `?view=week`
or `?view=tfl` to switch views. Stop the server with Ctrl+C.

## 2. Configure the server

```sh
cp renderer/.env.example renderer/.env
chmod 600 renderer/.env
```

Edit `renderer/.env`. The [example](renderer/.env.example) uses Westminster as a public sample location.

- `RENDERER_BIND`, `RENDERER_PORT`: set the server's LAN address and port for the board.
  The defaults (`127.0.0.1:8080`) only allow access from the server itself.
- `CALENDAR_ICS_URL`: a private iCalendar feed URL, or several separated by commas.
  For Google Calendar, use **Settings → your calendar → Integrate calendar → Secret address in iCal format**.
  Anyone with the URL can read the feed. Keep it out of the firmware and screenshots.
- `DEPARTURE_STOPS`, `DEPARTURE_DIRECTION`, `WALK_MINUTES`: TfL StopPoint IDs,
  optional direction and minimum time to reach the stop. `COMMUTE_WINDOW` can add
  departures to the agenda during selected hours.
- `WEATHER_LAT`, `WEATHER_LON`: forecast coordinates. The renderer and firmware
  both use `Europe/London` for local time.

Run `./renderer/run.example.sh` to start the server. The launcher uses `renderer/.venv`
if present and sources `renderer/.env` as shell code, so use only a file you control.
`--bind` and `--port` override the file. Running `renderer/renderer.py` directly reads
the process environment, not the file.

**Keep the server private.** It defaults to loopback. The board needs a reachable LAN
address, but HTTP is unencrypted and unauthenticated. Restrict port 8080 to the board
or a trusted network. Don't forward it to the internet. The PNG contains calendar
entries, `/healthz` reports source status and stop IDs, and `--dump` prints event details.

### Optional: run at login with systemd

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
cp secrets.example.yaml secrets.yaml
chmod 600 secrets.yaml
openssl rand -base64 32
```

Enter your Wi-Fi credentials in `secrets.yaml`, paste the generated key as
`epaper_api_key`, and set `dashboard_url` to the full PNG URL on the same LAN address
and port used above. Keep this key for Home Assistant and encrypted OTA updates.

### Optional: override the schedule

`secrets.yaml` is required. **No settings file is needed.** The defaults are a 15-minute
sleep/refresh interval, a 5-minute awake window and a 01:00–06:00 night pause.
To change them without editing tracked files:

```sh
mkdir -p local
cp settings.example.yaml local/settings.yaml
```

Uncomment only the keys you want to override. For example, this is a complete
`local/settings.yaml` that changes the refresh interval and nothing else:

```yaml
sleep_duration: 30min
```

`awake_window` also accepts ESPHome durations such as `10min`. Set `night_start_hour`
and `night_end_hour` to local hours (integers 0–23); equal values disable the pause.
ESPHome merges YAML files in `local/`, so reserve it for these settings. Removing a key
restores its default. Reflash after changing firmware settings.

### Install the firmware

Use ESPHome **2026.10.1** to match the bundled display driver. First flash over USB;
replace `/dev/ttyACM0` with the board's serial device. With the ESPHome CLI installed:

```sh
esphome config waveshare-epaper-154.yaml
esphome run waveshare-epaper-154.yaml --device /dev/ttyACM0
```

Alternatively, with rootless Podman on Linux:

```sh
podman run --rm -it --net host --group-add keep-groups \
  --device=/dev/ttyACM0 -v "$PWD:/config:Z" \
  ghcr.io/esphome/esphome:2026.10.1 run waveshare-epaper-154.yaml --device /dev/ttyACM0
```

For subsequent OTA uploads, wake the board with **PWR** and use its IP address in
place of the serial device after `--device` in the ESPHome command. With Podman,
omit the USB mapping and `--group-add keep-groups` too.

**Never share `secrets.yaml`, `local/`, `renderer/.env`, `.esphome/` or compiled firmware.** The build
includes Wi-Fi credentials and the API key. Git ignore rules don't protect a ZIP of
your working directory.

## Updating

Run `./update.sh` from a Git clone. It checks for edits to tracked files, pulls the
current branch with `git pull --ff-only`, installs requirements into an existing
`renderer/.venv` and restarts the user service if it's running from this checkout.
If you started the renderer manually, restart it yourself.

If upgrading from the old layout, move your existing `.env` to `renderer/.env`,
[recreate the virtual environment](#1-try-the-renderer) under `renderer/` and, if used,
relink the [systemd service](#optional-run-at-login-with-systemd) at its new path.

Keep `secrets.yaml`, `renderer/.env` and `local/settings.yaml` private. They're ignored by Git;
don't recopy the examples or regenerate the API key on updates. New defaults apply
where you haven't set an override. The script **never flashes the board**. Use the
[firmware instructions](#install-the-firmware) to apply firmware changes over USB or OTA.

## Daily use

- **BOOT** cycles through agenda, upcoming days and departures. **PWR** refreshes
  and keeps the board awake for the configured update window.
- If the server is unreachable, the board keeps the last image for one failed
  download, then shows local readings. With no previous image it falls back immediately.
- In Home Assistant, turn **Deep Sleep Mode** off to keep the board awake. Use the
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
The local change (2026-10-31) waits for the 1.54-inch V2 panel to finish refreshing
**before** sending the deep-sleep command, and avoids putting it to sleep twice.
BUSY stays high while the panel sleeps. The upstream 2.5-second timeout is unchanged.

- Powered by [TfL Open Data](https://tfl.gov.uk/corporate/terms-and-conditions/transport-data-service).
  Contains OS data © Crown copyright and database rights 2016 and Geomni UK Map data © and database rights 2019.
- Weather data by [Open-Meteo](https://open-meteo.com/) under
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The dashboard rounds temperatures
  and draws weather icons. The [free API](https://open-meteo.com/en/terms) is for non-commercial use.
