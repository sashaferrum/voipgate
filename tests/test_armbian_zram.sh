#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -f "$tmp/systemctl" "$tmp/log"; rmdir "$tmp"' EXIT

cat > "$tmp/systemctl" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "$ZRAM_TEST_LOG"
case "$1" in
    is-enabled) [ "${ARMBIAN_ENABLED:-yes}" = yes ] ;;
    cat) [ "${ZRAM_PRESENT:-yes}" = yes ] ;;
    is-failed) [ "${ZRAM_FAILED:-yes}" = yes ] ;;
esac
EOF
chmod +x "$tmp/systemctl"
export PATH="$tmp:$PATH" ZRAM_TEST_LOG="$tmp/log"

bash "$root/tools/retain-armbian-zram.sh"
grep -qx 'disable zramswap.service' "$tmp/log"
grep -qx 'reset-failed zramswap.service' "$tmp/log"
if grep -Eq '(^| )(stop|--now|restart)( |$)' "$tmp/log"; then
    echo "Нельзя останавливать работающий zram-swap." >&2
    exit 1
fi

: > "$tmp/log"
ARMBIAN_ENABLED=no bash "$root/tools/retain-armbian-zram.sh"
if grep -q '^disable ' "$tmp/log"; then
    echo "Без включённого Armbian zram отключать zramswap нельзя." >&2
    exit 1
fi

: > "$tmp/log"
ZRAM_PRESENT=no bash "$root/tools/retain-armbian-zram.sh"
if grep -q '^disable ' "$tmp/log"; then
    echo "Отсутствующую службу отключать нельзя." >&2
    exit 1
fi

: > "$tmp/log"
ZRAM_FAILED=no bash "$root/tools/retain-armbian-zram.sh"
grep -qx 'disable zramswap.service' "$tmp/log"
if grep -q '^reset-failed ' "$tmp/log"; then
    echo "Исправную службу не нужно сбрасывать." >&2
    exit 1
fi
echo "Проверки выбора службы zram пройдены."
