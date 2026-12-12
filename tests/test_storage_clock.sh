#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -f "$tmp/id" "$tmp/getent" "$tmp/findmnt" "$tmp/install" "$tmp/systemctl" "$tmp/storage.sh" "$tmp/log" "$tmp/output" "$tmp/opt/venv/bin/python" "$tmp/opt/gsmgw/flush.py"; rmdir "$tmp/opt/venv/bin" "$tmp/opt/venv" "$tmp/opt/gsmgw" "$tmp/opt" "$tmp/data" "$tmp"' EXIT
mkdir -p "$tmp/opt/venv/bin" "$tmp/opt/gsmgw" "$tmp/data"
printf '#!/bin/sh\nexit 0\n' > "$tmp/opt/venv/bin/python"
: > "$tmp/opt/gsmgw/flush.py"
chmod +x "$tmp/opt/venv/bin/python"

cat > "$tmp/id" <<'EOF'
#!/bin/sh
echo 0
EOF
cat > "$tmp/getent" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$tmp/findmnt" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$tmp/install" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$tmp/systemctl" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "$CLOCK_TEST_LOG"
if [ "$1" = cat ] && [ "$2" = fake-hwclock-save.timer ]; then
    [ "${CLOCK_TEST_PRESENT:-yes}" = yes ]
fi
EOF
chmod +x "$tmp/id" "$tmp/getent" "$tmp/findmnt" "$tmp/install" "$tmp/systemctl"
sed \
    -e "s|^SOURCE_ROOT=.*|SOURCE_ROOT=\"$root\"|" \
    -e "s|/opt/gsmgw|$tmp/opt|g" \
    -e "s|/data/gsmgw|$tmp/data|g" \
    -e "s|/etc/systemd|$tmp/etc/systemd|g" \
    -e "s|/etc/fail2ban|$tmp/etc/fail2ban|g" \
    -e "s|/var/log|$tmp/var/log|g" \
    "$root/tools/install-storage.sh" > "$tmp/storage.sh"
export PATH="$tmp:$PATH" CLOCK_TEST_LOG="$tmp/log"

bash "$tmp/storage.sh" > "$tmp/output" 2>&1
grep -qx 'enable --now fake-hwclock-save.timer' "$tmp/log"

: > "$tmp/log"
CLOCK_TEST_PRESENT=no bash "$tmp/storage.sh" > "$tmp/output" 2>&1
grep -q 'fake-hwclock-save.timer отсутствует' "$tmp/output"
if grep -qx 'enable --now fake-hwclock-save.timer' "$tmp/log"; then
    echo "Отсутствующий fake-hwclock был ошибочно включён." >&2
    exit 1
fi
echo "Проверки резервного fake-hwclock пройдены."
