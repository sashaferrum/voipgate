#!/usr/bin/env bash
set -Eeuo pipefail

data_dir="${GSMGW_DATA_DIR:-/data/gsmgw}"
group="${GSMGW_DATA_GROUP:-asterisk}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Восстановление прав /data/gsmgw требует root." >&2
    exit 1
fi
if [ -L "$data_dir" ] || [ ! -d "$data_dir" ]; then
    echo "Небезопасный каталог данных: $data_dir" >&2
    exit 1
fi
getent group "$group" >/dev/null

chown "root:$group" "$data_dir"
chmod 2770 "$data_dir"

config="$data_dir/config.yaml"
if [ -L "$config" ] || { [ -e "$config" ] && [ ! -f "$config" ]; }; then
    echo "Небезопасный файл конфигурации: $config" >&2
    exit 1
fi
if [ -f "$config" ]; then
    chown "root:$group" "$config"
    chmod 0660 "$config"
fi
