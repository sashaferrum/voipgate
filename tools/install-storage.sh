#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ "$(id -u)" -ne 0 ]; then
    echo "Запустите установщик от root." >&2
    exit 1
fi
if [ ! -x /opt/gsmgw/venv/bin/python ] || [ ! -f /opt/gsmgw/gsmgw/flush.py ]; then
    echo "Сначала установите обновлённый код шлюза в /opt/gsmgw." >&2
    exit 1
fi
if ! getent group systemd-journal >/dev/null; then
    echo "Не найдена группа systemd-journal." >&2
    exit 1
fi
if [ ! -d /data/gsmgw ]; then
    echo "Не найден /data/gsmgw." >&2
    exit 1
fi

check_managed() {
    local source="$1" target="$2"
    if [ -e "$target" ] && ! cmp -s "$source" "$target"; then
        echo "Существующий файл $target отличается; проверьте его вручную." >&2
        exit 1
    fi
}

install_managed() {
    local source="$1" target="$2"
    check_managed "$source" "$target"
    install -D -m 644 "$source" "$target"
}

if findmnt --fstab -n --mountpoint /var/log >/dev/null 2>&1; then
    echo "В fstab уже настроен /var/log; автоматическая замена запрещена." >&2
    exit 1
fi

for unit in gsmgw-flush.service gsmgw-flush.timer gsmgw-flush-on-shutdown.service var-log.mount; do
    check_managed "$SOURCE_ROOT/systemd/$unit" "/etc/systemd/system/$unit"
done
check_managed "$SOURCE_ROOT/systemd/gsmgw-journald.conf" /etc/systemd/journald.conf.d/99-gsmgw.conf
check_managed "$SOURCE_ROOT/systemd/gsmgw-fail2ban.local" /etc/fail2ban/fail2ban.d/99-gsmgw.local
check_managed "$SOURCE_ROOT/systemd/gsmgw-chrony.conf" /etc/systemd/system/chrony.service.d/gsmgw.conf
check_managed "$SOURCE_ROOT/systemd/gsmgw-web-storage.conf" /etc/systemd/system/gsmgw-web.service.d/gsmgw-storage.conf
check_managed "$SOURCE_ROOT/systemd/gsmgw-logrotate.conf" /etc/systemd/system/logrotate.service.d/gsmgw.conf
check_managed "$SOURCE_ROOT/systemd/gsmgw-hardware-monitor.conf" /etc/systemd/system/armbian-hardware-monitor.service.d/gsmgw.conf

install -d -m 755 /var/log.hdd
for unit in gsmgw-flush.service gsmgw-flush.timer gsmgw-flush-on-shutdown.service var-log.mount; do
    install_managed "$SOURCE_ROOT/systemd/$unit" "/etc/systemd/system/$unit"
done
install_managed "$SOURCE_ROOT/systemd/gsmgw-journald.conf" \
    /etc/systemd/journald.conf.d/99-gsmgw.conf
install_managed "$SOURCE_ROOT/systemd/gsmgw-fail2ban.local" \
    /etc/fail2ban/fail2ban.d/99-gsmgw.local
install_managed "$SOURCE_ROOT/systemd/gsmgw-chrony.conf" \
    /etc/systemd/system/chrony.service.d/gsmgw.conf
install_managed "$SOURCE_ROOT/systemd/gsmgw-web-storage.conf" \
    /etc/systemd/system/gsmgw-web.service.d/gsmgw-storage.conf
install_managed "$SOURCE_ROOT/systemd/gsmgw-logrotate.conf" \
    /etc/systemd/system/logrotate.service.d/gsmgw.conf
install_managed "$SOURCE_ROOT/systemd/gsmgw-hardware-monitor.conf" \
    /etc/systemd/system/armbian-hardware-monitor.service.d/gsmgw.conf

systemctl daemon-reload
systemctl enable var-log.mount gsmgw-flush.timer gsmgw-flush-on-shutdown.service
bash "$SOURCE_ROOT/tools/retain-armbian-zram.sh"
for unit in armbian-ramlog.service rsyslog.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
        systemctl disable "$unit"
    fi
done
for unit in apt-daily.timer apt-daily-upgrade.timer man-db.timer e2scrub_all.timer; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
        systemctl disable --now "$unit"
    fi
done
for unit in e2scrub_reap.service unattended-upgrades.service; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
        systemctl disable "$unit"
    fi
done
if systemctl cat fake-hwclock-save.timer >/dev/null 2>&1; then
    systemctl enable --now fake-hwclock-save.timer
else
    echo "Резервный fake-hwclock-save.timer отсутствует." >&2
fi

echo "Настройки установлены. Перезагрузите устройство для перехода на RAM-хранение."
echo "Автоматические обновления отключены; устанавливайте обновления безопасности вручную."
