#!/usr/bin/env bash
set -Eeuo pipefail

ASTERISK_VERSION="22.12.0"
QUECTEL_COMMIT="a6454332d8f7331b10ea266d3e8ff1f0b02d5aa6"
ASTERISK_URL="https://downloads.asterisk.org/pub/telephony/asterisk"
QUECTEL_URL="https://github.com/yasserboutaleb/asterisk-chan-quectel.git"
LOG_FILE="/root/gsmgw-install.log"
BUILD_DIR="/usr/src"
DATA_DIR="/data/gsmgw"
UDEV_RULE="/etc/udev/rules.d/70-gsmgw-modems.rules"
FROM_STAGE=1
ENABLE_UAC=0
ONE_TIME_ADMIN_PASSWORD=""

usage() {
    cat <<'EOF'
Установка GSM-VoIP шлюза, этапы 1–8.

Использование: sudo ./install.sh [--from 1..8]
               [--enable-uac]

--from N                 продолжить с этапа N (предыдущие этапы пропускаются)
--enable-uac              включить UAC, сохранив остальные
                         значения USBCFG и перезапустив модем
--help                   показать справку

Требуется работающий начальный gsmgw-watchdog из подготовленного образа.
При установке из SSH sudo должен сохранять SSH_CONNECTION.
Порядок modem1/modem2 определяется автоматически по USB-путям.
Параметры USBCFG могут перезапустить USB-интерфейс модема.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --from)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            FROM_STAGE="$2"
            shift 2
            ;;
        --enable-uac)
            ENABLE_UAC=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "Неизвестный параметр: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if ! [[ "$FROM_STAGE" =~ ^[1-8]$ ]]; then
    echo "--from должен быть числом от 1 до 8." >&2
    exit 2
fi
log() {
    printf '[%s] %s\n' "$(date '+%F %T')" "$*"
}

die() {
    log "ОШИБКА: $*"
    exit 1
}

read_admin_init_output() {
    local admin_output="$1" admin_prefix="Одноразовый пароль администратора: "
    ONE_TIME_ADMIN_PASSWORD=""
    case "$admin_output" in
        "$admin_prefix"*)
            ONE_TIME_ADMIN_PASSWORD="${admin_output#"$admin_prefix"}"
            ONE_TIME_ADMIN_PASSWORD="${ONE_TIME_ADMIN_PASSWORD%%$'\n'*}"
            [ -n "$ONE_TIME_ADMIN_PASSWORD" ] ||
                die "Команда инициализации не вернула одноразовый пароль."
            ;;
        "Существующий пароль администратора сохранён.")
            ;;
        *)
            die "Неожиданный ответ команды инициализации пароля администратора."
            ;;
    esac
}

print_completion_summary() {
    log "Этапы установки завершены; проверьте аппаратные пункты в README."
    if [ -n "$ONE_TIME_ADMIN_PASSWORD" ]; then
        printf '\nВАЖНО: сохраните пароль администратора и смените его после первого входа.\n'
        printf 'Одноразовый пароль администратора: %s\n' "$ONE_TIME_ADMIN_PASSWORD"
    fi
}

require_root_and_platform() {
    [ "$(id -u)" -eq 0 ] || die "Запустите установщик от root (sudo ./install.sh)."
    [ -r /etc/os-release ] || die "Не найден /etc/os-release."
    # shellcheck source=/dev/null
    . /etc/os-release
    [ "${VERSION_CODENAME:-}" = "trixie" ] ||
        die "Требуется Debian 13 (trixie), обнаружено: ${VERSION_CODENAME:-неизвестно}."
    [ "$(dpkg --print-architecture)" = "armhf" ] ||
        die "Требуется архитектура armhf."
    [ -r /etc/armbian-release ] ||
        die "Не обнаружен Armbian (/etc/armbian-release)."
    [ -r /proc/device-tree/model ] ||
        die "Не удалось определить модель платы."
    local model
    model="$(tr -d '\000' < /proc/device-tree/model)"
    case "$model" in
        *"Orange Pi Zero"*) ;;
        *) die "Требуется Orange Pi Zero; обнаружено: $model" ;;
    esac
    local memory_kb
    memory_kb="$(awk '/MemTotal:/ {print $2}' /proc/meminfo)"
    [ "$memory_kb" -ge 400000 ] ||
        die "Объём RAM меньше ожидаемых 512 МБ: ${memory_kb} kB."
    log "Платформа проверена: $model, Debian ${VERSION_CODENAME}, armhf."
}

