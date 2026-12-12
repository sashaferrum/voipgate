#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Для самопроверки нужны права root: sudo sh tools/selftest.sh" >&2
    exit 1
fi
cd /opt/gsmgw
exec /opt/gsmgw/venv/bin/python -m gsmgw.selftest
