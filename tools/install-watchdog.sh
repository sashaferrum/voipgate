#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "Запустите установку от root." >&2
    exit 1
fi

# shellcheck source=/dev/null
. /etc/os-release
if [ "${ID:-}" != "debian" ] || [ "${VERSION_ID:-}" != "13" ] ||
   [ "$(dpkg --print-architecture)" != "armhf" ]; then
    echo "Требуется Armbian на Debian 13, архитектура armhf." >&2
    exit 1
fi
if [ ! -r /proc/device-tree/model ] ||
   [ "$(tr -d '\000' < /proc/device-tree/model)" != "Xunlong Orange Pi Zero" ]; then
    echo "Требуется Orange Pi Zero; автоматическая настройка остановлена." >&2
    exit 1
fi

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
install -d -m 755 /data/gsmgw
if [ ! -e /data/gsmgw/hardware.yaml ]; then
    install -m 644 "$root/hardware.yaml" /data/gsmgw/hardware.yaml
fi

if ! command -v gpioset >/dev/null || ! command -v gpiodetect >/dev/null; then
    echo "Для начального кормления watchdog необходимы gpiod и gpioset версии 2." >&2
    exit 1
fi
gpio_spec=$(python3 -B - "$root" <<'PY'
import os
import re
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from gsmgw.core.config import ConfigError, load_hardware

try:
    pin = load_hardware("/data/gsmgw/hardware.yaml")["watchdog"]["wdi"]
    if pin["chip"] is None:
        raise ValueError("WDI не настроен в hardware.yaml")
    result = subprocess.run(["gpiodetect"], check=True, capture_output=True, text=True)
    chips = []
    for row in result.stdout.splitlines():
        match = re.fullmatch(r"(gpiochip\d+) \[([^\]]+)\] \((\d+) lines\)", row)
        if match:
            chips.append((match.group(1), match.group(2), int(match.group(3))))
    identifier = pin["chip"]
    if identifier.startswith("/dev/"):
        identifier = os.path.basename(os.path.realpath(identifier))
    matches = [chip for chip in chips if identifier in chip[:2]]
    if len(matches) != 1 or pin["line"] >= matches[0][2]:
        raise ValueError("контроллер WDI не найден однозначно или номер линии вне диапазона")
    print("/dev/" + matches[0][0], pin["line"])
except (ConfigError, OSError, subprocess.SubprocessError, ValueError) as exc:
    sys.exit(f"Ошибка проверки WDI: {exc}")
PY
)
gpio_chip=${gpio_spec% *}
gpio_line=${gpio_spec#* }
bootstrap_unit=gsmgw-watchdog-bootstrap.service

report_failure() {
    result=$?
    if [ "$result" -ne 0 ] && systemctl is-active --quiet "$bootstrap_unit"; then
        echo "Установка прервана; временное кормление watchdog остаётся активным до перезагрузки." >&2
    fi
}
trap report_failure 0

start_bootstrap() {
    if systemctl is-active --quiet "$bootstrap_unit"; then
        return
    fi
    systemd-run --unit=gsmgw-watchdog-bootstrap --property=Type=exec \
        --property=Restart=on-failure -- /usr/bin/gpioset -c "$gpio_chip" \
        -t 3s "$gpio_line=0"
    sleep 1
    if ! systemctl is-active --quiet "$bootstrap_unit"; then
        echo "Не удалось запустить временное кормление watchdog." >&2
        exit 1
    fi
}

if ! systemctl is-active --quiet gsmgw-watchdog.service; then
    start_bootstrap
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3 python3-yaml python3-libgpiod gpiod
if ! getent group asterisk >/dev/null; then
    groupadd --system asterisk
fi
install -d -m 755 /opt/gsmgw/gsmgw/core /opt/gsmgw/gsmgw/hw /opt/gsmgw/tools /data/gsmgw
install -m 644 "$root/gsmgw/__init__.py" "$root/gsmgw/watchdog.py" "$root/gsmgw/health.py" "$root/gsmgw/modem_state.py" "$root/gsmgw/recovery.py" /opt/gsmgw/gsmgw/
install -m 644 "$root/gsmgw/core/__init__.py" "$root/gsmgw/core/config.py" /opt/gsmgw/gsmgw/core/
install -m 644 "$root/gsmgw/hw/__init__.py" "$root/gsmgw/hw/gpio.py" /opt/gsmgw/gsmgw/hw/
install -m 755 "$root/tools/modem-power.py" /opt/gsmgw/tools/
cd /opt/gsmgw
/usr/bin/python3 -m gsmgw.watchdog --check
install -m 644 "$root/systemd/gsmgw-watchdog.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable gsmgw-watchdog.service
if systemctl is-active --quiet "$bootstrap_unit"; then
    systemctl stop "$bootstrap_unit"
fi
if ! systemctl restart gsmgw-watchdog.service; then
    echo "Ошибка запуска демона; восстанавливается временное кормление watchdog." >&2
    systemctl stop gsmgw-watchdog.service
    start_bootstrap
    exit 1
fi
sleep 4
systemctl is-active --quiet gsmgw-watchdog.service
test -S /run/gsmgw/modem.sock
test -s /run/gsmgw/watchdog.json
systemctl --no-pager --full status gsmgw-watchdog.service