source_root() {
    SOURCE_ROOT="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
    if [ ! -f "$SOURCE_ROOT/hardware.yaml" ] || [ ! -f "$SOURCE_ROOT/config.yaml" ]; then
        die "Запустите скрипт из репозитория GSM-VoIP шлюза."
    fi
    [ "$SOURCE_ROOT" != "/opt/gsmgw" ] ||
        die "Исходный репозиторий должен находиться отдельно от /opt/gsmgw."
}

check_watchdog_for_install() {
    systemctl is-active --quiet gsmgw-watchdog.service ||
        die "Начальный watchdog не работает. Используйте подготовленный образ с работающим watchdog."
    if [ "$FROM_STAGE" -le 7 ] &&
       ! systemctl show gsmgw-watchdog.service -p ExecStart --value | grep -q -- '--bootstrap'; then
        die "Для длительной сборки требуется начальный режим watchdog (--bootstrap); штатное восстановление может прервать установку."
    fi
}

prepare_data() {
    install -d -m 755 "$DATA_DIR"
    if [ ! -e "$DATA_DIR/hardware.yaml" ]; then
        install -m 644 "$SOURCE_ROOT/hardware.yaml" "$DATA_DIR/hardware.yaml"
        log "Установлен начальный $DATA_DIR/hardware.yaml."
    else
        log "Существующий hardware.yaml сохранён без изменений."
    fi
    if [ ! -e "$DATA_DIR/config.yaml" ]; then
        install -m 640 "$SOURCE_ROOT/config.yaml" "$DATA_DIR/config.yaml"
        log "Установлен начальный $DATA_DIR/config.yaml."
    else
        log "Существующий config.yaml сохранён без изменений."
    fi
}

stage_1() {
    log "Этап 1/8: проверка системы, hostname, часовой пояс, индексы пакетов."
    local hostname=""
    local timezone=""
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml' >/dev/null 2>&1; then
        if ! hostname="$(python3 - "$DATA_DIR/config.yaml" hostname <<'PY'
import sys
import yaml

path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict) or not isinstance(value.get("system"), dict):
        raise ValueError("ожидается объект с разделом system")
    hostname = value["system"].get("hostname")
    if not isinstance(hostname, str):
        raise ValueError("system.hostname должен быть строкой")
except (OSError, UnicodeError, yaml.YAMLError, ValueError) as exc:
    raise SystemExit(f"{path}: ошибка конфигурации: {exc}") from exc
print(hostname)
PY
)"; then
            die "Исправьте config.yaml; существующий файл не изменён. Инструкция восстановления — в README."
        fi
        if ! timezone="$(python3 - "$DATA_DIR/config.yaml" <<'PY'
import sys
import yaml

path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    timezone = value["system"].get("timezone")
    if timezone is not None and not isinstance(timezone, str):
        raise ValueError("system.timezone должен быть строкой")
except (OSError, UnicodeError, yaml.YAMLError, ValueError, TypeError) as exc:
    raise SystemExit(f"{path}: ошибка конфигурации: {exc}") from exc
print(timezone or "")
PY
)"; then
            die "Исправьте config.yaml; существующий файл не изменён. Инструкция восстановления — в README."
        fi
    else
        hostname="$(sed -n 's/^  hostname:[[:space:]]*//p' "$DATA_DIR/config.yaml" |
            tr -d '"'\'' ' | head -n 1)"
        timezone="$(sed -n 's/^  timezone:[[:space:]]*//p' "$DATA_DIR/config.yaml" |
            tr -d '"'\'' ' | head -n 1)"
    fi
    [[ "$hostname" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]{0,57}$ ]] ||
        die "Не найден или недопустим system.hostname в $DATA_DIR/config.yaml. Существующий файл не изменён; см. README."
    if [ "$(hostname)" != "$hostname" ]; then
        hostnamectl set-hostname "$hostname"
    fi
    if [ -z "$timezone" ] && [ -n "${TZ:-}" ]; then
        timezone="$TZ"
    fi
    if [ -n "$timezone" ]; then
        [[ "$timezone" =~ ^[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*$ &&
            "$timezone" != *".."* ]] ||
            die "Недопустим system.timezone в $DATA_DIR/config.yaml. Существующий файл не изменён; см. README."
        timedatectl set-timezone "$timezone"
    fi
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    log "Общее обновление пакетов не выполняется."
}

