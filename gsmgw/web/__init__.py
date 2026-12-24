"""Flask-приложение GSM-VoIP шлюза."""

from __future__ import annotations

import base64
import heapq
import io
import json
import os
import re
import secrets
import string
import subprocess
import sys
import tarfile
import tempfile
import time
from zoneinfo import available_timezones
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import qrcode
import qrcode.image.svg
import yaml
from flask import (
    Blueprint,
    Flask,
    abort,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from gsmgw.core.config import ConfigError, validate_config, validate_hardware
from gsmgw.core.routing import NumberRoutingError, normalize_number
from gsmgw.network import validate_wifi_password
from gsmgw.web.services import Gateway, GatewayError, cdr_summary


_MODEMS = ("modem1", "modem2")
_VIRTUAL_NUMBERS = ("virtual1", "virtual2")
_PASSWORD_ALPHABET = string.ascii_letters + string.digits + "_-"
_BACKUP_SECRET_FILES = {
    "sip-passwords.yaml",
    "trunk-passwords.yaml",
    "server.crt",
    "server.key",
    "ca.crt",
    "ca.key",
    "ami-password",
    "wifi.psk",
    "admin.json",
    "web-session.key",
}
_SAFE_AT_COMMANDS = {
    "AT",
    "ATI",
    "AT+CSQ",
    "AT+CPIN?",
    "AT+CREG?",
    "AT+CEREG?",
    'AT+QENG="servingcell"',
    "AT+QNWINFO",
}


def _virtual_number_defaults() -> dict[str, dict[str, Any]]:
    return {
        name: {
            "enabled": False,
            "connection": "registration",
            "server": None,
            "port": 5060,
            "transport": "udp",
            "username": None,
            "auth_username": None,
            "from_user": None,
            "from_domain": None,
            "number": None,
            "caller_id_header": "from",
            "number_format": "e164",
            "outbound_proxy": None,
            "source_addresses": [],
            "codecs": ["alaw", "g729"],
            "dtmf_mode": "rfc4733",
            "registration_expiration": 300,
            "qualify_frequency": 60,
            "incoming_subscribers": [],
        }
        for name in _VIRTUAL_NUMBERS
    }


def _paths(test_config: dict[str, Any] | None = None) -> dict[str, Path]:
    values = {
        "CONFIG_PATH": Path(os.environ.get("GSMGW_CONFIG", "/data/gsmgw/config.yaml")),
        "HARDWARE_PATH": Path(
            os.environ.get("GSMGW_HARDWARE", "/data/gsmgw/hardware.yaml")
        ),
        "SECRETS_DIR": Path(
            os.environ.get("GSMGW_SECRETS", "/data/gsmgw/secrets")
        ),
        "RUNTIME_DIR": Path(os.environ.get("GSMGW_RUNTIME", "/run/gsmgw")),
        "ASTERISK_CONF": Path(
            os.environ.get(
                "GSMGW_ASTERISK_CONF", "/run/gsmgw/asterisk/asterisk.conf"
            )
        ),
        "WATCHDOG_SOCKET": Path(
            os.environ.get("GSMGW_WATCHDOG_SOCKET", "/run/gsmgw/modem.sock")
        ),
        "CDR_DIR": Path(os.environ.get("GSMGW_CDR_DIR", "/data/gsmgw/cdr")),
        "LOGS_DIR": Path(os.environ.get("GSMGW_LOGS_DIR", "/run/gsmgw/logs")),
    }
    if test_config:
        for key in values:
            if key in test_config:
                values[key] = Path(test_config[key])
    return values


def _admin_path(secrets_dir: Path) -> Path:
    return secrets_dir / "admin.json"


def _session_key_path(secrets_dir: Path) -> Path:
    return secrets_dir / "web-session.key"


def initialize_admin(secrets_dir: Path, password: str) -> None:
    if len(password) < 14:
        raise ValueError("Пароль администратора должен содержать не менее 14 символов.")
    secrets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(secrets_dir, 0o700)
    _write_secret(
        _admin_path(secrets_dir),
        json.dumps(
            {
                "password_hash": generate_password_hash(
                    password, method="scrypt:16384:8:1"
                )
            },
            ensure_ascii=True,
        ),
    )
    if not _session_key_path(secrets_dir).exists():
        _write_secret(_session_key_path(secrets_dir), secrets.token_hex(32))


def _write_secret_if_absent(path: Path, value: str) -> bool:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((value + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return True
    finally:
        os.unlink(temporary)


def initialize_default_admin(secrets_dir: Path) -> str | None:
    if os.path.lexists(_admin_path(secrets_dir)):
        return None
    secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(secrets_dir, 0o700)
    key_path = _session_key_path(secrets_dir)
    _write_secret_if_absent(key_path, secrets.token_hex(32))
    if not key_path.is_file():
        raise ValueError("Ключ сессии отсутствует или имеет неверный тип.")
    password = secrets.token_urlsafe(24)
    password_hash = generate_password_hash(password, method="scrypt:16384:8:1")
    if _write_secret_if_absent(
        _admin_path(secrets_dir),
        json.dumps({"password_hash": password_hash}, ensure_ascii=True),
    ):
        return password
    return None


def _write_secret(path: Path, value: str) -> None:
    Gateway._atomic_write(path, (value + "\n").encode("utf-8"), 0o600)


def _get_admin_hash(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GatewayError(
            "Не настроен пароль администратора. Выполните "
            "python -m gsmgw.web init-admin."
        ) from exc
    password_hash = data.get("password_hash") if isinstance(data, dict) else None
    if not isinstance(password_hash, str) or not password_hash:
        raise GatewayError("Файл пароля администратора имеет неверный формат.")
    return password_hash


def generate_sip_password() -> str:
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(28))


def _sipnetic_qr(server: str, port: int, extension: str, password: str) -> str:
    # Формат Sipnetic: https://sipnetic.github.io/qr-codes.html
    proxy = f"[{server}]" if ":" in server else server
    values = {
        "d": server,
        "u": extension,
        "p": password,
        "dt": "2",
        "op": f"{proxy}:{port}",
    }
    payload = "".join(f"{key}={value.replace(';', ';;')};" for key, value in values.items())
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage)
    output = io.BytesIO()
    image.save(output)
    return base64.b64encode(output.getvalue()).decode("ascii")


def _valid_imei(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{15}", value):
        return False
    digits = [int(char) for char in value]
    checksum = 0
    for index, digit in enumerate(digits[:14]):
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return (10 - checksum % 10) % 10 == digits[14]


def _validate_certificate_pair(
    certificate_data: bytes,
    key_data: bytes,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    if b"-----BEGIN CERTIFICATE-----" not in certificate_data or b"-----BEGIN" not in key_data:
        raise GatewayError("Файлы не похожи на PEM-сертификат и приватный ключ.")
    with tempfile.TemporaryDirectory(prefix="gsmgw-cert-") as directory:
        certificate_path = Path(directory) / "server.crt"
        key_path = Path(directory) / "server.key"
        certificate_path.write_bytes(certificate_data)
        key_path.write_bytes(key_data)
        checks = (
            runner(
                ["openssl", "x509", "-in", str(certificate_path), "-noout", "-checkend", "0"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ),
            runner(
                ["openssl", "pkey", "-in", str(key_path), "-noout"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ),
            runner(
                ["openssl", "x509", "-in", str(certificate_path), "-pubkey", "-noout"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ),
            runner(
                ["openssl", "pkey", "-in", str(key_path), "-pubout"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ),
        )
    cert_public, key_public = checks[2].stdout.strip(), checks[3].stdout.strip()
    if any(result.returncode for result in checks):
        raise GatewayError("OpenSSL не принял сертификат или приватный ключ.")
    if cert_public != key_public:
        raise GatewayError("Приватный ключ не соответствует сертификату.")


def create_app(
    test_config: dict[str, Any] | None = None,
    *,
    gateway: Gateway | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Flask:
    paths = _paths(test_config)
    app = Flask(__name__, template_folder="templates", static_folder="static")
    web = Blueprint("web", __name__)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=os.environ.get("GSMGW_WEB_HTTPS") == "1",
        PERMANENT_SESSION_LIFETIME=1800,
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)
    session_key = _session_key_path(paths["SECRETS_DIR"])
    try:
        app.secret_key = session_key.read_bytes()
    except OSError as exc:
        raise RuntimeError(
            "Не найден ключ сессии. Сначала выполните python -m gsmgw.web init-admin."
        ) from exc

    app.extensions["gsmgw_gateway"] = gateway or Gateway(
        paths["CONFIG_PATH"],
        paths["SECRETS_DIR"],
        paths["RUNTIME_DIR"],
        paths["ASTERISK_CONF"],
        watchdog_socket=paths["WATCHDOG_SOCKET"],
        cdr_dir=paths["CDR_DIR"],
        logs_dir=paths["LOGS_DIR"],
        hardware_path=paths["HARDWARE_PATH"],
        runner=runner,
    )
    failures: dict[str, list[float]] = {}

    def get_gateway() -> Gateway:
        return app.extensions["gsmgw_gateway"]

    @app.context_processor
    def inject_csrf_token() -> dict[str, Callable[[], str]]:
        return {"csrf_token": lambda: session.setdefault("csrf_token", secrets.token_hex(24))}

    @app.before_request
    def protect_requests() -> Any:
        if request.method == "POST":
            supplied = request.form.get("csrf_token", "")
            expected = session.get("csrf_token", "")
            if not expected or not secrets.compare_digest(supplied, expected):
                abort(400, description="Проверка CSRF-токена не пройдена.")
        if request.endpoint not in {"web.login", "web.login_post", "static"} and "admin" not in session:
            return redirect(url_for("web.login", next=request.full_path.rstrip("?")))
        return None

    def save_config(config: dict[str, Any], passwords: dict[str, str]) -> None:
        get_gateway().save_config(config, passwords)

    def handle_save(
        config: dict[str, Any],
        passwords: dict[str, str],
        trunk_passwords: dict[str, str] | None = None,
    ) -> bool:
        try:
            if trunk_passwords is None:
                save_config(config, passwords)
            else:
                get_gateway().save_config(config, passwords, trunk_passwords)
        except (ConfigError, GatewayError, OSError, yaml.YAMLError) as exc:
            flash(f"Настройки не сохранены: {exc}", "error")
            return False
        flash("Настройки сохранены. Конфигурация Asterisk обновлена.", "success")
        return True

    @web.get("/login")
    def login() -> str:
        return render_template("login.html")

    @web.post("/login")
    def login_post() -> Any:
        now = time.monotonic()
        address = request.remote_addr or "unknown"
        attempts = [stamp for stamp in failures.get(address, []) if now - stamp < 300]
        if len(attempts) >= 5:
            failures[address] = attempts
            flash("Слишком много попыток. Подождите пять минут.", "error")
            return redirect(url_for("web.login"))
        try:
            password_hash = _get_admin_hash(_admin_path(paths["SECRETS_DIR"]))
        except GatewayError as exc:
            flash(str(exc), "error")
            return redirect(url_for("web.login"))
        if not check_password_hash(password_hash, request.form.get("password", "")):
            attempts.append(now)
            failures[address] = attempts
            flash("Неверный пароль.", "error")
            return redirect(url_for("web.login"))
        failures.pop(address, None)
        session.clear()
        session["admin"] = True
        session["csrf_token"] = secrets.token_hex(24)
        session.permanent = True
        destination = request.args.get("next", "")
        if not destination.startswith("/") or destination.startswith("//"):
            destination = url_for("web.status")
        return redirect(destination)

    @web.post("/logout")
    def logout() -> Any:
        session.clear()
        return redirect(url_for("web.login"))

    @web.get("/")
    def status() -> str:
        try:
            config = get_gateway().load_config()
            status_data = get_gateway().status(config)
        except (GatewayError, ConfigError) as exc:
            status_data = {"error": str(exc)}
            config = {}
        return render_template("status.html", config=config, status=status_data)

    @web.get("/modems")
    def modems() -> str:
        try:
            config = get_gateway().load_config()
            status_data = get_gateway().status()
        except (GatewayError, ConfigError) as exc:
            flash(str(exc), "error")
            config, status_data = {}, {}
        return render_template(
            "modems.html",
            config=config,
            status=status_data,
            safe_commands=sorted(_SAFE_AT_COMMANDS),
        )

    @web.post("/modems/<modem>/action")
    def modem_action(modem: str) -> Any:
        if modem not in _MODEMS:
            abort(404)
        gateway_service = get_gateway()
        try:
            config = gateway_service.load_config()
            passwords = gateway_service.load_passwords()
            action = request.form.get("action", "")
            if action == "power":
                state = request.form.get("state", "")
                if request.form.get("confirm") != "YES":
                    raise GatewayError("Подтвердите переключение питания.")
                gateway_service.set_modem_power(modem, state)
                flash(f"{modem}: питание {state}.", "success")
            elif action == "reset":
                gateway_service.ensure_idle()
                gateway_service.modem_command(modem, "AT+CFUN=1,1")
                flash(f"{modem}: команда перезапуска отправлена.", "success")
            elif action == "network":
                gateway_service.ensure_idle()
                modes = {"auto": "0", "2g": "1", "3g": "2", "lte": "3"}
                mode = request.form.get("mode", "")
                if mode not in modes:
                    raise GatewayError("Неизвестный режим сети.")
                gateway_service.modem_command(
                    modem, f'AT+QCFG="nwscanmode",{modes[mode]}'
                )
                flash(
                    "Команда смены режима поставлена в очередь; драйвер не подтверждает применение.",
                    "success",
                )
            elif action == "pin":
                gateway_service.ensure_idle()
                pin = request.form.get("pin", "")
                if not re.fullmatch(r"[0-9]{4,8}", pin):
                    raise GatewayError("PIN должен содержать от 4 до 8 цифр.")
                gateway_service.modem_command(modem, f'AT+CPIN="{pin}"')
                flash("Команда ввода PIN отправлена.", "success")
            elif action == "gain":
                gateway_service.ensure_idle()
                gain = request.form.get("gain", "")
                if not re.fullmatch(r"-?[0-9]{1,3}", gain):
                    raise GatewayError("Уровень RX должен быть целым числом.")
                gateway_service.modem_command(modem, f"AT+QRXGAIN={gain}")
                flash("Команда установки RX gain отправлена.", "success")
            elif action == "at":
                command = request.form.get("expert_command", "").strip()
                if not command:
                    command = request.form.get("command", "").strip()
                expert = request.form.get("expert") == "yes"
                if command not in _SAFE_AT_COMMANDS and not expert:
                    raise GatewayError(
                        "Команда не входит в безопасный список. "
                        "Для продолжения подтвердите экспертный режим."
                    )
                if command not in _SAFE_AT_COMMANDS:
                    gateway_service.ensure_idle()
                gateway_service.modem_command(modem, command)
                flash("AT-команда поставлена в очередь; ответ модема недоступен.", "success")
            elif action == "sim-number":
                number = request.form.get("sim_number", "").strip()
                if number and not re.fullmatch(r"\+?[0-9]{5,20}", number):
                    raise GatewayError("Номер SIM должен содержать 5–20 цифр.")
                config["modems"][modem]["sim_number"] = number or None
                handle_save(config, passwords)
            elif action == "imei":
                imei = request.form.get("imei", "").strip()
                if request.form.get("confirm_imei") != imei or request.form.get(
                    "confirm_text"
                ) != "CHANGE":
                    raise GatewayError("Требуются оба подтверждения смены IMEI.")
                if not _valid_imei(imei):
                    raise GatewayError("IMEI должен содержать 15 цифр и контрольную цифру Луна.")
                gateway_service.ensure_idle()
                current = gateway_service.modem_command(modem, "AT+GSN")
                current_imei = re.search(r"(?<!\d)\d{15}(?!\d)", current)
                if current_imei is None and not config["modems"][modem].get("factory_imei"):
                    raise GatewayError(
                        "Не удалось прочитать исходный IMEI; смена отменена, "
                        "чтобы сохранить возможность возврата."
                    )
                if current_imei and not _valid_imei(current_imei.group(0)):
                    raise GatewayError("Модем вернул IMEI с неверной контрольной цифрой.")
                if current_imei and not config["modems"][modem].get("factory_imei"):
                    config["modems"][modem]["factory_imei"] = current_imei.group(0)
                    if not handle_save(config, passwords):
                        return redirect(url_for("web.modems"))
                gateway_service.modem_command(modem, f'AT+EGMR=1,7,"{imei}"')
                flash(
                    "Запрос смены IMEI отправлен. Проверьте ответ модема и применимое "
                    "законодательство.",
                    "warning",
                )
            elif action == "imei-restore":
                factory_imei = config["modems"][modem].get("factory_imei")
                if not factory_imei or request.form.get("confirm_text") != "RESTORE":
                    raise GatewayError("Исходный IMEI не сохранён или нет подтверждения.")
                if not _valid_imei(factory_imei):
                    raise GatewayError("Сохранённый исходный IMEI имеет неверный формат.")
                gateway_service.ensure_idle()
                gateway_service.modem_command(
                    modem, f'AT+EGMR=1,7,"{factory_imei}"'
                )
                flash("Команда возврата сохранённого IMEI отправлена.", "success")
            else:
                raise GatewayError("Неизвестная операция.")
        except (GatewayError, ConfigError, OSError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("web.modems"))

    @web.get("/subscribers")
    def subscribers() -> Any:
        try:
            config = get_gateway().load_config()
        except (GatewayError, ConfigError) as exc:
            flash(str(exc), "error")
            config = {}
        new_password = session.pop("new_sip_password", None)
        new_extension = session.pop("new_sip_extension", None)
        sip = config.get("sip", {})
        qr_server = sip.get("external_address") or urlsplit(request.host_url).hostname
        qr_image = None
        if new_password and new_extension and qr_server and sip.get("tls_port"):
            qr_image = _sipnetic_qr(qr_server, sip["tls_port"], new_extension, new_password)
        response = make_response(render_template(
            "subscribers.html",
            config=config,
            new_password=new_password,
            qr_image=qr_image,
            qr_server=qr_server,
            server_address=sip.get("external_address")
            or "IP-адрес шлюза в локальной сети",
            tls_port=sip.get("tls_port", "недоступен"),
        ))
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.post("/subscribers")
    def subscribers_post() -> Any:
        gateway_service = get_gateway()
        try:
            config = gateway_service.load_config()
            passwords = gateway_service.load_passwords()
            action = request.form.get("action", "")
            extension = request.form.get("extension", "").strip()
            generated_password = None
            current = next(
                (
                    item
                    for item in config["subscribers"]
                    if item["extension"] == extension
                ),
                None,
            )
            if action == "delete":
                if current is None:
                    raise GatewayError("Абонент не найден.")
                config["subscribers"].remove(current)
                passwords.pop(extension, None)
                for modem in _MODEMS:
                    config["modems"][modem]["incoming_subscribers"] = [
                        item
                        for item in config["modems"][modem]["incoming_subscribers"]
                        if item != extension
                    ]
            elif action in {"create", "update", "rotate"}:
                if action == "create":
                    if current is not None:
                        raise GatewayError("Такой логин уже существует.")
                    current = {
                        "extension": extension,
                        "name": request.form.get("name", "").strip(),
                        "enabled": request.form.get("enabled") == "yes",
                        "outgoing": request.form.get("outgoing", "any"),
                        "comment": request.form.get("comment", "").strip(),
                    }
                    config["subscribers"].append(current)
                elif current is None:
                    raise GatewayError("Абонент не найден.")
                if action in {"update", "create"}:
                    current.update(
                        name=request.form.get("name", "").strip(),
                        enabled=request.form.get("enabled") == "yes",
                        outgoing=request.form.get("outgoing", "any"),
                        comment=request.form.get("comment", "").strip(),
                    )
                if action in {"create", "rotate"}:
                    generated_password = generate_sip_password()
                    passwords[extension] = generated_password
            else:
                raise GatewayError("Неизвестная операция.")
            if handle_save(config, passwords):
                if generated_password is not None:
                    session["new_sip_password"] = generated_password
                    session["new_sip_extension"] = extension
                if action == "delete":
                    flash(f"Абонент {extension} удалён.", "success")
        except (GatewayError, ConfigError, OSError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("web.subscribers"))

    @web.route("/virtual-numbers", methods=["GET", "POST"])
    def virtual_numbers() -> Any:
        gateway_service = get_gateway()
        try:
            config = gateway_service.load_config()
            config.setdefault("virtual_numbers", _virtual_number_defaults())
            trunk_passwords = gateway_service.load_trunk_passwords()
            if request.method == "POST":
                for name in _VIRTUAL_NUMBERS:
                    line = config["virtual_numbers"][name]
                    line.update(
                        enabled=request.form.get(f"{name}_enabled") == "yes",
                        connection=request.form.get(f"{name}_connection", "registration"),
                        server=request.form.get(f"{name}_server", "").strip() or None,
                        port=int(request.form.get(f"{name}_port", "5060")),
                        transport=request.form.get(f"{name}_transport", "udp"),
                        username=request.form.get(f"{name}_username", "").strip() or None,
                        auth_username=request.form.get(
                            f"{name}_auth_username", ""
                        ).strip() or None,
                        from_user=request.form.get(f"{name}_from_user", "").strip()
                        or None,
                        from_domain=request.form.get(
                            f"{name}_from_domain", ""
                        ).strip() or None,
                        number=request.form.get(f"{name}_number", "").strip() or None,
                        caller_id_header=request.form.get(
                            f"{name}_caller_id_header", "from"
                        ),
                        number_format=request.form.get(f"{name}_number_format", "e164"),
                        outbound_proxy=request.form.get(
                            f"{name}_outbound_proxy", ""
                        ).strip() or None,
                        source_addresses=[
                            item.strip()
                            for item in request.form.get(
                                f"{name}_source_addresses", ""
                            ).splitlines()
                            if item.strip()
                        ],
                        codecs=request.form.getlist(f"{name}_codecs"),
                        dtmf_mode=request.form.get(f"{name}_dtmf_mode", "rfc4733"),
                        registration_expiration=int(
                            request.form.get(f"{name}_registration_expiration", "300")
                        ),
                        qualify_frequency=int(
                            request.form.get(f"{name}_qualify_frequency", "60")
                        ),
                    )
                    password = request.form.get(f"{name}_password", "")
                    if request.form.get(f"{name}_clear_password") == "yes":
                        trunk_passwords.pop(name, None)
                    elif password:
                        trunk_passwords[name] = password
                if handle_save(
                    config,
                    gateway_service.load_passwords(),
                    trunk_passwords,
                ):
                    return redirect(url_for("web.virtual_numbers"))
        except (GatewayError, ConfigError, OSError, ValueError) as exc:
            flash(str(exc), "error")
            config = locals().get("config", {})
            config.setdefault("virtual_numbers", _virtual_number_defaults())
            trunk_passwords = locals().get("trunk_passwords", {})
        response = make_response(
            render_template(
                "virtual_numbers.html",
                config=config,
                line_names=_VIRTUAL_NUMBERS,
                trunk_passwords=trunk_passwords,
            )
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.route("/incoming", methods=["GET", "POST"])
    def incoming() -> Any:
        gateway_service = get_gateway()
        config: dict[str, Any] = {}
        try:
            config = gateway_service.load_config()
            if request.method == "POST":
                for modem in _MODEMS:
                    config["modems"][modem]["incoming_subscribers"] = (
                        request.form.getlist(modem)
                    )
                for line in _VIRTUAL_NUMBERS:
                    config["virtual_numbers"][line]["incoming_subscribers"] = (
                        request.form.getlist(line)
                    )
                config["routing"]["incoming_timeout"] = int(
                    request.form.get("incoming_timeout", "45")
                )
                handle_save(config, gateway_service.load_passwords())
                return redirect(url_for("web.incoming"))
        except (GatewayError, ConfigError, OSError, ValueError) as exc:
            flash(str(exc), "error")
        return render_template(
            "incoming.html",
            config=config,
        )

    @web.route("/routing", methods=["GET", "POST"])
    def routing() -> Any:
        gateway_service = get_gateway()
        test_result = None
        try:
            config = gateway_service.load_config()
            if request.method == "POST":
                action = request.form.get("action", "save")
                if action == "test":
                    number = request.form.get("number", "").strip()
                    extension = request.form.get("extension", "")
                    subscriber = next(
                        (
                            item
                            for item in config["subscribers"]
                            if item["extension"] == extension
                        ),
                        None,
                    )
                    destination = next(
                        (
                            item
                            for item in config["subscribers"]
                            if item["enabled"] and item["extension"] == number
                        ),
                        None,
                    )
                    try:
                        if destination and not config["routing"]["short_numbers"].get(number):
                            if not subscriber or not subscriber["enabled"]:
                                raise NumberRoutingError("абонент не найден или выключен")
                            test_result = {"ok": True, "internal": number}
                        else:
                            normalized = normalize_number(number, config["routing"])
                            selected = None
                            if subscriber:
                                requested = subscriber["outgoing"]
                                if requested == "any":
                                    candidates = [*_MODEMS, *_VIRTUAL_NUMBERS]
                                elif requested == "any_virtual_first":
                                    candidates = [*_VIRTUAL_NUMBERS, *_MODEMS]
                                else:
                                    candidates = [requested]
                                selected = next(
                                    (
                                        source
                                        for source in candidates
                                        if (
                                            config["modems"].get(source, {}).get("enabled")
                                            if source in _MODEMS
                                            else config.get("virtual_numbers", {})
                                            .get(source, {})
                                            .get("enabled")
                                        )
                                    ),
                                    None,
                                )
                            test_result = {
                                "ok": True,
                                "normalized": normalized,
                                "source": selected,
                            }
                    except NumberRoutingError as exc:
                        test_result = {"ok": False, "error": str(exc)}
                else:
                    prefixes = [
                        item.strip()
                        for item in request.form.get("blocked_prefixes", "").splitlines()
                        if item.strip()
                    ]
                    shorts: dict[str, bool] = {}
                    for number in request.form.getlist("short_number"):
                        if number and re.fullmatch(r"[0-9]{1,6}", number):
                            shorts[number] = True
                    for number in request.form.getlist("disabled_short_number"):
                        if number and re.fullmatch(r"[0-9]{1,6}", number):
                            shorts[number] = False
                    config["routing"]["blocked_prefixes"] = prefixes
                    config["routing"]["short_numbers"] = shorts
                    handle_save(config, gateway_service.load_passwords())
                    return redirect(url_for("web.routing"))
        except (GatewayError, ConfigError, OSError, ValueError) as exc:
            flash(str(exc), "error")
            config = locals().get("config", {})
        return render_template(
            "routing.html",
            config=config,
            test_result=test_result,
        )

    @web.get("/cdr")
    def cdr() -> str:
        filters = {
            key: request.args.get(key, "").strip()
            for key in ("date_from", "date_to", "caller", "callee", "interface")
        }
        interfaces = {
            "modem1": "Модем 1", "modem2": "Модем 2",
            "virtual1": "Виртуальный 1", "virtual2": "Виртуальный 2",
            "internal": "Внутренний",
        }
        rows: list[dict[str, str]] = []
        try:
            dates = []
            for key in ("date_from", "date_to"):
                value = filters[key]
                if not value:
                    dates.append(None)
                    continue
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", value):
                    raise ValueError("Некорректная дата или время.")
                try:
                    date = datetime.fromisoformat(value)
                except ValueError as exc:
                    raise ValueError("Некорректная дата или время.") from exc
                if key == "date_to" and len(value) == 16:
                    date += timedelta(seconds=59)
                dates.append(date.strftime("%Y-%m-%d %H:%M:%S"))
            start, end = dates
            if start and end and start > end:
                raise ValueError("Начало периода позже его окончания.")
            if filters["interface"] and filters["interface"] not in interfaces:
                raise ValueError("Неизвестный интерфейс.")

            def matches(row: dict[str, str]) -> bool:
                timestamp = row["time"]
                if (start or end) and not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", timestamp):
                    return False
                return (
                    (not start or timestamp >= start)
                    and (not end or timestamp <= end)
                    and filters["caller"].casefold() in row["caller"].casefold()
                    and filters["callee"].casefold() in row["callee"].casefold()
                    and (not filters["interface"] or row["interface"] == interfaces[filters["interface"]])
                )

            summaries = (cdr_summary(row) for row in get_gateway().cdr_rows())
            rows = heapq.nlargest(
                100, filter(matches, summaries),
                key=lambda row: row["time"] if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row["time"]) else "",
            )
        except ValueError as exc:
            flash(str(exc), "error")
        return render_template(
            "cdr.html",
            rows=rows,
            filters=filters,
        )

    @web.route("/security", methods=["GET", "POST"])
    def security_settings() -> Any:
        gateway_service = get_gateway()
        if request.method == "POST":
            action = request.form.get("action", "")
            try:
                if action in ("firewall", "fail2ban"):
                    choice = request.form.get("enabled")
                    if choice not in ("yes", "no"):
                        raise GatewayError("Некорректное состояние службы.")
                    payload = {
                        "action": action,
                        "enabled": choice == "yes",
                        "client": request.remote_addr,
                    }
                elif action == "settings":
                    payload = {
                        "action": action,
                        "values": {
                            key: int(request.form.get(key, ""))
                            for key in ("maxretry", "findtime", "bantime")
                        },
                    }
                else:
                    raise GatewayError("Неизвестная операция безопасности.")
                gateway_service.security_control(payload)
                flash("Настройки безопасности применены.", "success")
            except (GatewayError, ValueError) as exc:
                flash(str(exc), "error")
            return redirect(url_for("web.security_settings"))
        try:
            state = gateway_service.security_control({"action": "status"})
        except GatewayError as exc:
            flash(str(exc), "error")
            state = None
        return render_template("security.html", state=state)

    @web.route("/system", methods=["GET", "POST"])
    def system() -> Any:
        gateway_service = get_gateway()
        try:
            config = gateway_service.load_config()
        except (GatewayError, ConfigError) as exc:
            flash(str(exc), "error")
            config = {}
        if request.method == "POST":
            action = request.form.get("action", "")
            if not config:
                flash("Настройки системы недоступны; изменения не применены.", "error")
                return redirect(url_for("web.system"))
            try:
                if action == "network":
                    config["sip"].update(
                        tls_port=int(request.form.get("tls_port", "")),
                        external_address=request.form.get("external_address", "").strip()
                        or None,
                        local_net=request.form.get("local_net", "").strip() or None,
                        rtp_start=int(request.form.get("rtp_start", "")),
                        rtp_end=int(request.form.get("rtp_end", "")),
                    )
                    handle_save(config, gateway_service.load_passwords())
                elif action == "system-settings":
                    system = config.setdefault("system", {})
                    system["hostname"] = request.form.get("hostname", "").strip()
                    system["timezone"] = request.form.get("timezone", "").strip()
                    gateway_service.save_system_settings(config)
                    flash(
                        "Имя устройства и часовой пояс сохранены и применены.",
                        "success",
                    )
                elif action == "wifi":
                    wifi_enabled = request.form.get("wifi_enabled") == "yes"
                    wifi_ssid = request.form.get("wifi_ssid", "")
                    forget_password = request.form.get("forget_wifi_password") == "yes"
                    config.setdefault("system", {})["network"] = {
                        "wifi_enabled": wifi_enabled,
                        "wifi_ssid": None
                        if forget_password
                        else wifi_ssid or None,
                    }
                    password = request.form.get("wifi_password", "")
                    gateway_service.save_network_settings(
                        config,
                        password=password or None,
                        forget_password=forget_password,
                    )
                    flash(
                        "Настройки Wi-Fi сохранены и поставлены в очередь на применение. "
                        "При отключении Wi-Fi исходящий трафик не переключится на провод.",
                        "success",
                    )
                elif action == "password":
                    old_password = request.form.get("current_password", "")
                    password = request.form.get("new_password", "")
                    confirmation = request.form.get("confirm_password", "")
                    admin_path = _admin_path(paths["SECRETS_DIR"])
                    if not check_password_hash(_get_admin_hash(admin_path), old_password):
                        raise GatewayError("Текущий пароль неверен.")
                    if len(password) < 14 or password != confirmation:
                        raise GatewayError(
                            "Новый пароль должен быть не короче 14 символов; "
                            "значения должны совпадать."
                        )
                    _write_secret(
                        admin_path,
                        json.dumps(
                            {
                                "password_hash": generate_password_hash(
                                    password, method="scrypt:16384:8:1"
                                )
                            },
                            ensure_ascii=True,
                        ),
                    )
                    flash("Пароль администратора изменён.", "success")
                elif action == "flush":
                    result = runner(
                        [sys.executable, "-m", "gsmgw.flush"],
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    if result.returncode:
                        raise GatewayError(result.stderr.strip() or "Сброс завершился ошибкой.")
                    flash("Журналы и CDR сброшены на карту.", "success")
                elif action == "reboot":
                    if request.form.get("confirm_reboot") != "REBOOT":
                        raise GatewayError("Введите REBOOT для подтверждения.")
                    gateway_service.security_control({"action": "reboot"})
                    flash("Запрос на перезагрузку отправлен.", "success")
                elif action == "shutdown":
                    if request.form.get("confirm_shutdown") != "SHUTDOWN":
                        raise GatewayError("Введите SHUTDOWN для подтверждения.")
                    gateway_service.security_control({"action": "shutdown"})
                    flash("Запрос на выключение отправлен.", "success")
                elif action == "update":
                    update_result = gateway_service.security_control({"action": "update"})
                    if update_result.get("unchanged"):
                        flash(update_result.get("message", "Обновление не требуется."), "success")
                    else:
                        flash("Обновление запущено. Дождитесь восстановления веб-интерфейса.", "success")
                elif action == "update-confirm":
                    gateway_service.security_control({"action": "update-confirm"})
                    flash("Обновление подтверждено.", "success")
                elif action == "os-update":
                    gateway_service.security_control({"action": "os-update"})
                    flash(
                        "Обновление ОС и пакетов запущено. Операция может занять "
                        "несколько минут; её ход доступен в журнале службы.",
                        "success",
                    )
                else:
                    raise GatewayError("Неизвестная операция.")
            except (
                GatewayError,
                ConfigError,
                OSError,
                ValueError,
                subprocess.TimeoutExpired,
            ) as exc:
                flash(str(exc), "error")
            return redirect(url_for("web.system"))
        try:
            update_state = gateway_service.security_control({"action": "update-status"})
            if not isinstance(update_state, dict):
                raise GatewayError("Некорректный ответ службы обновления.")
        except GatewayError as exc:
            update_state = {"error": str(exc)}
        return render_template(
            "system.html",
            config=config,
            timezones=sorted(
                available_timezones()
                | {
                    config.get("system", {}).get(
                        "timezone", "Europe/Moscow"
                    )
                }
            ),
            logs=gateway_service.recent_logs(),
            network_state=gateway_service.network_state(),
            update_state=update_state,
        )

    @web.get("/system/update-status")
    def update_status() -> Any:
        try:
            state = get_gateway().security_control({"action": "update-status"})
            if not isinstance(state, dict):
                raise GatewayError("Некорректный ответ службы обновления.")
            return jsonify(state)
        except GatewayError as exc:
            return jsonify({"error": str(exc)}), 503

    @web.post("/system/update-action")
    def update_action() -> Any:
        action = request.form.get("action", "")
        if action not in {"update", "update-confirm"}:
            return jsonify({"error": "Неизвестная операция обновления."}), 400
        try:
            result = get_gateway().security_control({"action": action})
            return jsonify({"ok": True, **result})
        except GatewayError as exc:
            return jsonify({"error": str(exc)}), 400

    @web.get("/certificates/ca")
    def download_ca() -> Any:
        ca_path = paths["SECRETS_DIR"] / "ca.crt"
        if not ca_path.is_file():
            abort(404, description="Файл центра сертификации ещё не создан.")
        return send_file(ca_path, as_attachment=True, download_name="gsmgw-ca.crt")

    @web.post("/certificates")
    def upload_certificate() -> Any:
        certificate = request.files.get("certificate")
        private_key = request.files.get("private_key")
        if certificate is None or private_key is None:
            flash("Выберите сертификат и соответствующий приватный ключ.", "error")
            return redirect(url_for("web.system"))
        certificate_data = certificate.stream.read(2 * 1024 * 1024 + 1)
        key_data = private_key.stream.read(2 * 1024 * 1024 + 1)
        if len(certificate_data) > 2 * 1024 * 1024 or len(key_data) > 2 * 1024 * 1024:
            flash("Размер сертификата или ключа превышает 2 МБ.", "error")
            return redirect(url_for("web.system"))
        try:
            _validate_certificate_pair(certificate_data, key_data, runner)
            secret_dir = paths["SECRETS_DIR"]
            cert_target, key_target = secret_dir / "server.crt", secret_dir / "server.key"
            previous = {
                cert_target: Gateway._read_optional(cert_target),
                key_target: Gateway._read_optional(key_target),
            }
            try:
                Gateway._atomic_write(cert_target, certificate_data, 0o640)
                Gateway._atomic_write(key_target, key_data, 0o600)
                if get_gateway().is_asterisk_running():
                    get_gateway()._require_cli_success(
                        get_gateway().asterisk_cli("module reload res_pjsip.so"),
                        "module reload res_pjsip.so",
                    )
            except (OSError, GatewayError) as exc:
                rollback_errors = []
                for target, old_value in previous.items():
                    try:
                        Gateway._restore_optional(target, old_value)
                    except OSError as rollback_exc:
                        rollback_errors.append(str(rollback_exc))
                try:
                    if get_gateway().is_asterisk_running():
                        get_gateway()._require_cli_success(
                            get_gateway().asterisk_cli("module reload res_pjsip.so"),
                            "module reload res_pjsip.so",
                        )
                except GatewayError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
                if rollback_errors:
                    raise GatewayError(
                        f"{exc}; ошибки отката сертификата: {'; '.join(rollback_errors)}"
                    ) from exc
                raise
        except (OSError, GatewayError, subprocess.TimeoutExpired) as exc:
            flash(f"Сертификаты не загружены: {exc}", "error")
        else:
            flash("Сертификат и ключ сохранены. Для гарантированного применения перезапустите Asterisk: текущие звонки прервутся.", "success")
        return redirect(url_for("web.system"))

    @web.get("/backup")
    def download_backup() -> Any:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            config_path = paths["CONFIG_PATH"]
            if not config_path.is_file():
                abort(404, description="Файл config.yaml не найден.")
            tar.add(config_path, arcname="config.yaml")
            if paths["HARDWARE_PATH"].is_file():
                tar.add(paths["HARDWARE_PATH"], arcname="hardware.yaml")
            for name in sorted(_BACKUP_SECRET_FILES):
                path = paths["SECRETS_DIR"] / name
                if path.is_file():
                    tar.add(path, arcname=f"secrets/{name}")
        archive.seek(0)
        response = send_file(
            archive,
            mimetype="application/gzip",
            as_attachment=True,
            download_name="gsmgw-backup.tar.gz",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.post("/backup")
    def upload_backup() -> Any:
        gateway_service = get_gateway()
        upload = request.files.get("backup")
        if upload is None:
            flash("Выберите архив резервной копии.", "error")
            return redirect(url_for("web.system"))
        content = upload.stream.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            flash("Размер резервной копии превышает 10 МБ.", "error")
            return redirect(url_for("web.system"))
        config_data = None
        password_data: dict[str, str] = {}
        trunk_password_data: dict[str, str] = {}
        secret_data: dict[str, bytes] = {}
        previous_secrets: dict[Path, bytes | None] = {}
        changed_secrets: list[Path] = []
        hardware_data: bytes | None = None
        previous_hardware: bytes | None = None
        hardware_changed = False
        try:
            with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as tar:
                members = tar.getmembers()
                if (
                    len(members) > len(_BACKUP_SECRET_FILES) + 2
                    or any(
                        not member.isfile() or member.size > 2 * 1024 * 1024
                        for member in members
                    )
                ):
                    raise GatewayError("Архив содержит недопустимые или слишком большие файлы.")
                seen: set[str] = set()
                for member in members:
                    if member.name in seen:
                        raise GatewayError(f"Файл повторяется в архиве: {member.name}")
                    seen.add(member.name)
                    if member.name == "config.yaml":
                        file = tar.extractfile(member)
                        if file is None:
                            raise GatewayError("В архиве отсутствует config.yaml.")
                        config_data = yaml.safe_load(file.read())
                    elif member.name == "hardware.yaml":
                        file = tar.extractfile(member)
                        if file is None:
                            raise GatewayError("Не удалось прочитать hardware.yaml.")
                        hardware_data = file.read()
                    elif member.name.startswith("secrets/"):
                        name = member.name[len("secrets/") :]
                        if name not in _BACKUP_SECRET_FILES:
                            raise GatewayError(f"Недопустимый файл в архиве: {member.name}")
                        file = tar.extractfile(member)
                        if file is None:
                            raise GatewayError(f"Не удалось прочитать {member.name}.")
                        secret_data[name] = file.read()
                    else:
                        raise GatewayError(f"Недопустимый файл в архиве: {member.name}")
            if not isinstance(config_data, dict):
                raise GatewayError("В архиве нет корректного config.yaml.")
            validate_config(config_data)
            if hardware_data is not None:
                hardware = yaml.safe_load(hardware_data)
                if not isinstance(hardware, dict):
                    raise GatewayError("В архиве нет корректного hardware.yaml.")
                validate_hardware(hardware)
            if "admin.json" in secret_data:
                try:
                    admin = json.loads(secret_data["admin.json"])
                except (UnicodeDecodeError, ValueError) as exc:
                    raise GatewayError("Файл администратора в архиве некорректен.") from exc
                if (
                    not isinstance(admin, dict)
                    or not isinstance(admin.get("password_hash"), str)
                    or not admin["password_hash"]
                ):
                    raise GatewayError("Файл администратора в архиве некорректен.")
                parts = admin["password_hash"].split("$")
                if (
                    len(parts) != 3
                    or not parts[0].startswith(("scrypt:", "pbkdf2:"))
                    or not all(parts)
                ):
                    raise GatewayError("Хэш пароля администратора в архиве некорректен.")
            if "web-session.key" in secret_data and not secret_data["web-session.key"].strip():
                raise GatewayError("Ключ сессии в архиве пуст.")
            if "sip-passwords.yaml" in secret_data:
                decoded = yaml.safe_load(secret_data["sip-passwords.yaml"]) or {}
                if not isinstance(decoded, dict):
                    raise GatewayError("Файл паролей SIP в архиве некорректен.")
                password_data = decoded
            if "trunk-passwords.yaml" in secret_data:
                decoded = yaml.safe_load(secret_data["trunk-passwords.yaml"]) or {}
                if not isinstance(decoded, dict):
                    raise GatewayError(
                        "Файл паролей SIP-транков в архиве некорректен."
                    )
                trunk_password_data = decoded
            if ("server.crt" in secret_data) != ("server.key" in secret_data):
                raise GatewayError(
                    "Для восстановления TLS требуется загрузить вместе server.crt и server.key."
                )
            if "wifi.psk" in secret_data:
                try:
                    validate_wifi_password(secret_data["wifi.psk"].decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise GatewayError(f"Пароль Wi-Fi в архиве некорректен: {exc}") from exc
            network = config_data.get("system", {}).get("network", {})
            if (
                network.get("wifi_enabled")
                and "wifi.psk" not in secret_data
                and not gateway_service.wifi_password_path.is_file()
            ):
                raise GatewayError(
                    "В архиве отсутствует пароль включённой Wi-Fi-сети."
                )
            if "server.crt" in secret_data:
                _validate_certificate_pair(
                    secret_data["server.crt"], secret_data["server.key"], runner
                )
            previous_secrets = {
                paths["SECRETS_DIR"] / name: Gateway._read_optional(
                    paths["SECRETS_DIR"] / name
                )
                for name in secret_data
                if name != "sip-passwords.yaml"
            }
            if hardware_data is not None:
                previous_hardware = Gateway._read_optional(paths["HARDWARE_PATH"])
                hardware_changed = True
                Gateway._atomic_write(paths["HARDWARE_PATH"], hardware_data, 0o640)
            for name, value in secret_data.items():
                if name != "sip-passwords.yaml":
                    target = paths["SECRETS_DIR"] / name
                    changed_secrets.append(target)
                    Gateway._atomic_write(target, value, 0o600)
            gateway_service.save_config(
                config_data, password_data, trunk_password_data
            )
        except (
            OSError,
            tarfile.TarError,
            yaml.YAMLError,
            ConfigError,
            GatewayError,
            subprocess.TimeoutExpired,
        ) as exc:
            rollback_errors = []
            for target in changed_secrets:
                try:
                    Gateway._restore_optional(target, previous_secrets[target])
                except OSError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
            if hardware_changed:
                try:
                    Gateway._restore_optional(paths["HARDWARE_PATH"], previous_hardware)
                except OSError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
            message = f"Не удалось восстановить резервную копию: {exc}"
            if rollback_errors:
                message += "; ошибки отката: " + "; ".join(rollback_errors)
            flash(message, "error")
        else:
            if "web-session.key" in secret_data:
                app.secret_key = secret_data["web-session.key"]
            try:
                gateway_service.request_network_apply()
            except OSError as exc:
                flash(
                    "Конфигурация восстановлена, но запрос применения сети не отправлен: "
                    f"{exc}. Аппаратные настройки применяются после перезагрузки.",
                    "error",
                )
            else:
                flash(
                    "Конфигурация и секреты восстановлены. Аппаратные настройки "
                    "применяются после перезагрузки.",
                    "success",
                )
        return redirect(url_for("web.system"))

    @app.errorhandler(400)
    def bad_request(error: Any) -> Any:
        return render_template("error.html", message=getattr(error, "description", str(error))), 400

    app.register_blueprint(web)
    return app


def main() -> int:
    import argparse
    from getpass import getpass as prompt_password
    from waitress import serve

    parser = argparse.ArgumentParser(description="Веб-интерфейс GSM-VoIP шлюза")
    parser.add_argument("command", nargs="?", choices=("init-admin", "init-admin-default"))
    args = parser.parse_args()
    secrets_dir = _paths()["SECRETS_DIR"]
    if args.command == "init-admin":
        password = prompt_password("Новый пароль администратора: ")
        confirmation = prompt_password("Повторите пароль: ")
        if password != confirmation:
            parser.error("Пароли не совпадают.")
        initialize_admin(secrets_dir, password)
        print("Пароль администратора настроен; запустите gsmgw-web.")
        return 0
    if args.command == "init-admin-default":
        password = initialize_default_admin(secrets_dir)
        if password is not None:
            print(f"Одноразовый пароль администратора: {password}")
            print("Сохраните его и смените после первого входа.")
        else:
            print("Существующий пароль администратора сохранён.")
        return 0
    app = create_app()
    from gsmgw.core.config import load_config

    config = load_config(_paths()["CONFIG_PATH"])
    serve(
        app,
        host=config["system"]["web"]["host"],
        port=config["system"]["web"]["port"],
        threads=2,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
