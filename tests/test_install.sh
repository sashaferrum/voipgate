#!/usr/bin/env bash
set -Eeuo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
source "$root/install.sh"

tmp="$(mktemp -d)"
trap 'rm -f -- "$tmp/order" "$tmp/module-installed" "$tmp/config.yaml" "$tmp/error" "$tmp/build/asterisk-test/Makefile" "$tmp/build/asterisk-test/makeopts" "$tmp/build/asterisk-test/menuselect/menuselect" "$tmp/build/asterisk-chan-quectel-abcdefabcdef-src/CMakeLists.txt" "$tmp/build/asterisk-chan-quectel-abcdefabcdef-src/build/src/chan_quectel.so"; rmdir "$tmp/build/asterisk-test/menuselect" "$tmp/build/asterisk-chan-quectel-abcdefabcdef-src/build/src" "$tmp/build/asterisk-chan-quectel-abcdefabcdef-src/build" "$tmp/build/asterisk-chan-quectel-abcdefabcdef-src" "$tmp/build/asterisk-chan-quectel/.git" "$tmp/build/asterisk-chan-quectel" "$tmp/build/asterisk-test/include" "$tmp/build/asterisk-test" "$tmp/build" "$tmp" 2>/dev/null || true' EXIT

log() { :; }
(
    DATA_DIR="$tmp"
    log() { echo "$*"; }
    hostname() { echo VOIG; }
    hostnamectl() { :; }
    timedatectl() { :; }
    apt-get() { :; }
    cp "$root/config.yaml" "$DATA_DIR/config.yaml"
    stage_1
    for config in '' 'null' 'system:' 'system: []' 'system: {hostname: null}' 'system: ['; do
        printf '%s\n' "$config" > "$DATA_DIR/config.yaml"
        if (stage_1) >"$tmp/error" 2>&1; then
            echo "Повреждённая конфигурация принята: $config" >&2
            exit 1
        fi
        if grep -q 'Traceback' "$tmp/error" || ! grep -q 'config.yaml' "$tmp/error"; then
            echo "Ошибка конфигурации не объяснена пользователю: $config" >&2
            exit 1
        fi
        [ "$(cat "$DATA_DIR/config.yaml")" = "$config" ] || {
            echo "Повреждённая конфигурация изменена." >&2
            exit 1
        }
    done
)
read_admin_init_output $'Одноразовый пароль администратора: test-one-time-password\nСохраните его и смените после первого входа.'
[ "$ONE_TIME_ADMIN_PASSWORD" = "test-one-time-password" ] || {
    echo "Одноразовый пароль не извлечён из ответа инициализации." >&2
    exit 1
}
read_admin_init_output "Существующий пароль администратора сохранён."
[ -z "$ONE_TIME_ADMIN_PASSWORD" ] || {
    echo "Повторная установка ошибочно вернула новый пароль." >&2
    exit 1
}
ONE_TIME_ADMIN_PASSWORD="test-one-time-password"
summary="$(print_completion_summary)"
[ "${summary##*$'\n'}" = "Одноразовый пароль администратора: test-one-time-password" ] || {
    echo "Одноразовый пароль не выведен последней строкой сводки." >&2
    exit 1
}
GSMGW_SYS_NET_DIR="$tmp/sys-class-net"
export GSMGW_SYS_NET_DIR
mkdir -p "$GSMGW_SYS_NET_DIR/lo" \
    "$GSMGW_SYS_NET_DIR/end0/wireless" \
    "$GSMGW_SYS_NET_DIR/lan9" \
    "$GSMGW_SYS_NET_DIR/lan-other"