stage_2() {
    log "Этап 2/8: установка системных и build-зависимостей."
    bash "$SOURCE_ROOT/tools/retain-armbian-zram.sh"
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y --no-install-recommends \
        alsa-utils autoconf automake build-essential ca-certificates cmake \
        curl fail2ban gpiod git iw wpasupplicant libasound2-dev libedit-dev \
        libjansson-dev libncurses-dev libnewt-dev libsqlite3-dev libssl-dev \
        libtool libxml2-dev libxml2-utils libxslt1-dev \
        libsrtp2-dev pkg-config picocom \
        python3 python3-libgpiod python3-systemd python3-venv python3-yaml subversion uuid-dev \
        usbutils ufw util-linux-extra wget chrony
}

BUILD_SWAP=""
OWN_BUILD_SWAP=0
cleanup_build_swap() {
    if [ "$OWN_BUILD_SWAP" -eq 1 ] && [ -n "$BUILD_SWAP" ]; then
        swapoff "$BUILD_SWAP" || log "Предупреждение: не удалось отключить $BUILD_SWAP."
        zramctl --reset "$BUILD_SWAP" || log "Предупреждение: не удалось освободить $BUILD_SWAP."
    fi
}
trap cleanup_build_swap EXIT

ensure_build_swap() {
    if swapon --show=NAME --noheadings | grep -q '^/dev/zram'; then
        log "Уже активен zram-swap; он будет оставлен без изменений."
        return
    fi
    modprobe zram
    BUILD_SWAP="$(zramctl --find --size 1024M)"
    [ -b "$BUILD_SWAP" ] || die "zramctl не предоставил устройство swap."
    OWN_BUILD_SWAP=1
    mkswap "$BUILD_SWAP"
    swapon "$BUILD_SWAP"
    log "Для сборки включён временный zram-swap объёмом 1 ГБ."
}

stage_3() {
    log "Этап 3/8: подготовка временного zram-swap для сборки."
    ensure_build_swap
}

prepare_asterisk_source() {
    local archive="$BUILD_DIR/asterisk-${ASTERISK_VERSION}.tar.gz"
    local source="$BUILD_DIR/asterisk-${ASTERISK_VERSION}"
    if [ ! -d "$source" ]; then
        wget -O "$archive.part" "$ASTERISK_URL/asterisk-${ASTERISK_VERSION}.tar.gz"
        gzip -t "$archive.part"
        mv "$archive.part" "$archive"
        tar -xzf "$archive" -C "$BUILD_DIR"
    fi
    [ -x "$source/configure" ] || die "Исходники Asterisk повреждены или неполны: $source"
    ASTERISK_SOURCE="$source"
}

stage_4() {
    log "Этап 4/8: сборка Asterisk ${ASTERISK_VERSION}; на H2+ это может занять более часа."
    ensure_build_swap
    prepare_asterisk_source
    cd "$ASTERISK_SOURCE"
    if [ ! -f Makefile ] || [ ! -f makeopts ]; then
        log "Повторно выполняется configure Asterisk для генерации Makefile и menuselect."
        ./configure --with-pjproject-bundled --with-ssl --with-srtp --with-crypto
    fi
    [ -f Makefile ] || die "Asterisk configure не создал Makefile."
    make menuselect.makeopts
    menuselect/menuselect --disable-all \
        --enable chan_pjsip \
        --enable bridge_simple \
        --enable res_pjsip \
        --enable res_pjsip_session \
        --enable res_pjsip_authenticator_digest \
        --enable res_pjsip_caller_id \
        --enable res_pjsip_endpoint_identifier_user \
        --enable res_pjsip_nat \
        --enable res_pjsip_outbound_authenticator_digest \
        --enable res_pjsip_outbound_registration \
        --enable res_pjsip_registrar \
        --enable res_pjsip_sdp_rtp \
        --enable res_geolocation \
        --enable res_statsd \
        --enable res_rtp_asterisk \
        --enable res_timing_timerfd \
        --enable res_srtp \
        --enable res_crypto \
        --enable res_security_log \
        --enable codec_alaw \
        --enable codec_ulaw \
        --enable app_dial \
        --enable app_playback \
        --enable app_stack \
        --enable res_agi \
        --enable res_speech \
        --enable func_callerid \
        --enable func_channel \
        --enable func_devstate \
        --enable func_groupcount \
        --enable func_logic \
        --enable func_strings \
        --enable pbx_config \
        --enable res_musiconhold \
        --enable cdr_csv \
        menuselect.makeopts
    make -j2
    make install
    if ! id asterisk >/dev/null 2>&1; then
        if ! getent group asterisk >/dev/null; then
            groupadd --system asterisk
        fi
        useradd --system --home-dir /var/lib/asterisk --create-home \
            --gid asterisk --shell /usr/sbin/nologin asterisk
    fi
    install -d -o asterisk -g asterisk -m 750 \
        /var/lib/asterisk /var/log/asterisk /var/spool/asterisk /var/run/asterisk
    install -d -o asterisk -g asterisk -m 755 /var/lib/asterisk/documentation
    install -m 644 "$ASTERISK_SOURCE/doc/core-en_US.xml" \
        /var/lib/asterisk/documentation/core-en_US.xml
    log "Asterisk ${ASTERISK_VERSION} собран и установлен."
}

