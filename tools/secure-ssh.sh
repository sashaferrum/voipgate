#!/usr/bin/env bash
set -Eeuo pipefail

if [ "$#" -ne 2 ] || [ "$1" != "--confirmed-key-login" ]; then
    echo "Сначала проверьте отдельный SSH-вход по ключу, не закрывая текущую сессию." >&2
    echo "Затем: sudo bash tools/secure-ssh.sh --confirmed-key-login ИМЯ_ПОЛЬЗОВАТЕЛЯ" >&2
    exit 2
fi
[ "$(id -u)" -eq 0 ] || { echo "Требуются права root." >&2; exit 1; }
user="$2"
[[ "$user" =~ ^[a-z_][a-z0-9_-]*\$?$ ]] ||
    { echo "Недопустимое имя пользователя." >&2; exit 1; }
entry="$(getent passwd "$user")" || { echo "Пользователь не найден." >&2; exit 1; }
uid="$(cut -d: -f3 <<<"$entry")"
home="$(cut -d: -f6 <<<"$entry")"
keyfile="$home/.ssh/authorized_keys"
if [ ! -f "$keyfile" ] || [ ! -s "$keyfile" ] ||
   ! ssh-keygen -l -f "$keyfile" >/dev/null; then
    echo "Рабочий authorized_keys не найден; парольный вход сохранён." >&2
    exit 1
fi
for path in "$home" "$home/.ssh" "$keyfile"; do
    owner="$(stat -c %u "$path")"
    if { [ "$owner" != 0 ] && [ "$owner" != "$uid" ]; } ||
       [ -n "$(find "$path" -maxdepth 0 -perm /022 -print)" ]; then
        echo "Небезопасные владелец или права $path; парольный вход сохранён." >&2
        exit 1
    fi
done
effective="$(sshd -T -C "user=$user,host=localhost,addr=127.0.0.1")"
if ! grep -qx 'pubkeyauthentication yes' <<<"$effective" ||
   ! grep -Eq '^authorizedkeysfile (.* )?\.ssh/authorized_keys( |$)' <<<"$effective"; then
    echo "sshd не использует проверенный authorized_keys; парольный вход сохранён." >&2
    exit 1
fi
grep -qx 'authenticationmethods any' <<<"$effective" ||
    grep -qx 'authenticationmethods publickey' <<<"$effective" ||
    { echo "AuthenticationMethods требует ручной проверки." >&2; exit 1; }

target=/etc/ssh/sshd_config.d/00-gsmgw-key-only.conf
if [ -e "$target" ] && ! grep -Eq '^# Managed by gsmgw\.[[:space:]]*$' "$target"; then
    echo "Файл $target занят сторонней конфигурацией." >&2
    exit 1
fi
backup="$(mktemp /run/gsmgw-sshd.XXXXXX)"
had_target=0
if [ -e "$target" ]; then
    cp -p "$target" "$backup"
    had_target=1
fi
rollback() {
    if [ "$had_target" -eq 1 ]; then
        cp -p "$backup" "$target"
    else
        rm -f -- "$target"
    fi
    rm -f -- "$backup"
}
install -d -m 755 /etc/ssh/sshd_config.d
cat > "$target" <<'EOF'
# Managed by gsmgw.
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
EOF
chmod 644 "$target"
if ! sshd -t ||
   ! effective="$(sshd -T -C "user=$user,host=localhost,addr=127.0.0.1")" ||
   ! general="$(sshd -T)" ||
   ! grep -qx 'passwordauthentication no' <<<"$effective" ||
   ! grep -qx 'kbdinteractiveauthentication no' <<<"$effective" ||
   ! grep -qx 'pubkeyauthentication yes' <<<"$effective" ||
   ! grep -qx 'passwordauthentication no' <<<"$general" ||
   ! grep -qx 'kbdinteractiveauthentication no' <<<"$general"; then
    rollback
    echo "Проверка sshd не пройдена; конфигурация восстановлена." >&2
    exit 1
fi
if ! systemctl reload ssh.service; then
    rollback
    systemctl reload ssh.service || echo "Не удалось повторно загрузить sshd." >&2
    exit 1
fi
rm -f -- "$backup"
echo "Парольный SSH отключён. Проверьте новый вход по ключу до закрытия старой сессии."