printf '772\n' > "$GSMGW_SYS_NET_DIR/lo/type"
printf '1\n' > "$GSMGW_SYS_NET_DIR/end0/type"
printf '1\n' > "$GSMGW_SYS_NET_DIR/lan9/type"
printf '1\n' > "$GSMGW_SYS_NET_DIR/lan-other/type"
ip() {
    if [ "$1 $2 $3" = "-4 route show" ]; then
        echo "default via 192.0.2.1 dev lan9 proto dhcp"
    elif [ "$1 $2 $3 $4 $5" = "-4 -o addr show dev" ]; then
        case "$6" in
            lan9) echo "2: lan9 inet 192.0.2.20/24 brd 192.0.2.255 scope global dynamic lan9" ;;
            lan-other) echo "3: lan-other inet 192.0.2.21/24 brd 192.0.2.255 scope global lan-other" ;;
        esac
    fi
}
[ "$(detect_ethernet_ipv4)" = "192.0.2.20" ] || {
    echo "Ethernet default-route не выбран для сертификата." >&2
    exit 1
}
ip() {
    if [ "$1 $2 $3" = "-4 route show" ]; then
        return 0
    elif [ "$1 $2 $3 $4 $5" = "-4 -o addr show dev" ]; then
        case "$6" in
            end0) echo "2: end0 inet 192.0.2.19/24 brd 192.0.2.255 scope global end0" ;;
            lan-other) echo "3: lan-other inet 192.0.2.21/24 brd 192.0.2.255 scope global lan-other" ;;
        esac
    fi
}
[ "$(detect_ethernet_ipv4)" = "192.0.2.21" ] || {
    echo "Ethernet без имени, привязанного к default route, не определён." >&2
    exit 1
}
unset -f ip
rm -f -- "$GSMGW_SYS_NET_DIR/lo/type" \
    "$GSMGW_SYS_NET_DIR/end0/type" \
    "$GSMGW_SYS_NET_DIR/lan9/type" \
    "$GSMGW_SYS_NET_DIR/lan-other/type"
rmdir "$GSMGW_SYS_NET_DIR/end0/wireless" \
    "$GSMGW_SYS_NET_DIR/lo" "$GSMGW_SYS_NET_DIR/end0" \
    "$GSMGW_SYS_NET_DIR/lan9" "$GSMGW_SYS_NET_DIR/lan-other" \
    "$GSMGW_SYS_NET_DIR"
unset GSMGW_SYS_NET_DIR
(
    ASTERISK_SOURCE="$tmp/build/asterisk-test"
    mkdir -p "$ASTERISK_SOURCE/menuselect"
    touch "$ASTERISK_SOURCE/Makefile" "$ASTERISK_SOURCE/makeopts"
    cat > "$ASTERISK_SOURCE/menuselect/menuselect" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$GSMGW_TEST_ORDER"
EOF
    chmod +x "$ASTERISK_SOURCE/menuselect/menuselect"
    export GSMGW_TEST_ORDER="$tmp/order"
    ensure_build_swap() { :; }
    prepare_asterisk_source() { :; }
    make() { :; }
    id() { return 0; }
    install() { :; }
    stage_4
    for required_module in \
        res_pjsip_caller_id \
        res_pjsip_nat \
        res_pjsip_outbound_authenticator_digest \
        res_pjsip_outbound_registration \
        func_devstate \
        func_groupcount; do
        awk -v module="$required_module" \
            '$0 == module && previous == "--enable" { found = 1 }
             { previous = $0 } END { exit !found }' "$tmp/order" || {
            echo "Обязательный модуль $required_module не включён в сборку Asterisk." >&2
            exit 1
        }
    done
)
rm -f -- "$tmp/order"
(
    BUILD_DIR="$tmp/build"
    ASTERISK_VERSION=test
    QUECTEL_COMMIT=abcdefabcdef1234567890
    source_archive="$BUILD_DIR/asterisk-chan-quectel-abcdefabcdef-src"
    mkdir -p "$BUILD_DIR/asterisk-chan-quectel/.git" \
        "$BUILD_DIR/asterisk-test/include" "$source_archive/build/src"
    touch "$source_archive/CMakeLists.txt" "$source_archive/build/src/chan_quectel.so"
    ensure_build_swap() { :; }
    git() {
        if [ "$3" = rev-parse ]; then
            echo "$QUECTEL_COMMIT"
        fi
    }
    cmake() { :; }
    install() {
        [ "$1" = -m ] && [ "$2" = 755 ] &&
            [ "$3" = "$source_archive/build/src/chan_quectel.so" ] &&
            [ "$4" = /usr/lib/asterisk/modules/chan_quectel.so ] &&
            [ -f "$3" ] || return 1
        touch "$tmp/module-installed"
    }
    stage_5
    [ -f "$tmp/module-installed" ]
)