stage_5() {
    log "Этап 5/8: сборка chan_quectel, commit ${QUECTEL_COMMIT}."
    ensure_build_swap
    local source="$BUILD_DIR/asterisk-chan-quectel"
    local source_archive="$BUILD_DIR/asterisk-chan-quectel-${QUECTEL_COMMIT:0:12}-src"
    if [ ! -d "$source/.git" ]; then
        git clone "$QUECTEL_URL" "$source"
    fi
    git -C "$source" fetch --tags origin
    git -C "$source" checkout --detach "$QUECTEL_COMMIT"
    [ "$(git -C "$source" rev-parse HEAD)" = "$QUECTEL_COMMIT" ] ||
        die "Получен неожиданный commit chan_quectel."
    if [ ! -f "$source_archive/CMakeLists.txt" ]; then
        install -d -m 755 "$source_archive"
        git -C "$source" archive --format=tar "$QUECTEL_COMMIT" |
            tar -xf - -C "$source_archive"
    fi
    local asterisk_source="$BUILD_DIR/asterisk-${ASTERISK_VERSION}"
    [ -d "$asterisk_source/include" ] ||
        die "Не найдены заголовки собранного Asterisk в $asterisk_source/include."
    cmake -S "$source_archive" -B "$source_archive/build" \
        -DAST_HEADER_DIR="$asterisk_source/include" \
        -DASTERISK_VERSION_NUM=220000 \
        -DCMAKE_INSTALL_PREFIX=/usr
    cmake --build "$source_archive/build" --parallel 2
    cmake --install "$source_archive/build"
    install -m 755 "$source_archive/build/src/chan_quectel.so" \
        /usr/lib/asterisk/modules/chan_quectel.so
    log "chan_quectel установлен; проверка загрузки будет выполнена после настройки Asterisk."
}

find_modem_parent() {
    local node="$1"
    local resolved directory
    resolved="$(readlink -f "/sys/class/tty/$(basename "$node")/device")" || return 1
    directory="$resolved"
    while [ "$directory" != "/" ]; do
        if [ -r "$directory/idVendor" ] && [ -r "$directory/idProduct" ] &&
           [ "$(cat "$directory/idVendor")" = "2c7c" ] &&
           [ "$(cat "$directory/idProduct")" = "0125" ]; then
            basename "$directory"
            return 0
        fi
        directory="$(dirname "$directory")"
    done
    return 1
}

find_interface_parent() {
    local node="$1"
    local resolved directory
    resolved="$(readlink -f "/sys/class/tty/$(basename "$node")/device")" || return 1
    directory="$resolved"
    while [ "$directory" != "/" ]; do
        if [ -r "$directory/bInterfaceNumber" ]; then
            basename "$directory"
            return 0
        fi
        directory="$(dirname "$directory")"
    done
    return 1
}

