#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
set -eu
cd "$(dirname "$0")"

if [ ! -e .git ]; then
    echo 'Run this from a Git clone, not a downloaded ZIP.' >&2
    exit 1
fi
if ! git diff --quiet HEAD --; then
    echo 'Save or stash changes to tracked files before updating.' >&2
    exit 1
fi

git pull --ff-only

cd renderer
if [ -x .venv/bin/python ]; then
    .venv/bin/python -m pip install -r requirements.txt
else
    echo 'No renderer/.venv found; skipping renderer dependencies.'
fi

# Only restart a running user service linked to this checkout.
unit=epaper-renderer.service
if command -v systemctl >/dev/null && systemctl --user is-active --quiet "$unit" 2>/dev/null &&
    [ "$(systemctl --user show --property=FragmentPath --value "$unit")" = "$(pwd -P)/$unit" ]; then
    systemctl --user daemon-reload
    systemctl --user restart "$unit"
else
    echo 'If you run the renderer manually, restart it to apply changes.'
fi
echo 'Firmware was not flashed. Use ESPHome to update the board.'
