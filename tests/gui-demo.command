#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ ! -x .venv/bin/python ]; then
    echo "Сначала установите компоненты окна через start.command."
    exit 1
fi
exec .venv/bin/python tests/gui_demo.py