query_at() {
    local node="$1" command="$2" timeout_seconds="${3:-3}"
    python3 - "$node" "$command" "$timeout_seconds" <<'PY'
import os
import select
import sys
import termios
import time

device, command, timeout_seconds = sys.argv[1:]
fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
try:
    settings = termios.tcgetattr(fd)
    settings[0] = settings[1] = settings[3] = 0
    settings[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    settings[4] = settings[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, settings)
    while select.select([fd], [], [], 0)[0]:
        try:
            os.read(fd, 4096)
        except BlockingIOError:
            break
    os.write(fd, (command + "\r").encode("ascii"))
    response = bytearray()
    deadline = time.monotonic() + float(timeout_seconds)
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if not ready:
            continue
        try:
            response.extend(os.read(fd, 4096))
        except BlockingIOError:
            continue
        if b"\r\nOK\r\n" in response or b"ERROR" in response:
            break
    sys.stdout.write(response.decode("utf-8", errors="replace"))
finally:
    os.close(fd)
PY
}

at_responds() {
    local node="$1"
    local response
    response="$(query_at "$node" AT 2)"
    [[ "$response" == *"OK"* ]]
}

discover_modems() {
    local -a modem_paths=()
    local node parent
    for node in /sys/bus/usb/devices/*; do
        if [ ! -r "$node/idVendor" ] || [ ! -r "$node/idProduct" ]; then
            continue
        fi
        if [ "$(cat "$node/idVendor")" = "2c7c" ] &&
           [ "$(cat "$node/idProduct")" = "0125" ]; then
            modem_paths+=("$(basename "$node")")
        fi
    done
    [ "${#modem_paths[@]}" -eq 2 ] ||
        die "Ожидалось ровно два Quectel EC25 (2c7c:0125), найдено: ${#modem_paths[@]}."
    if [ "${modem_paths[0]}" \> "${modem_paths[1]}" ]; then
        parent="${modem_paths[0]}"
        modem_paths[0]="${modem_paths[1]}"
        modem_paths[1]="$parent"
    fi
    printf '%s\n' "${modem_paths[@]}"
}

detect_at_port() {
    local wanted_path="$1"
    local node parent
    for node in /dev/ttyUSB*; do
        [ -c "$node" ] || continue
        parent="$(find_modem_parent "$node" 2>/dev/null || true)"
        [ "$parent" = "$wanted_path" ] || continue
        if at_responds "$node"; then
            printf '%s\n' "$node"
            return 0
        fi
    done
    return 1
}

write_udev_rules() {
    local path1="$1" path2="$2" at1="$3" at2="$4"
    local interface1 interface2
    interface1="$(find_interface_parent "$at1")" ||
        die "Не определён USB-интерфейс AT-порта $at1."
    interface2="$(find_interface_parent "$at2")" ||
        die "Не определён USB-интерфейс AT-порта $at2."
    cat > "$UDEV_RULE" <<EOF
# Создано install.sh для физических USB-путей модемов.
SUBSYSTEM=="tty", KERNEL=="ttyUSB*", KERNELS=="$interface1", SYMLINK+="gsm1-at"
SUBSYSTEM=="tty", KERNEL=="ttyUSB*", KERNELS=="$interface2", SYMLINK+="gsm2-at"
SUBSYSTEM=="tty", KERNEL=="ttyUSB*", KERNELS=="${interface1%:*}:1.1", SYMLINK+="gsm1-voice"
SUBSYSTEM=="tty", KERNEL=="ttyUSB*", KERNELS=="${interface2%:*}:1.1", SYMLINK+="gsm2-voice"
SUBSYSTEM=="sound", KERNEL=="card*", KERNELS=="$path1", ATTR{id}="gsm1"
SUBSYSTEM=="sound", KERNEL=="controlC*", KERNELS=="$path1", SYMLINK+="gsm1-audio"
SUBSYSTEM=="sound", KERNEL=="card*", KERNELS=="$path2", ATTR{id}="gsm2"
SUBSYSTEM=="sound", KERNEL=="controlC*", KERNELS=="$path2", SYMLINK+="gsm2-audio"
EOF
    chmod 644 "$UDEV_RULE"
    udevadm control --reload-rules
    udevadm trigger --subsystem-match=tty
    udevadm trigger --subsystem-match=sound
    udevadm settle --timeout=10
    log "Созданы udev-правила: $UDEV_RULE."
}

save_usb_paths() {
    local path1="$1" path2="$2"
    /usr/bin/python3 - "$DATA_DIR/hardware.yaml" "$path1" "$path2" <<'PY'
import os
import sys
import tempfile
import yaml

path, modem1, modem2 = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    hardware = yaml.safe_load(stream)
if not isinstance(hardware, dict) or set(hardware) != {"schema_version", "modems", "watchdog"}:
    raise SystemExit("hardware.yaml имеет неизвестную структуру; файл не изменён.")
hardware["modems"]["modem1"]["usb_path"] = modem1
hardware["modems"]["modem2"]["usb_path"] = modem2
directory = os.path.dirname(path)
fd, temporary = tempfile.mkstemp(prefix=".hardware-", dir=directory, text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        yaml.safe_dump(hardware, stream, allow_unicode=True, sort_keys=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)
except BaseException:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    raise
PY
}

stage_6() {
    log "Этап 6/8: обнаружение модемов, стабильные udev-пути и ALSA-имена."
    local -a modem_paths=()
    mapfile -t modem_paths < <(discover_modems)
    [ "${#modem_paths[@]}" -eq 2 ] || die "Не удалось получить USB-пути обоих модемов."
    log "Топологически первый модем: ${modem_paths[0]} (будет modem1)."
    log "Топологически второй модем: ${modem_paths[1]} (будет modem2)."
    local at1 at2
    at1="$(detect_at_port "${modem_paths[0]}")" ||
        die "На ${modem_paths[0]} не найден отвечающий AT-порт."
    at2="$(detect_at_port "${modem_paths[1]}")" ||
        die "На ${modem_paths[1]} не найден отвечающий AT-порт."
    log "AT modem1: $at1; AT modem2: $at2."
    save_usb_paths "${modem_paths[0]}" "${modem_paths[1]}"
    write_udev_rules "${modem_paths[0]}" "${modem_paths[1]}" "$at1" "$at2"
    if [ ! -e /dev/gsm1-at ] || [ ! -e /dev/gsm2-at ]; then
        die "udev не создал /dev/gsm1-at и /dev/gsm2-at."
    fi
}

stage_7() {
    log "Этап 7/8: опрос AT-команд и опциональная настройка модемов."
    if [ ! -e /dev/gsm1-at ] || [ ! -e /dev/gsm2-at ]; then
        die "Нет стабильных AT-ссылок; выполните этап 6 перед этапом 7."
    fi
    systemctl is-active --quiet asterisk &&
        die "Asterisk запущен; остановите звонки и сервис до доступа к AT-портам."
    install -m 755 "$SOURCE_ROOT/tools/gsmgw-modem-setup.sh" /usr/local/sbin/gsmgw-modem-setup
    local -a setup_args=()
    [ "$ENABLE_UAC" -eq 1 ] && setup_args+=(--enable-uac)
    /usr/local/sbin/gsmgw-modem-setup "${setup_args[@]}" ||
        die "Настройка модемов завершилась ошибкой; исправьте её и повторите установку с этапа 7."
}

install_application() {
    id asterisk >/dev/null 2>&1 || die "Не найден пользователь asterisk; выполните этап 4."
    install -d -m 755 /opt/gsmgw
    tar -C "$SOURCE_ROOT" --exclude='__pycache__' --exclude='*.pyc' \
        -cf - gsmgw templates systemd tools requirements.txt install.sh | tar -C /opt/gsmgw -xf -
    chown -R root:root /opt/gsmgw/gsmgw /opt/gsmgw/templates /opt/gsmgw/systemd /opt/gsmgw/tools
    chown root:root /opt/gsmgw/requirements.txt /opt/gsmgw/install.sh
    if [ ! -e /opt/gsmgw/venv ]; then
        python3 -m venv /opt/gsmgw/venv
    fi
    [ -x /opt/gsmgw/venv/bin/python ] ||
        die "Повреждено виртуальное окружение /opt/gsmgw/venv."
    /opt/gsmgw/venv/bin/python -m pip install -r /opt/gsmgw/requirements.txt
}

prepare_application_data() {
    local secrets="$DATA_DIR/secrets" tls_name admin_output
    GSMGW_DATA_DIR="$DATA_DIR" /bin/bash "$SOURCE_ROOT/tools/repair-data-permissions.sh"
    install -d -o asterisk -g asterisk -m 700 "$secrets"
    install -d -o asterisk -g asterisk -m 750 "$DATA_DIR/cdr" "$DATA_DIR/logs"
    runuser -u asterisk -- test -w "$DATA_DIR" ||
        die "Каталог конфигурации недоступен для записи пользователю asterisk: $DATA_DIR"
    runuser -u asterisk -- test -w "$secrets" ||
        die "Каталог секретов недоступен пользователю asterisk: $secrets"
    admin_output="$(
        cd /opt/gsmgw
        export GSMGW_SECRETS="$secrets"
        runuser -u asterisk -- /opt/gsmgw/venv/bin/python -m gsmgw.web init-admin-default
    )" || die "Не удалось создать или проверить пароль администратора."
    read_admin_init_output "$admin_output"
    if [ ! -e "$secrets/server.crt" ] || [ ! -e "$secrets/server.key" ]; then
        tls_name="$(detect_ethernet_ipv4)" ||
            die "Не удалось определить локальный IPv4-адрес Ethernet для SIP-сертификата."
        log "Для SIP-сертификата выбран локальный Ethernet-адрес $tls_name."
        sh "$SOURCE_ROOT/tools/generate-tls.sh" "$tls_name"
    fi
    runuser -u asterisk -- test -r "$secrets/server.crt" ||
        die "Сертификат недоступен пользователю asterisk."
    runuser -u asterisk -- test -r "$secrets/server.key" ||
        die "Ключ сертификата недоступен пользователю asterisk."
}

is_ethernet_interface() {
    local interface="$1" net_root="${GSMGW_SYS_NET_DIR:-/sys/class/net}"
    [ -r "$net_root/$interface/type" ] &&
        [ "$(cat "$net_root/$interface/type")" = "1" ] &&
        [ ! -e "$net_root/$interface/wireless" ] &&
        [ ! -e "$net_root/$interface/phy80211" ]
}

ethernet_interface_ipv4() {
    local interface="$1" address
    is_ethernet_interface "$interface" || return 1
    address="$(
        ip -4 -o addr show dev "$interface" scope global 2>/dev/null |
            awk 'match($4, /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+\//) {
                    sub(/\/.*/, "", $4); print $4; exit
                }'
    )"
    [ -n "$address" ] || return 1
    printf '%s\n' "$address"
}