(
    SOURCE_ROOT="$tmp"
    systemctl() { return 0; }
    install() { :; }
    bash() {
        if [ "$1" = "$SOURCE_ROOT/tools/install-security.sh" ]; then
            printf '%s\n' "${@:2}" > "$tmp/order"
        fi
    }
    tty() { echo /dev/tty1; }
    unset SSH_CONNECTION SSH_TTY
    install_services
    [ "$(cat "$tmp/order")" = "--console" ]
    SSH_CONNECTION="192.0.2.1 1234 192.0.2.2 22"
    install_services
    [ "$(cat "$tmp/order")" = "$(printf '%s\n' --ssh-client 192.0.2.1)" ]
    unset SSH_CONNECTION
    tty() { echo /dev/pts/0; }
    if (install_services) >/dev/null 2>&1; then
        echo "Неизвестный терминал принят за локальную консоль." >&2
        exit 1
    fi
    SSH_TTY=/dev/pts/0
    tty() { echo /dev/tty1; }
    if (install_services) >/dev/null 2>&1; then
        echo "SSH без адреса клиента принят за локальную консоль." >&2
        exit 1
    fi
)
rm -f -- "$tmp/order"

systemctl() { return 1; }
install_application() { echo application >> "$tmp/order"; }
prepare_application_data() { echo data >> "$tmp/order"; }
install_services() { echo services >> "$tmp/order"; }
verify_services() { echo verify >> "$tmp/order"; }

stage_8
expected="$(printf 'application\ndata\nservices\nverify')"
[ "$(cat "$tmp/order")" = "$expected" ] || {
    echo "Неверный порядок установки служб." >&2
    exit 1
}

rm -f -- "$tmp/order"
systemctl() {
    if [ "${3:-}" = gsmgw-update.service ]; then
        return 1
    fi
    return 0
}
stage_8
[ "$(cat "$tmp/order")" = "$expected" ] || {
    echo "При запущенном Asterisk этап установки не завершён." >&2
    exit 1
}

rm -f -- "$tmp/order"
systemctl() { return 0; }
if (stage_8) >/dev/null 2>&1; then
    echo "Установка разрешена во время обновления." >&2
    exit 1
fi
[ ! -e "$tmp/order" ] || {
    echo "Приложение изменено во время обновления." >&2
    exit 1
}

rm -f -- "$tmp/order"
if bash -c '
    file="$1"
    order="$2"
    set --
    source "$file"
    log() { :; }
    systemctl() { return 1; }
    install_application() { echo application >> "$order"; }
    prepare_application_data() { return 1; }
    install_services() { echo services >> "$order"; }
    stage_8
' bash "$root/install.sh" "$tmp/order" >/dev/null 2>&1; then
    echo "Ошибка подготовки данных не остановила установку." >&2
    exit 1
fi
[ "$(cat "$tmp/order")" = "application" ] || {
    echo "Службы запущены после ошибки подготовки данных." >&2
    exit 1
}

systemctl() {
    case "$1" in
        is-active) return 0 ;;
        show) echo 'ExecStart=/usr/bin/python3 -m gsmgw.watchdog' ;;
    esac
}
FROM_STAGE=1
if (check_watchdog_for_install) >/dev/null 2>&1; then
    echo "Длительная сборка разрешена со штатным watchdog." >&2
    exit 1
fi
FROM_STAGE=8
check_watchdog_for_install

echo "Проверки install.sh пройдены."
