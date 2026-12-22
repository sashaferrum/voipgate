#!/usr/bin/env bash
# Единая настройка модемов EC25: одинакова для modem1 и modem2, идемпотентна.
# Применяется: GPS не выводится в общий порт, аудиообработка модема отключена,
# голос идёт через последовательный порт (QPCMV сброшен в 0, драйвер включает 1,0),
# сеть Auto (nwscanmode=0).
# Если Asterisk запущен, команды идут через "quectel cmd", иначе напрямую в AT-порт.
set -Eeuo pipefail

ASTERISK_CONF="/run/gsmgw/asterisk/asterisk.conf"
ENABLE_UAC=0
MODEMS=()

usage() {
    cat <<'EOF'
Использование: gsmgw-modem-setup.sh [--enable-uac] [modem1|modem2 ...]

Без аргументов настраиваются оба модема.
--enable-uac   дополнительно включить UAC в USBCFG (перезапускает модем);
               для голоса не нужен, на текущей прошивке UAC-звук пустой.
EOF
}

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { log "ОШИБКА: $*"; exit 1; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --enable-uac) ENABLE_UAC=1 ;;
        --help|-h) usage; exit 0 ;;
        modem1|modem2) MODEMS+=("$1") ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done
[ "${#MODEMS[@]}" -gt 0 ] || MODEMS=(modem1 modem2)
[ "$(id -u)" -eq 0 ] || die "Запустите от root."

asterisk_active() { systemctl is-active --quiet asterisk 2>/dev/null || pgrep -x asterisk >/dev/null; }

direct_at() {
    local node="$1" command="$2" timeout_seconds="${3:-5}"
    python3 - "$node" "$command" "$timeout_seconds" <<'PY'
import os, select, sys, termios, time

device, command, timeout_seconds = sys.argv[1:]
fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
try:
    s = termios.tcgetattr(fd)
    s[0] = s[1] = s[3] = 0
    s[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    s[4] = s[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, s)
    while select.select([fd], [], [], 0)[0]:
        try:
            os.read(fd, 4096)
        except BlockingIOError:
            break
    os.write(fd, (command + "\r").encode("ascii"))
    buf = bytearray()
    end = time.monotonic() + float(timeout_seconds)
    while time.monotonic() < end:
        if not select.select([fd], [], [], 0.2)[0]:
            continue
        try:
            buf.extend(os.read(fd, 4096))
        except BlockingIOError:
            continue
        if b"\r\nOK\r\n" in buf or b"ERROR" in buf:
            break
    sys.stdout.write(buf.decode("utf-8", errors="replace"))
finally:
    os.close(fd)
PY
}

# at <modem> <команда>: печатает ответ, код 0 только при OK
at() {
    local modem="$1" command="$2" response
    if asterisk_active; then
        response="$(asterisk -C "$ASTERISK_CONF" -rx "quectel cmd $modem $command" 2>&1 || true)"
    else
        response="$(direct_at "/dev/gsm${modem#modem}-at" "$command" 5 || true)"
    fi
    printf '%s\n' "$response"
    [[ "$response" == *OK* ]] && [[ "$response" != *ERROR* ]]
}

wait_ready() {
    local modem="$1" n
    for n in $(seq 1 60); do
        at "$modem" AT >/dev/null 2>&1 && return 0
        sleep 1
    done
    return 1
}

configure_modem() {
    local modem="$1" node response fields
    node="/dev/gsm${modem#modem}-at"
    [ -e "$node" ] || { log "$modem: нет $node (модем не виден на USB), пропуск."; return 1; }
    wait_ready "$modem" || { log "$modem: нет ответа на AT."; return 1; }

    log "$modem: GPS не выводится в общий порт."
    at "$modem" 'AT+QGPSCFG="outport","none"' >/dev/null || log "$modem: GPS outport не принят (не критично)."

    log "$modem: сеть Auto (nwscanmode=0)."
    at "$modem" 'AT+QCFG="nwscanmode",0' >/dev/null || log "$modem: nwscanmode не принят."

    log "$modem: аудиообработка отключена (QAUDMOD=3)."
    at "$modem" 'AT+QAUDMOD=3' >/dev/null ||
        die "$modem: режим QAUDMOD=3 не принят."

    # Остаток UAC-режима (1,2) заставляет драйвер перейти в NoVoice.
    response="$(at "$modem" 'AT+QPCMV?' || true)"
    if [[ "$response" == *"+QPCMV: 0"* ]]; then
        log "$modem: QPCMV уже 0."
    else
        log "$modem: сброс AT+QPCMV=0 (текущее: $(printf '%s' "$response" | tr -d '\r\n' | head -c 60))."
        at "$modem" 'AT+QPCMV=0' >/dev/null || log "$modem: QPCMV=0 не принят."
    fi

    if [ "$ENABLE_UAC" -eq 1 ]; then
        enable_uac "$modem"
    fi
    log "$modem: готов."
}

enable_uac() {
    local modem="$1" response fields
    response="$(at "$modem" 'AT+QCFG="USBCFG"')" || die "$modem: не прочитан USBCFG."
    fields="$(printf '%s\n' "$response" |
        sed -n 's/.*+QCFG: "[Uu][Ss][Bb][Cc][Ff][Gg]",//p' | head -n 1 | tr -d '\r')"
    IFS=',' read -r -a f <<< "$fields"
    [ "${#f[@]}" -eq 9 ] || die "$modem: неожиданный ответ USBCFG, UAC не изменён."
    if [ "${f[8]}" = "1" ]; then
        log "$modem: UAC уже включён."
        return 0
    fi
    f[8]=1
    at "$modem" "AT+QCFG=\"USBCFG\",$(IFS=,; printf '%s' "${f[*]}")" >/dev/null || die "$modem: USBCFG не принят."
    at "$modem" 'AT+CFUN=1,1' >/dev/null || true
    sleep 5
    wait_ready "$modem" || die "$modem: не вернулся после перезапуска."
}

failed=0
for m in "${MODEMS[@]}"; do
    configure_modem "$m" || failed=1
done
exit "$failed"
