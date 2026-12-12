#!/usr/bin/env bash
set -Eeuo pipefail

if systemctl is-enabled --quiet armbian-zram-config.service &&
   systemctl cat zramswap.service >/dev/null 2>&1; then
    systemctl disable zramswap.service
    if systemctl is-failed --quiet zramswap.service; then
        systemctl reset-failed zramswap.service
    fi
    echo "zram-swap оставлен под управлением Armbian; zramswap.service отключён без остановки."
fi
