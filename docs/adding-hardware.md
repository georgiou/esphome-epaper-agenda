# Adding hardware

The firmware describes the electronics. The renderer chooses a layout by **pixel
size**, not by board model. Two boards with the same monochrome resolution can
use the same renderer URL. A different resolution needs a layout, not a second
calendar fetcher or a separate server.

## Add a board profile

1. Choose a unique board ID suitable as an ESPHome device name: lowercase letters,
   digits and internal hyphens. The shared entry point [`agenda.yaml`](../agenda.yaml)
   uses `board_id` to select the hardware package and as the default `device_name`.
   Keep `secrets.yaml` and optional `local/` overrides at the repository root.
2. Create `firmware/boards/<board-id>/hardware.yaml`. `./flash.sh --list` discovers
   it automatically. No new root YAML, script edits or registry entries are needed. Use the
   [Waveshare profile](../firmware/boards/waveshare-epaper-154/hardware.yaml) as a
   reference, **not** as a generic pinout. Verify power polarity, hold pins, wake
   sources, battery divider and panel driver against the new board's schematic
   before applying power. The local display driver and `epd_sleep.h` are specific
   to the reference hardware; omit them unless needed. ESPHome `includes` paths
   are relative to the root entry point.
3. Set `dashboard_size` to the width and height **after rotation**, e.g. `200x200`.
   Set `dashboard_url` in your own `secrets.yaml` to the matching full PNG URL.
   Resize the local offline screen too. The shared image decoder and change hash
   currently expect 1-bit pixels, not a colour panel.

The [common packages](../firmware/common/) handle networking, encrypted OTA,
HTTPS authentication, image downloads, view changes, fallback decisions and
scheduling. A board supplies these ESPHome IDs and hooks:

| ID or hook | Contract |
| --- | --- |
| `epd_display` | Manual, synchronous refresh (`update_interval: never`). Draw `dynamic_image` when `download_failures` is zero, otherwise draw the offline screen. Report a failed refresh via component warning/error status before `update()` returns, and clear the warning on success. |
| `room_temp`, `room_humidity`, `battery_voltage` | Sensors in °C, percent and volts. An absent sensor can be an internal template sensor with `update_interval: never` and no published state. The existing battery warnings assume a single Li-ion cell. |
| `sample_sensors` | Start measurements and wait for them to finish with a bounded delay. Both dashboard requests and the offline fallback wait for this script. |
| `wait_for_release` | Wait for wake buttons to be released, with a timeout. The scheduler rechecks deep sleep mode, OTA, downloads and the awake window afterwards. |
| `power_down` | Synchronous script for GPIO holds and power sequencing immediately before deep sleep. Do not add delays here. |
| `esphome.on_boot` | Initialise hardware, set `boot_done` when ready, then start `awake_window` for manual boots or `failsafe_sleep` for short wakes. Wi-Fi connection starts the fetch. |

Use `deep_sleep` in the board profile to add hardware wake sources. For a script
hook that needs no action, use `then: []`. Buttons can call `next_view` or
`fetch_dashboard`. Don't copy the shared packages into each board directory.

## Add a monochrome layout

1. Create `renderer/layouts/layout_<width>x<height>.py`. Use
   [`layout_200x200.py`](../renderer/layouts/layout_200x200.py) as a reference.
   Define integer constants `W` and `H`, `draw(canvas, fonts, data)` and
   `draw_error(canvas, fonts, message)`. Draw on the supplied Pillow `ImageDraw`
   canvas: `0` is black, `1` is white. The renderer creates and encodes the PNG.
2. Use the [`Dashboard` data and helpers](../renderer/layouts/common.py). Handle
   `auto`, `week` and `tfl`, including unavailable data and missing readings.
   Layouts should not fetch feeds, read credentials or modify the shared cache.
3. Import the module and add it to the tuple in the
   [layout registry](../renderer/layouts/__init__.py). Register only one layout
   per size. This enables both `--layout <width>x<height>` and
   `/dashboard_<width>x<height>.png`. Unregistered sizes return `404`.
   Rebuild the container if you use one; `layouts/*.py` is included automatically.

## Check a contribution

From the repository root with the [renderer dependencies installed](../README.md#1-try-the-renderer),
substitute the new board ID and size in these examples. Confirm the ID appears in
`--list` and the selected hardware is present in the resolved configuration:

```sh
python3 -m unittest
for view in auto week tfl; do
  ./renderer/run.example.sh --render "preview-$view.png" --view "$view" --layout 200x200
done
./flash.sh --list
esphome -s board_id waveshare-epaper-154 config agenda.yaml
esphome -s board_id waveshare-epaper-154 compile --only-generate agenda.yaml
```

Generation is not a hardware test. Before listing a board as supported, compile
and test a real device over LAN and authenticated HTTPS. Check both wake buttons
and sleep current, then exercise the failure paths:

- With a dashboard already displayed, disable Wi-Fi for two timer wakes. Check
  that the first keeps the image and the second shows fresh local readings.
- Stall a download past 30 seconds. Verify the board releases the connection and
  returns to sleep unless an awake window or OTA transfer is active.
- Start OTA near the end of the awake window. Check that the board stays awake
  during transfer and resumes normal sleep after an abort.
- Confirm an unchanged image skips refresh. Simulate a driver timeout and check
  that the same image is retried on the next update.

Only share previews made with fictional data; keep firmware and settings private.