detect_ethernet_ipv4() {
    local interface address net_root="${GSMGW_SYS_NET_DIR:-/sys/class/net}"
    while read -r interface; do
        [ -n "$interface" ] || continue
        address="$(ethernet_interface_ipv4 "$interface")" || continue
        printf '%s\n' "$address"
        return 0
    done < <(
        ip -4 route show default 2>/dev/null |
            awk '{
                for (i = 1; i <= NF; i++) {
                    if ($i == "dev") {
                        print $(i + 1)
                        break
                    }
                }
            }'
    )
    for interface_path in "$net_root"/*; do
        [ -e "$interface_path/type" ] || continue
        interface="${interface_path##*/}"
        address="$(ethernet_interface_ipv4 "$interface")" || continue
        printf '%s\n' "$address"
        return 0
    done
    return 1
}

install_services() {
    local client="${SSH_CONNECTION:-}" terminal
    client="${client%% *}"
    local -a security_args
    if [ -n "$client" ]; then
        security_args=(--ssh-client "$client")
    elif [ -n "${SSH_TTY:-}" ]; then
        die "Неизвестен SSH-клиент. Запустите sudo с сохранением SSH_CONNECTION или устанавливайте из root-консоли."
    else
        terminal="$(tty 2>/dev/null || true)"
        [[ "$terminal" =~ ^/dev/(tty[0-9]+|ttyS[0-9]+|ttyAMA[0-9]+|console)$ ]] ||
            die "Не удалось подтвердить локальную консоль. При установке по SSH сохраните SSH_CONNECTION через sudo."
        security_args=(--console)
    fi
    systemctl is-active --quiet systemd-networkd ||
        die "Для управления сетью требуется работающий systemd-networkd."
    bash "$SOURCE_ROOT/tools/install-storage.sh"
    bash "$SOURCE_ROOT/tools/install-security.sh" "${security_args[@]}"
    bash "$SOURCE_ROOT/tools/install-network-support.sh"
    bash "$SOURCE_ROOT/tools/install-update.sh"
    install -m 644 "$SOURCE_ROOT/systemd/gsmgw-configgen.service" /etc/systemd/system/
    install -m 644 "$SOURCE_ROOT/systemd/asterisk.service" /etc/systemd/system/
    install -m 644 "$SOURCE_ROOT/systemd/gsmgw-web.service" /etc/systemd/system/
    systemctl daemon-reload
    bash "$SOURCE_ROOT/tools/install-watchdog.sh"
    systemctl enable asterisk.service gsmgw-web.service
    systemctl start gsmgw-configgen.service
    systemctl restart asterisk.service
    systemctl restart gsmgw-web.service
    systemctl start gsmgw-flush.timer gsmgw-flush-on-shutdown.service
}

