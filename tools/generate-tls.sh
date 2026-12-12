#!/bin/sh
set -eu

secrets=/data/gsmgw/secrets
if [ "$(id -u)" -ne 0 ] || [ "$#" -eq 0 ]; then
    echo "Использование: sudo sh tools/generate-tls.sh <DNS-имя или IP> [...]" >&2
    exit 1
fi
if [ -e "$secrets/server.crt" ] && [ -e "$secrets/server.key" ]; then
    echo "Серверный сертификат уже существует; замена не выполняется."
    exit 0
fi
for name in server.crt server.key ca.crt ca.key; do
    if [ -e "$secrets/$name" ]; then
        echo "Неполный комплект TLS: существует $secrets/$name; автоматическая замена запрещена." >&2
        exit 1
    fi
done

tmp=$(mktemp -d /run/gsmgw-tls.XXXXXX)
cleanup() {
    rm -f -- "$tmp/ca.key" "$tmp/ca.crt" "$tmp/ca.srl" "$tmp/server.key" \
        "$tmp/server.csr" "$tmp/server.crt" "$tmp/extensions"
    rmdir "$tmp"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
umask 077
python3 - "$@" >"$tmp/extensions" <<'PY'
import ipaddress
import re
import sys

names = []
for value in sys.argv[1:]:
    try:
        names.append("IP:" + str(ipaddress.ip_address(value)))
    except ValueError:
        if not re.fullmatch(
            r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*", value
        ):
            sys.exit("Некорректное DNS-имя или IP: " + value)
        names.append("DNS:" + value)
print("basicConstraints=critical,CA:FALSE")
print("keyUsage=critical,digitalSignature,keyEncipherment")
print("extendedKeyUsage=serverAuth")
print("subjectAltName=" + ",".join(names))
PY
openssl req -x509 -newkey rsa:3072 -nodes -days 3650 \
    -subj "/CN=GSMGW local CA" -keyout "$tmp/ca.key" -out "$tmp/ca.crt"
openssl req -new -newkey rsa:2048 -nodes -subj "/CN=gsmgw" \
    -keyout "$tmp/server.key" -out "$tmp/server.csr"
openssl x509 -req -in "$tmp/server.csr" -CA "$tmp/ca.crt" -CAkey "$tmp/ca.key" \
    -CAcreateserial -days 825 -extfile "$tmp/extensions" -out "$tmp/server.crt"
openssl verify -CAfile "$tmp/ca.crt" "$tmp/server.crt"
install -d -o asterisk -g asterisk -m 700 "$secrets"
install -o asterisk -g asterisk -m 600 "$tmp/ca.key" "$secrets/ca.key"
install -o asterisk -g asterisk -m 600 "$tmp/server.key" "$secrets/server.key"
install -o asterisk -g asterisk -m 640 "$tmp/ca.crt" "$secrets/ca.crt"
install -o asterisk -g asterisk -m 640 "$tmp/server.crt" "$secrets/server.crt"
echo "Сертификат создан. Импортируйте ca.crt в SIP-клиент."
