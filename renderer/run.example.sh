#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Copy to run.sh if you need a custom launcher. Only source a trusted local .env.
set -eu
cd "$(dirname "$0")"
if [ -f .env ]; then
    set -a
    # shellcheck source-path=SCRIPTDIR source=.env.example
    . ./.env
    set +a
fi
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python renderer.py "$@"
fi
exec python3 renderer.py "$@"
