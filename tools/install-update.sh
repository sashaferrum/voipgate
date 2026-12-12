#!/bin/sh
set -eu

[ "$(id -u)" -eq 0 ] || { echo "Требуются права root." >&2; exit 1; }
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
data=/data/gsmgw/update
if [ -L "$data" ] || { [ -e "$data" ] && [ "$(stat -c '%u:%a' "$data")" != "0:700" ]; }; then
    echo "Небезопасный каталог $data." >&2
    exit 1
fi
install -d -o root -g root -m 700 "$data"
chmod 00700 "$data"
if [ "$(stat -c '%u:%a' "$data")" != "0:700" ]; then
    echo "Не удалось защитить каталог $data." >&2
    exit 1
fi
if [ -e "$data/pending.json" ]; then
    echo "Сначала подтвердите или отмените текущее обновление." >&2
    exit 1
fi
if systemctl is-active --quiet gsmgw-update.service; then
    echo "Дождитесь завершения обновления." >&2
    exit 1
fi
install -d -o root -g root -m 755 /usr/local/libexec
install -m 755 "$root/tools/gsmgw-updater.py" /usr/local/libexec/gsmgw-updater.py
for unit in gsmgw-update.service gsmgw-update-recover.service \
    gsmgw-update-rollback.service gsmgw-update-rollback.timer; do
    install -m 644 "$root/systemd/$unit" "/etc/systemd/system/$unit"
done
install -d -m 755 /etc/systemd/system/gsmgw-watchdog.service.d
install -m 644 "$root/systemd/gsmgw-update-watchdog.conf" \
    /etc/systemd/system/gsmgw-watchdog.service.d/gsmgw-update.conf
systemctl daemon-reload
systemctl start gsmgw-update-recover.service
if [ -e "$data/source.json" ]; then
    echo "Служба обновления установлена; существующий источник сохранён."
else
    echo "Служба обновления установлена; используется источник по умолчанию."
fi
