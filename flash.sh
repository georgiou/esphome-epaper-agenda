#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
set -eu
umask 077
cd "$(dirname "$0")"

# Board IDs are directory names, never arbitrary paths supplied to !include.
is_board() {
    case "$1" in
        ''|[!a-z0-9]*|*[!a-z0-9-]*|*-) return 1 ;;
    esac
    [ -f "firmware/boards/$1/hardware.yaml" ]
}

board=''
device=''
ota=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        --list)
            for dir in firmware/boards/*; do
                id=${dir##*/}
                if is_board "$id"; then printf '%s\n' "$id"; fi
            done
            exit 0 ;;
        -h|--help)
            echo 'Usage: ./flash.sh --list'
            echo '       ./flash.sh [--board ID] [--ota] [--device DEVICE] [ESPHome run options...]'
            echo 'Defaults: board from agenda.yaml, USB on /dev/ttyACM0.'
            exit 0 ;;
        --board)
            if ! is_board "${2:-}"; then
                echo 'Missing or unknown board ID. Run ./flash.sh --list for supported boards.' >&2
                exit 2
            fi
            board=$2
            shift 2 ;;
        --device)
            device=${2:?Expected a USB path or OTA address after --device}
            shift 2 ;;
        --ota) ota=true; shift ;;
        --) shift; break ;;
        *) break ;;
    esac
done

if [ ! -r secrets.yaml ]; then
    echo 'Missing secrets.yaml. Configure it from secrets.example.yaml before flashing.' >&2
    exit 1
fi

# ESPHome substitutions precede the command; device and run options follow it.
if [ "$ota" = false ]; then
    device=${device:-${USB_DEVICE:-/dev/ttyACM0}}
fi
if [ -n "$device" ]; then
    set -- --device "$device" "$@"
fi
set -- run agenda.yaml "$@"
if [ -n "$board" ]; then
    set -- -s board_id "$board" "$@"
fi
set -- ghcr.io/esphome/esphome:2026.10.1 "$@"
if [ "$ota" = false ]; then
    set -- --device="$device" --group-add keep-groups "$@"
fi

# Share ESPHome toolchains, but isolate firmware containing credentials by checkout.
case "${XDG_CACHE_HOME:-}" in
    /*) cache_home=$XDG_CACHE_HOME ;;
    *)  cache_home=${HOME:?}/.cache ;;
esac
tools_cache="$cache_home/esphome"
checkout=$(pwd -P | sha256sum)
project_cache="$cache_home/esphome-epaper-agenda/${checkout%% *}"
mkdir -p "$tools_cache" "$project_cache"
chmod 700 "$project_cache"

# Use the shared SELinux label (:z) only for /cache, not private project files.
if [ -d local ]; then
    set -- -v "$PWD/local:/config/local:ro,Z" "$@"
fi
exec podman run --rm -it --net host \
    -v "$PWD/agenda.yaml:/config/agenda.yaml:ro,Z" \
    -v "$PWD/firmware:/config/firmware:ro,Z" \
    -v "$PWD/components:/config/components:ro,Z" \
    -v "$PWD/secrets.yaml:/config/secrets.yaml:ro,Z" \
    -v "$tools_cache:/cache:z" \
    -v "$project_cache:/config/.esphome:Z" \
    "$@"
