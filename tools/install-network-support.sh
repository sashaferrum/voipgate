#!/bin/bash
set -Eeuo pipefail

SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ "$(id -u)" -ne 0 ]; then
    echo "Запустите установщик от root." >&2
    exit 1
fi

if [ ! -x /opt/gsmgw/venv/bin/python ] ||
   [ ! -f /opt/gsmgw/gsmgw/network_apply.py ]; then
    echo "Сначала установите код шлюза и виртуальное окружение в /opt/gsmgw." >&2
    exit 1
fi

systemctl is-active --quiet systemd-networkd ||
    { echo "systemd-networkd должен быть запущен до установки Wi-Fi-маршрутизации." >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get install -y --no-install-recommends iw wpasupplicant

install -d -m 755 /etc/systemd/system/wpa_supplicant@.service.d
install -m 644 "$SOURCE_ROOT/systemd/gsmgw-network-prepare.service" \
    /etc/systemd/system/gsmgw-network-prepare.service
install -m 644 "$SOURCE_ROOT/systemd/gsmgw-network-apply.service" \
    /etc/systemd/system/gsmgw-network-apply.service
install -m 644 "$SOURCE_ROOT/systemd/gsmgw-network-apply.path" \
    /etc/systemd/system/gsmgw-network-apply.path
install -m 644 "$SOURCE_ROOT/systemd/wpa_supplicant@.service.d/gsmgw.conf" \
    /etc/systemd/system/wpa_supplicant@.service.d/gsmgw.conf

systemctl daemon-reload
systemctl enable gsmgw-network-prepare.service
systemctl enable gsmgw-network-apply.service
systemctl enable --now gsmgw-network-apply.path
systemctl start gsmgw-network-prepare.service
systemctl start gsmgw-network-apply.service

echo "Сетевые службы установлены. Wi-Fi остаётся выключенным до настройки в веб-интерфейсе."
