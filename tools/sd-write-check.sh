#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
    cat <<'EOF'
Измерение записи на SD-карту по /proc/diskstats.

Использование: sd-write-check.sh [--device ИМЯ] [--seconds N] [--max-bytes N]
  --device ИМЯ    имя диска в /sys/block, по умолчанию mmcblk0
  --seconds N     длительность измерения, по умолчанию 3600 секунд
  --max-bytes N   вернуть ошибку, если записано больше N байт
  --help          показать справку

Во время часовой проверки выполните несколько вызовов. Результат включает
записи всех разделов выбранного диска и не определяет их источник.
EOF
}

device=mmcblk0
seconds=3600
max_bytes=
has_max_bytes=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --device|--seconds|--max-bytes)
            if [ "$#" -lt 2 ]; then
                echo "Для $1 требуется значение." >&2
                exit 2
            fi
            case "$1" in
                --device) device=$2 ;;
                --seconds) seconds=$2 ;;
                --max-bytes) max_bytes=$2; has_max_bytes=1 ;;
            esac
            shift 2
            ;;
        --help|-h) usage; exit 0 ;;
        *) echo "Неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done

if [[ ! "$device" =~ ^[a-zA-Z0-9._-]+$ ]] || [ ! -d "/sys/block/$device" ]; then
    echo "Диск /sys/block/$device не найден или имя недопустимо." >&2
    exit 2
fi
if [[ ! "$seconds" =~ ^[0-9]{1,5}$ ]] || (( 10#$seconds < 1 || 10#$seconds > 86400 )); then
    echo "Длительность должна составлять от 1 до 86400 секунд." >&2
    exit 2
fi
if [ "$has_max_bytes" -eq 1 ] && [[ ! "$max_bytes" =~ ^[0-9]{1,12}$ ]]; then
    echo "Предел должен быть целым числом байт от 0 до 999999999999." >&2
    exit 2
fi
seconds=$((10#$seconds))

read_written_sectors() {
    awk -v device="$device" '
        $3 == device { print $10; found = 1; exit }
        END { if (!found) exit 1 }
    ' /proc/diskstats
}

if ! before=$(read_written_sectors) || [[ ! "$before" =~ ^[0-9]+$ ]]; then
    echo "Не удалось прочитать счётчик записи для $device." >&2
    exit 1
fi
echo "Измерение записи на $device: $seconds с. Выполните проверочные вызовы."
sleep "$seconds"
if ! after=$(read_written_sectors) || [[ ! "$after" =~ ^[0-9]+$ ]]; then
    echo "Не удалось повторно прочитать счётчик записи для $device." >&2
    exit 1
fi
if (( after < before )); then
    echo "Счётчик диска уменьшился; результат недействителен." >&2
    exit 1
fi
written_bytes=$(( (after - before) * 512 ))
printf 'Записано: %s байт (%s секторов по 512 байт).\n' \
    "$written_bytes" "$((after - before))"
if [ "$has_max_bytes" -eq 1 ] && (( written_bytes > 10#$max_bytes )); then
    echo "Превышен заданный предел: $max_bytes байт." >&2
    exit 1
fi
