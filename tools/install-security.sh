#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
client=""
console=0
case "${1:-}" in
    --ssh-client)
        [ "$#" -eq 2 ] || { echo "Укажите адрес SSH-клиента." >&2; exit 2; }
        client="$2"
        ;;
    --console)
        [ "$#" -eq 1 ] || exit 2
        console=1
        ;;
    *)
        echo "Использование: sudo bash tools/install-security.sh --ssh-client IP | --console" >&2
        exit 2
        ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "Требуются права root." >&2; exit 1; }
if [ ! -x /opt/gsmgw/venv/bin/python ] || [ ! -f /data/gsmgw/config.yaml ]; then
    echo "Сначала установите приложение и config.yaml." >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
missing=()
for package in ufw fail2ban iptables python3-systemd; do
    dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null | grep -qx installed ||
        missing+=("$package")
done
if [ "${#missing[@]}" -ne 0 ]; then
    apt-get install -y --no-install-recommends "${missing[@]}"
fi

grep -Eq '^IPV6=yes$' /etc/default/ufw ||
    { echo "Включите IPV6=yes в /etc/default/ufw перед установкой." >&2; exit 1; }

install_if_changed() {
    local source="$1" target="$2" mode="${3:-644}"
    if [ ! -f "$target" ] || ! diff -q --strip-trailing-cr "$source" "$target" >/dev/null; then
        install -D -m "$mode" "$source" "$target"
    fi
}

fail2ban_restart=0
for pair in \
    "$SOURCE_ROOT/systemd/gsmgw-fail2ban-service.conf:/etc/systemd/system/fail2ban.service.d/gsmgw.conf" \
    "$SOURCE_ROOT/systemd/gsmgw-fail2ban-retention.local:/etc/fail2ban/fail2ban.d/98-gsmgw-retention.local" \
    "$SOURCE_ROOT/systemd/gsmgw-tls.conf:/etc/fail2ban/filter.d/gsmgw-tls.conf" \
    "$SOURCE_ROOT/systemd/gsmgw-jails.local:/etc/fail2ban/jail.d/99-gsmgw.local"; do
    source="${pair%%:*}"
    target="${pair#*:}"
    if [ ! -f "$target" ] || ! diff -q --strip-trailing-cr "$source" "$target" >/dev/null; then
        if [ -e "$target" ] && ! grep -Eq '^# Managed by gsmgw\.[[:space:]]*$' "$target"; then
            echo "Файл $target занят сторонней конфигурацией." >&2
            exit 1
        fi
        fail2ban_restart=1
    fi
done

for file in gsmgw/security.py gsmgw/security_control.py gsmgw/configgen.py gsmgw/core/config.py; do
    install_if_changed "$SOURCE_ROOT/$file" "/opt/gsmgw/$file"
done
for file in install-security.sh secure-ssh.sh; do
    install_if_changed "$SOURCE_ROOT/tools/$file" "/opt/gsmgw/tools/$file" 755
done
for file in gsmgw-jails.local gsmgw-tls.conf gsmgw-fail2ban.local \
    gsmgw-fail2ban-service.conf gsmgw-fail2ban-retention.local \
    gsmgw-firewall.service gsmgw-firewall.timer gsmgw-firewall.path \
    gsmgw-security-control.socket gsmgw-security-control@.service \
    gsmgw-os-update.service; do
    install_if_changed "$SOURCE_ROOT/systemd/$file" "/opt/gsmgw/systemd/$file"
done
for unit in gsmgw-firewall.service gsmgw-firewall.timer gsmgw-firewall.path \
    gsmgw-security-control.socket gsmgw-security-control@.service \
    gsmgw-os-update.service; do
    install_if_changed "$SOURCE_ROOT/systemd/$unit" "/etc/systemd/system/$unit"
done

jail=/etc/fail2ban/jail.d/99-gsmgw.local
if [ -e "$jail" ] && ! grep -Eq '^# Managed by gsmgw\.[[:space:]]*$' "$jail"; then
    echo "Файл $jail занят сторонней конфигурацией." >&2
    exit 1
fi
fail2ban_config=/etc/fail2ban/fail2ban.d/99-gsmgw.local
if [ ! -e "$fail2ban_config" ]; then
    fail2ban_restart=1
fi
if [ -e "$fail2ban_config" ] &&
   ! diff -q --strip-trailing-cr "$SOURCE_ROOT/systemd/gsmgw-fail2ban.local" "$fail2ban_config" >/dev/null; then
    echo "Файл $fail2ban_config отличается; проверьте его вручную." >&2
    exit 1
fi
install_if_changed "$SOURCE_ROOT/systemd/gsmgw-fail2ban.local" "$fail2ban_config"
install_if_changed "$SOURCE_ROOT/systemd/gsmgw-fail2ban-service.conf" \
    /etc/systemd/system/fail2ban.service.d/gsmgw.conf
install_if_changed "$SOURCE_ROOT/systemd/gsmgw-fail2ban-retention.local" \
    /etc/fail2ban/fail2ban.d/98-gsmgw-retention.local
install_if_changed "$SOURCE_ROOT/systemd/gsmgw-tls.conf" /etc/fail2ban/filter.d/gsmgw-tls.conf
backup="$(mktemp /run/gsmgw-jails.XXXXXX)"
had_jail=0
if [ -e "$jail" ]; then
    cp -p "$jail" "$backup"
    had_jail=1
fi
install_if_changed "$SOURCE_ROOT/systemd/gsmgw-jails.local" "$jail"
if ! fail2ban-client -t; then
    if [ "$had_jail" -eq 1 ]; then
        cp -p "$backup" "$jail"
    else
        rm -f -- "$jail"
    fi
    rm -f -- "$backup"
    echo "Проверка fail2ban не пройдена; конфигурация jail восстановлена." >&2
    exit 1
fi
rm -f -- "$backup"

cd /opt/gsmgw
if [ "$console" -eq 1 ]; then
    /opt/gsmgw/venv/bin/python -m gsmgw.security
else
    /opt/gsmgw/venv/bin/python -m gsmgw.security --ssh-client "$client"
fi
ufw default deny incoming
ufw default deny routed
ufw default allow outgoing
ufw --force enable

systemctl daemon-reload
systemctl enable --now gsmgw-firewall.timer gsmgw-firewall.path
systemctl enable --now gsmgw-security-control.socket
systemctl enable fail2ban
if [ "$fail2ban_restart" -eq 1 ] || ! systemctl is-active --quiet fail2ban; then
    systemctl restart fail2ban
fi
ready=0
attempt=0
while [ "$attempt" -lt 20 ]; do
    if fail2ban-client ping >/dev/null 2>&1; then
        ready=1
        break
    fi
    attempt=$((attempt + 1))
    sleep 1
done
if [ "$ready" -ne 1 ]; then
    echo "fail2ban не запустился; проверьте systemctl status fail2ban." >&2
    exit 1
fi
fail2ban-client status
ufw status verbose

echo "Парольный вход SSH не отключён автоматически: сначала проверьте вход по ключу."
echo "Настройки журнала безопасности вступят в силу после перезапуска Asterisk."
