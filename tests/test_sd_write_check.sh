#!/usr/bin/env bash
set -Eeuo pipefail

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
script="$root/tools/sd-write-check.sh"
device=
for path in /sys/block/*; do
    [ -d "$path" ] || continue
    device=${path##*/}
    break
done
if [ -z "$device" ]; then
    echo "Нет диска для теста в /sys/block." >&2
    exit 1
fi

tmp=$(mktemp -d)
trap 'rm -f -- "$tmp/awk" "$tmp/sleep" "$tmp/counter" "$tmp/output"; rmdir -- "$tmp"' EXIT
cat >"$tmp/awk" <<'EOF'
#!/usr/bin/env bash
if [ -e "$SD_TEST_COUNTER" ]; then
    echo 101
else
    : >"$SD_TEST_COUNTER"
    echo 100
fi
EOF
cat >"$tmp/sleep" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$tmp/awk" "$tmp/sleep"
export SD_TEST_COUNTER="$tmp/counter"
export PATH="$tmp:$PATH"

bash "$script" --device "$device" --seconds 1 --max-bytes 512 >"$tmp/output"
grep -q 'Записано: 512 байт' "$tmp/output"
rm -f -- "$tmp/counter"
if bash "$script" --device "$device" --seconds 1 --max-bytes 511 >"$tmp/output" 2>&1; then
    echo "Превышение предела не обнаружено." >&2
    exit 1
fi
grep -q 'Превышен заданный предел' "$tmp/output"
if bash "$script" --device "$device" --seconds 0 >"$tmp/output" 2>&1; then
    echo "Нулевая длительность не отклонена." >&2
    exit 1
fi
if bash "$script" --device "$device" --max-bytes "" >"$tmp/output" 2>&1; then
    echo "Пустой предел не отклонён." >&2
    exit 1
fi
echo "Проверки sd-write-check пройдены."