verify_services() {
    local attempt ready=0
    for attempt in $(seq 1 60); do
        if systemctl is-active --quiet gsmgw-watchdog.service &&
           systemctl is-active --quiet asterisk.service &&
           systemctl is-active --quiet gsmgw-web.service &&
           /usr/sbin/asterisk -C /run/gsmgw/asterisk/asterisk.conf -rx 'core show uptime' >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 1
    done
    [ "$ready" -eq 1 ] || die "Службы не готовы; проверьте systemctl status и journalctl."
    (
        cd /opt/gsmgw
        /opt/gsmgw/venv/bin/python - <<'PY'
import subprocess
import time
import urllib.error
import urllib.request
from gsmgw.core.config import load_config
from gsmgw.health import _module, _tls

config = load_config("/data/gsmgw/config.yaml")
web = config["system"]["web"]
host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(web["host"], web["host"])
if ":" in host:
    host = f"[{host}]"
url = f"http://{host}:{web['port']}/login"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
deadline = time.monotonic() + 60
while True:
    try:
        for name in ("chan_quectel.so", "res_pjsip.so", "res_pjsip_nat.so", "res_pjsip_caller_id.so", "chan_pjsip.so"):
            if _module(name)["status"] != "ok":
                raise RuntimeError(f"Модуль {name} не загружен.")
        if _tls(config["sip"]["tls_port"])["status"] != "ok":
            raise RuntimeError("TLS-транспорт Asterisk не слушает настроенный порт.")
        with opener.open(url, timeout=5) as response:
            if response.status != 200:
                raise RuntimeError("Веб-интерфейс не ответил успешно.")
        break
    except (OSError, RuntimeError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        if time.monotonic() >= deadline:
            raise SystemExit(f"Проверка служб не пройдена: {exc}") from exc
        time.sleep(2)
PY
    )
}

stage_8() {
    log "Этап 8/8: приложение, секреты, службы и проверка запуска."
    if systemctl is-active --quiet gsmgw-update.service ||
       [ -e "$DATA_DIR/update/pending.json" ]; then
        die "Сначала дождитесь завершения обновления и подтвердите или откатите его."
    fi
    if systemctl is-active --quiet asterisk.service; then
        log "Asterisk работает; переход на штатный watchdog перезапустит питание модемов и прервёт звонки."
    fi
    install_application
    prepare_application_data
    install_services
    verify_services
    log "Веб-интерфейс и пароль администратора проверены."
    log "Для RAM-хранения журналов требуется перезагрузка; сначала завершите звонки."
}

cleanup_build_artifacts() {
    local -a paths=(
        "$BUILD_DIR/asterisk-${ASTERISK_VERSION}"
        "$BUILD_DIR/asterisk-${ASTERISK_VERSION}.tar.gz"
        "$BUILD_DIR/asterisk-chan-quectel"
        "$BUILD_DIR/asterisk-chan-quectel-${QUECTEL_COMMIT:0:12}-src"
    )
    local path

    log "Очистка исходников и кеша сборки."
    for path in "${paths[@]}"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            rm -rf -- "$path"
            log "Удалено: $path"
        fi
    done

    apt-get clean
    apt-get autoclean
    log "Кеш пакетов APT очищен."
}

run_stage() {
    local number="$1" function="$2"
    if [ "$number" -ge "$FROM_STAGE" ]; then
        "$function"
    else
        log "Этап $number/8 пропущен по --from $FROM_STAGE."
    fi
}

main() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "Запустите установщик от root (sudo ./install.sh)." >&2
        exit 1
    fi
    exec > >(tee -a "$LOG_FILE") 2>&1
    require_root_and_platform
    source_root
    prepare_data
    check_watchdog_for_install
    log "Установщик запускает этапы с $FROM_STAGE; лог: $LOG_FILE."
    run_stage 1 stage_1
    run_stage 2 stage_2
    run_stage 3 stage_3
    run_stage 4 stage_4
    run_stage 5 stage_5
    run_stage 6 stage_6
    run_stage 7 stage_7
    run_stage 8 stage_8
    if [ "$FROM_STAGE" -le 7 ]; then
        cleanup_build_artifacts
    fi
    print_completion_summary
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main
fi
