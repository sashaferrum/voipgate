import base64
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import yaml
import pytest
import qrcode
from werkzeug.security import check_password_hash

from gsmgw.core.config import load_config
from gsmgw.web import _valid_imei, create_app, initialize_admin, initialize_default_admin
from gsmgw.web.services import (
    Gateway, GatewayError, _format_asterisk_uptime, _modem_summary, _network_status,
    _subscriber_statuses,
    _virtual_number_statuses, _watchdog_rows, route_label, cpu_load, system_metrics,
)

ROOT = Path(__file__).resolve().parents[1]


def test_web_pages_reference_favicon_assets(tmp_path):
    secrets = tmp_path / "secrets"
    initialize_admin(secrets, "test-password-long-enough")
    app = create_app({
        "TESTING": True,
        "SECRETS_DIR": secrets,
    })
    client = app.test_client()

    page = client.get("/login")
    assert page.status_code == 200
    assert b"favicon-32.png" in page.data
    assert b"favicon.ico" in page.data
    assert b"apple-touch-icon.png" in page.data
    assert b'<a class="brand" href="/">' in page.data
    assert b'<img src="/static/apple-touch-icon.png" alt="">' in page.data
    assert re.search(r'<a class="brand"[^>]*>.*?VOIG\s*</a>', page.get_data(as_text=True), re.S)

    for filename in ("favicon-32.png", "favicon.ico", "apple-touch-icon.png"):
        assert client.get(f"/static/{filename}").status_code == 200


def test_watchdog_shows_power_persistence_error():
    rows = _watchdog_rows({
        "available": True, "last_feed": "now", "power_state_error": "ошибка записи",
    })
    assert rows[0] == {"name": "Watchdog", "status": "Тревога"}


def test_initial_admin_password_is_created_once(tmp_path):
    secrets = tmp_path / "secrets"
    password = initialize_default_admin(secrets)
    assert password is not None
    assert len(password) >= 30
    admin = secrets / "admin.json"
    key = secrets / "web-session.key"
    password_hash = json.loads(admin.read_text(encoding="utf-8"))["password_hash"]
    assert check_password_hash(password_hash, password)
    client = create_app({"TESTING": True, "SECRETS_DIR": secrets}).test_client()
    page = client.get("/login").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert csrf is not None
    response = client.post("/login", data={
        "csrf_token": csrf.group(1), "password": password
    })
    assert response.status_code == 302
    assert response.headers["Location"] != "/login"
    original_admin, original_key = admin.read_bytes(), key.read_bytes()
    assert not initialize_default_admin(secrets)
    assert admin.read_bytes() == original_admin
    assert key.read_bytes() == original_key


def test_initial_admin_does_not_replace_existing_password(tmp_path):
    secrets = tmp_path / "secrets"
    initialize_admin(secrets, "different-password-long")
    admin = secrets / "admin.json"
    original = admin.read_bytes()
    assert not initialize_default_admin(secrets)
    assert admin.read_bytes() == original
    assert check_password_hash(json.loads(original)["password_hash"], "different-password-long")


def test_initial_admin_does_not_replace_a_concurrently_created_password(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    link = os.link

    def concurrent_link(source, destination):
        if Path(destination).name == "admin.json":
            Path(destination).write_text("existing", encoding="utf-8")
        link(source, destination)

    monkeypatch.setattr("gsmgw.web.os.link", concurrent_link)
    assert not initialize_default_admin(secrets)
    assert (secrets / "admin.json").read_text(encoding="utf-8") == "existing"


def test_initial_admin_command_can_be_repeated(tmp_path):
    env = {**os.environ, "GSMGW_SECRETS": str(tmp_path / "secrets")}
    command = [sys.executable, "-m", "gsmgw.web", "init-admin-default"]
    first = subprocess.run(
        command, cwd=ROOT, env=env, check=True, capture_output=True, text=True
    )
    match = re.search(r"Одноразовый пароль администратора: (\S+)", first.stdout)
    assert match is not None
    admin = tmp_path / "secrets" / "admin.json"
    password_hash = json.loads(admin.read_text(encoding="utf-8"))["password_hash"]
    assert check_password_hash(password_hash, match.group(1))
    original = admin.read_bytes()
    second = subprocess.run(
        command, cwd=ROOT, env=env, check=True, capture_output=True, text=True
    )
    assert "Существующий пароль администратора сохранён." in second.stdout
    assert "Одноразовый пароль администратора:" not in second.stdout
    assert admin.read_bytes() == original


def test_asterisk_uptime_formats_seconds_without_wrapping_hours():
    assert _format_asterisk_uptime(
        "System uptime: 17521\nLast reload: 90061"
    ) == "System uptime: 4:52:01\nLast reload: 25:01:01"
    assert _format_asterisk_uptime("System uptime: 0") == "System uptime: 0:00:00"


def test_asterisk_uptime_preserves_unrecognized_output(caplog):
    assert _format_asterisk_uptime("Unexpected output") == "Unexpected output"
    assert "Не удалось распознать" in caplog.text


def test_cpu_load_uses_counter_deltas_and_excludes_guest_time(monkeypatch):
    samples = iter((
        "cpu 100 0 100 1000 100 0 0 0 20 10\n",
        "cpu 120 0 110 1070 100 0 0 0 40 20\n",
    ))
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: next(samples))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    assert cpu_load() == "30.0 %"


def test_cpu_load_reports_unavailable_for_invalid_counters(monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: "cpu 1 2 3 4\n")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    assert cpu_load() == "недоступно"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        ("0.00", "00 д. 00:00:00"),
        ("86399.99", "00 д. 23:59:59"),
        ("86400.00", "01 д. 00:00:00"),
        ("2682061.00", "31 д. 01:01:01"),
        ("invalid", "недоступно"),
        ("-1", "недоступно"),
        ("inf", "недоступно"),
    ],
)
def test_system_uptime_displays_elapsed_days(monkeypatch, seconds, expected):
    def read_text(path, *_args, **_kwargs):
        if path == Path("/proc/uptime"):
            return f"{seconds} 0.00"
        return "MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n"

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr("gsmgw.web.services.cpu_load", lambda: "0 %")
    assert system_metrics()["uptime"] == expected


def _client(tmp_path, runner=None):
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        yaml.safe_dump(load_config(ROOT / "config.yaml"), allow_unicode=True),
        encoding="utf-8",
    )
    secrets_dir = tmp_path / "data" / "secrets"
    initialize_admin(secrets_dir, "test-password-long-enough")

    def unavailable(args, **_kwargs):
        return subprocess.CompletedProcess(
            args, 1, "", "Unable to connect to remote Asterisk"
        )

    app = create_app(
        {
            "TESTING": True,
            "CONFIG_PATH": config_path,
            "HARDWARE_PATH": tmp_path / "data" / "hardware.yaml",
            "SECRETS_DIR": secrets_dir,
            "RUNTIME_DIR": tmp_path / "run",
            "ASTERISK_CONF": tmp_path / "run" / "asterisk.conf",
            "WATCHDOG_SOCKET": tmp_path / "run" / "modem.sock",
            "CDR_DIR": tmp_path / "data" / "cdr",
            "LOGS_DIR": tmp_path / "run" / "logs",
        },
        runner=runner or unavailable,
    )
    client = app.test_client()
    login_page = client.get("/login").get_data(as_text=True)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', login_page)
    assert csrf_match is not None
    csrf = csrf_match.group(1)
    response = client.post(
        "/login",
        data={"csrf_token": csrf, "password": "test-password-long-enough"},
    )
    assert response.status_code == 302
    return app, client, config_path, secrets_dir


def _csrf(client, url="/subscribers"):
    page = client.get(url).get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert match is not None
    return match.group(1)


def test_login_requires_csrf_and_authentication(tmp_path):
    _, client, _, _ = _client(tmp_path)
    with client.session_transaction() as current_session:
        current_session.clear()

    assert client.get("/").status_code == 302
    response = client.post("/login", data={"password": "test-password-long-enough"})

    assert response.status_code == 400


def test_create_subscriber_generates_one_time_password_and_persists(tmp_path, monkeypatch):
    _, client, config_path, secrets_dir = _client(tmp_path)
    csrf = _csrf(client)
    payloads = []
    make_qr = qrcode.make

    def capture_qr(payload, **kwargs):
        payloads.append(payload)
        return make_qr(payload, **kwargs)

    monkeypatch.setattr("gsmgw.web.qrcode.make", capture_qr)

    response = client.post(
        "/subscribers",
        data={
            "csrf_token": csrf,
            "action": "create",
            "extension": "1001",
            "name": "Тестовый абонент",
            "outgoing": "any",
            "comment": "Тест",
            "enabled": "yes",
        },
    )

    assert response.status_code == 302
    result = client.get("/subscribers")
    page = result.get_data(as_text=True)
    password_match = re.search(r'<code id="new-password">([^<]+)</code>', page)
    assert password_match is not None
    password = password_match.group(1)
    assert len(password) >= 20
    assert payloads == [f"d=localhost;u=1001;p={password};dt=2;op=localhost:5061;"]
    qr_match = re.search(r'data:image/svg\+xml;base64,([^"]+)', page)
    assert qr_match is not None
    assert b"<svg" in base64.b64decode(qr_match.group(1))
    assert result.headers["Cache-Control"] == "no-store"
    assert "Тестовый абонент" in page
    next_page = client.get("/subscribers").get_data(as_text=True)
    assert "new-password" not in next_page
    assert "data:image/svg+xml;base64," not in next_page
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    passwords = yaml.safe_load(
        (secrets_dir / "sip-passwords.yaml").read_text(encoding="utf-8")
    )
    assert config["subscribers"][0]["extension"] == "1001"
    assert passwords == {"1001": password}


def test_rotated_password_qr_uses_configured_server_and_port(tmp_path, monkeypatch):
    _, client, config_path, _ = _client(tmp_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["sip"]["external_address"] = "sip.example.org"
    config["sip"]["tls_port"] = 15061
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    csrf = _csrf(client)
    client.post("/subscribers", data={
        "csrf_token": csrf, "action": "create", "extension": "1001",
        "name": "Абонент", "outgoing": "any", "enabled": "yes",
    })
    client.get("/subscribers")
    payloads = []
    make_qr = qrcode.make

    def capture_qr(payload, **kwargs):
        payloads.append(payload)
        return make_qr(payload, **kwargs)

    monkeypatch.setattr("gsmgw.web.qrcode.make", capture_qr)
    client.post("/subscribers", data={
        "csrf_token": csrf, "action": "rotate", "extension": "1001",
    })
    page = client.get("/subscribers").get_data(as_text=True)
    password = re.search(r'<code id="new-password">([^<]+)</code>', page).group(1)
    assert payloads == [
        f"d=sip.example.org;u=1001;p={password};dt=2;op=sip.example.org:15061;"
    ]
    assert "QR-код настройки Sipnetic" in page


def test_number_checker_rejects_blocked_number(tmp_path):
    _, client, _, _ = _client(tmp_path)
    csrf = _csrf(client, "/routing")

    response = client.post(
        "/routing",
        data={
            "csrf_token": csrf,
            "action": "test",
            "number": "+78031234567",
            "extension": "",
        },
    )

    assert "номер заблокирован" in response.get_data(as_text=True)


def test_number_checker_recognizes_internal_calls_and_short_number_priority(tmp_path):
    _, client, config_path, _ = _client(tmp_path)
    config = load_config(config_path)
    config["subscribers"] = [
        {"extension": extension, "name": extension, "enabled": enabled,
         "outgoing": "any", "comment": ""}
        for extension, enabled in (("1003", True), ("1004", True), ("112", True), ("1005", False))
    ]
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    csrf = _csrf(client, "/routing")

    def check(number, extension="1003"):
        return client.post("/routing", data={
            "csrf_token": csrf, "action": "test", "number": number,
            "extension": extension,
        }).get_data(as_text=True)

    assert "Внутренний вызов: 1004" in check("1004")
    assert "Нормализованный номер: 112" in check("112")
    assert "допустимы только российские номера" in check("1005")
    assert "абонент не найден или выключен" in check("1004", "1005")


def test_all_web_pages_render_without_hardware(tmp_path):
    _, client, _, _ = _client(tmp_path)

    for path in (
        "/",
        "/modems",
        "/subscribers",
        "/incoming",
        "/virtual-numbers",
        "/routing",
        "/cdr",
        "/system",
        "/backup",
    ):
        response = client.get(path)
        assert response.status_code == 200, path


def test_modem_and_virtual_number_card_titles(tmp_path):
    _, client, _, _ = _client(tmp_path)

    modems = client.get("/modems").get_data(as_text=True)
    lines = client.get("/virtual-numbers").get_data(as_text=True)
    assert re.findall(r"<h2>(.*?)</h2>", modems) == ["Модем 1", "Модем 2"]
    assert re.findall(r"<h2>(.*?)</h2>", lines) == ["Виртуальный номер 1", "Виртуальный номер 2"]
    assert 'data-live="modem1-driver"' in modems and 'data-live="modem2-driver"' in modems
    assert 'name="virtual1_enabled"' in lines and 'name="virtual2_enabled"' in lines


def test_virtual_number_form_saves_provider_password_separately_and_never_renders_it(tmp_path):
    _, client, config_path, secrets_dir = _client(tmp_path)
    response = client.post(
        "/virtual-numbers",
        data={
            "csrf_token": _csrf(client, "/virtual-numbers"),
            "virtual1_enabled": "yes",
            "virtual1_connection": "registration",
            "virtual1_server": "sip.provider.example",
            "virtual1_port": "5060",
            "virtual1_transport": "udp",
            "virtual1_username": "account-1",
            "virtual1_number": "+74951234567",
            "virtual1_password": "provider-secret",
            "virtual1_caller_id_header": "pai",
            "virtual1_number_format": "russian_11",
            "virtual1_codecs": ["alaw", "g729"],
            "virtual1_dtmf_mode": "rfc4733",
            "virtual1_registration_expiration": "300",
            "virtual1_qualify_frequency": "60",
            "virtual1_source_addresses": "203.0.113.10/32",
            "virtual2_codecs": ["alaw", "g729"],
        },
    )

    assert response.status_code == 302
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config["virtual_numbers"]["virtual1"]["enabled"] is True
    assert config["virtual_numbers"]["virtual1"]["number_format"] == "russian_11"
    password_file = secrets_dir / "trunk-passwords.yaml"
    assert yaml.safe_load(password_file.read_text(encoding="utf-8")) == {
        "virtual1": "provider-secret"
    }

    page = client.get("/virtual-numbers").get_data(as_text=True)
    assert "Пароль сохранён" in page
    assert "provider-secret" not in page
    backup = client.get("/backup")
    with tarfile.open(fileobj=io.BytesIO(backup.data), mode="r:gz") as archive:
        assert "secrets/trunk-passwords.yaml" in archive.getnames()
        saved_passwords = yaml.safe_load(
            archive.extractfile("secrets/trunk-passwords.yaml").read()
        )
    assert saved_passwords == {"virtual1": "provider-secret"}


def test_incoming_form_saves_modems_virtual_numbers_and_shared_timeout(tmp_path, monkeypatch):
    app, client, config_path, _ = _client(tmp_path)
    config = load_config(config_path)
    config["subscribers"] = [
        {"extension": extension, "name": name, "enabled": True,
         "outgoing": "any", "comment": ""}
        for extension, name in (("1001", "Аня"), ("1002", "Саша"))
    ]
    config["modems"]["modem1"]["incoming_subscribers"] = ["1001"]
    config["modems"]["modem2"]["incoming_subscribers"] = ["1002"]
    config["virtual_numbers"]["virtual1"]["incoming_subscribers"] = ["1002"]
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    saved = []
    gateway = app.extensions["gsmgw_gateway"]
    monkeypatch.setattr(gateway, "save_config", lambda config, passwords: saved.append(deepcopy(config)))
    monkeypatch.setattr(gateway, "load_passwords", lambda: {})

    page = client.get("/incoming").get_data(as_text=True)
    assert page.count('class="secondary incoming-clear"') == 4
    assert page.count('type="search"') == 4
    assert page.index("Общие настройки") < page.index("Сохранить настройки входящих")
    response = client.post("/incoming", data={
        "csrf_token": _csrf(client, "/incoming"),
        "modem2": ["1001", "1002"],
        "virtual1": ["1001"],
        "incoming_timeout": "60",
    })

    assert response.status_code == 302
    assert saved[0]["modems"]["modem1"]["incoming_subscribers"] == []
    assert saved[0]["modems"]["modem2"]["incoming_subscribers"] == ["1001", "1002"]
    assert saved[0]["virtual_numbers"]["virtual1"]["incoming_subscribers"] == ["1001"]
    assert saved[0]["virtual_numbers"]["virtual2"]["incoming_subscribers"] == []
    assert saved[0]["routing"]["incoming_timeout"] == 60


def test_shutdown_requires_confirmation_and_uses_privileged_helper(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    calls = []
    service = app.extensions["gsmgw_gateway"]
    def control(payload):
        if payload["action"] == "update-status":
            return {"configured": False}
        calls.append(payload)

    monkeypatch.setattr(service, "security_control", control)
    page = client.get("/system").get_data(as_text=True)
    assert "Выключить шлюз" in page
    assert "Веб-порт:" not in page
    assert "Режим ФС и flush-операции" not in page
    csrf = _csrf(client, "/system")

    response = client.post("/system", data={
        "csrf_token": csrf, "action": "shutdown", "confirm_shutdown": "shutdown",
    }, follow_redirects=True)
    assert "Введите SHUTDOWN для подтверждения." in response.get_data(as_text=True)
    assert calls == []

    response = client.post("/system", data={
        "csrf_token": csrf, "action": "shutdown", "confirm_shutdown": "SHUTDOWN",
    }, follow_redirects=True)
    assert "Запрос на выключение отправлен." in response.get_data(as_text=True)
    assert calls == [{"action": "shutdown"}]


def test_system_settings_save_hostname_timezone_and_network_apply(tmp_path, monkeypatch):
    app, client, config_path, _ = _client(tmp_path)
    gateway = app.extensions["gsmgw_gateway"]
    calls = []

    def control(payload):
        calls.append(payload)
        if payload["action"] == "system-settings":
            return {"hostname": "VOIG", "timezone": "Europe/Moscow"}
        return {"configured": False}

    monkeypatch.setattr(gateway, "security_control", control)
    page = client.get("/system").get_data(as_text=True)
    assert 'name="hostname"' in page
    assert 'name="timezone"' in page
    assert "VOIG_wifi" in page

    response = client.post(
        "/system",
        data={
            "csrf_token": _csrf(client, "/system"),
            "action": "system-settings",
            "hostname": "OfficeGateway",
            "timezone": "Europe/Samara",
        },
    )

    assert response.status_code == 302
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config["system"]["hostname"] == "OfficeGateway"
    assert config["system"]["timezone"] == "Europe/Samara"
    assert calls[-1] == {
        "action": "system-settings",
        "hostname": "OfficeGateway",
        "timezone": "Europe/Samara",
    }
    assert (tmp_path / "run" / "network-apply.request").exists()


def test_system_page_places_flush_button_in_ram_logs_card(tmp_path):
    _, client, _, _ = _client(tmp_path)
    page = client.get("/system").get_data(as_text=True)
    password_heading = page.index("<h2>Пароль администратора</h2>")
    maintenance_heading = page.index("<h2>Обслуживание</h2>")
    logs_heading = page.index("<h2>Журналы в RAM</h2>")
    settings_grid_start = page.rfind('<section class="grid two">', 0, password_heading)
    settings_grid_end = page.index("</section>", settings_grid_start)
    settings_grid = page[settings_grid_start:settings_grid_end]
    assert password_heading < maintenance_heading < settings_grid_end
    assert "<h2>Обслуживание</h2>" in settings_grid
    assert logs_heading > settings_grid_end
    assert page.rfind('<article class="card ram-logs-card">') > settings_grid_end

    logs_card = page.split('<h2>Журналы в RAM</h2>', 1)[1].split("</article>", 1)[0]
    maintenance_card = page.split('<h2>Обслуживание</h2>', 1)[1].split("</article>", 1)[0]

    note = "Текущие журналы хранятся в оперативной памяти и удаляться при перезагрузке."
    button = "Сохранить логи и журнал звонков диск"
    assert logs_card.index(note) < logs_card.index(button)
    assert 'name="action" value="flush"' in logs_card
    assert button not in maintenance_card


def test_shutdown_reports_helper_errors(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    def fail(_payload):
        raise GatewayError("Выключение отклонено.")
    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", fail)
    response = client.post("/system", data={
        "csrf_token": _csrf(client, "/system"),
        "action": "shutdown",
        "confirm_shutdown": "SHUTDOWN",
    }, follow_redirects=True)
    assert "Выключение отклонено." in response.get_data(as_text=True)


def test_reboot_requires_confirmation_and_uses_privileged_helper(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    calls = []

    def control(payload):
        if payload["action"] == "update-status":
            return {"configured": False}
        calls.append(payload)
        return {}

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", control)
    csrf = _csrf(client, "/system")
    response = client.post("/system", data={
        "csrf_token": csrf, "action": "reboot", "confirm_reboot": "reboot",
    }, follow_redirects=True)
    assert "Введите REBOOT для подтверждения." in response.get_data(as_text=True)
    assert calls == []

    response = client.post("/system", data={
        "csrf_token": csrf, "action": "reboot", "confirm_reboot": "REBOOT",
    }, follow_redirects=True)
    assert "Запрос на перезагрузку отправлен." in response.get_data(as_text=True)
    assert calls == [{"action": "reboot"}]


def test_reboot_reports_helper_errors(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)

    def control(payload):
        if payload["action"] == "reboot":
            raise GatewayError("Перезагрузка отклонена.")
        return {"configured": False}

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", control)
    response = client.post("/system", data={
        "csrf_token": _csrf(client, "/system"),
        "action": "reboot",
        "confirm_reboot": "REBOOT",
    }, follow_redirects=True)
    assert "Перезагрузка отклонена." in response.get_data(as_text=True)


def test_os_update_button_uses_privileged_helper_and_is_red(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    calls = []

    def control(payload):
        if payload["action"] == "update-status":
            return {"configured": False}
        calls.append(payload)
        return {}

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", control)
    page = client.get("/system").get_data(as_text=True)
    assert '<button class="danger" type="submit">Обновить ОС</button>' in page
    response = client.post(
        "/system",
        data={"csrf_token": _csrf(client, "/system"), "action": "os-update"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "Обновление ОС и пакетов запущено." in response.get_data(as_text=True)
    assert calls == [{"action": "os-update"}]


def test_update_button_starts_and_confirms_through_privileged_helper(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    calls = []
    state = {"configured": True, "pending": False}

    def control(payload):
        if payload["action"] == "update-status":
            return state
        calls.append(payload)
        return {}

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", control)
    page = client.get("/system").get_data(as_text=True)
    assert ">Обновить ПО</button>" in page
    assert "disabled>Обновить ПО</button>" not in page
    response = client.post("/system", data={"csrf_token": _csrf(client, "/system"), "action": "update"})
    assert response.status_code == 302
    state["pending"] = True
    assert "Подтвердить обновление" in client.get("/system").get_data(as_text=True)
    client.post("/system", data={"csrf_token": _csrf(client, "/system"), "action": "update-confirm"})
    assert calls == [{"action": "update"}, {"action": "update-confirm"}]


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ("main", "Обновление ПО"),
        ("dev", "Обновление ПО (ветка dev)"),
        ("feature/test", "Обновление ПО (ветка feature/test)"),
        (None, "Обновление ПО"),
    ],
)
def test_system_page_shows_update_branch(tmp_path, monkeypatch, branch, expected):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"], "security_control",
        lambda _payload: {"configured": branch is not None, "branch": branch},
    )
    page = client.get("/system").get_data(as_text=True)
    assert f'<h3 id="update-heading">{expected}</h3>' in page


def test_update_status_and_action_endpoints_return_json(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    calls = []

    def control(payload):
        if payload["action"] == "update-status":
            return {"configured": True, "pending": False, "running": True}
        calls.append(payload)
        return {}

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", control)
    status = client.get("/system/update-status")
    assert status.status_code == 200
    assert status.get_json()["running"] is True

    response = client.post(
        "/system/update-action",
        data={"csrf_token": _csrf(client, "/system"), "action": "update"},
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True}
    assert calls == [{"action": "update"}]


def test_update_action_returns_when_no_update_is_needed(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"],
        "security_control",
        lambda _payload: {"unchanged": True, "message": "Обновление не требуется."},
    )

    response = client.post(
        "/system/update-action",
        data={"csrf_token": _csrf(client, "/system"), "action": "update"},
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "ok": True,
        "unchanged": True,
        "message": "Обновление не требуется.",
    }


def test_update_action_endpoint_reports_errors_as_json(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)

    def fail(_payload):
        raise GatewayError("Источник обновлений не настроен.")

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control", fail)
    response = client.post(
        "/system/update-action",
        data={"csrf_token": _csrf(client, "/system"), "action": "update"},
    )

    assert response.status_code == 400
    assert response.get_json() == {"error": "Источник обновлений не настроен."}


def test_update_button_is_disabled_when_source_not_configured(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "security_control",
                        lambda _payload: {"configured": False, "pending": False,
                                          "configuration_error": "Некорректная ветка."})
    page = client.get("/system").get_data(as_text=True)
    assert "Некорректная ветка." in page
    assert 'disabled>Обновить ПО</button>' in page


def test_update_button_is_disabled_without_changing_its_label(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"],
        "security_control",
        lambda _payload: {
            "configured": True,
            "pending": False,
            "running": True,
        },
    )

    page = client.get("/system").get_data(as_text=True)

    assert 'disabled>Обновить ПО</button>' in page
    assert "Обновление выполняется…" not in page


def test_update_button_stays_visible_while_pending_update_checks_services(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"],
        "security_control",
        lambda _payload: {
            "configured": True,
            "pending": True,
            "running": True,
        },
    )

    page = client.get("/system").get_data(as_text=True)
    update_form = re.search(r'<form id="update-form"[^>]*>', page)
    confirm_form = re.search(r'<form id="update-confirm-form"[^>]*>', page)

    assert update_form is not None and "hidden" not in update_form.group()
    assert confirm_form is not None and "hidden" in confirm_form.group()
    assert 'disabled>Обновить ПО</button>' in page


def test_system_page_shows_update_success_date(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    revision = "5f4dac41c668492f4502b62d8ab2ac0b1dad2fdb"
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"], "security_control",
        lambda _payload: {"configured": True, "pending": False,
                          "message": "Успешное обновление 26-12-12  /  20:41:13",
                          "revision": revision,
                          "commit_url": f"https://github.com/sashaferrum/voipgate/commit/{revision}"},
    )
    page = client.get("/system").get_data(as_text=True)
    assert f'href="https://github.com/sashaferrum/voipgate/commit/{revision}"' in page
    assert '>Успешное обновление</a> 26-12-12  /  20:41:13</p>' in page
    assert 'id="update-commit"' not in page
    assert f">{revision}</a>" not in page
    assert "Системные изменения применяются без автоматического отката." not in page


@pytest.mark.parametrize(
    ("message", "commit_url", "expected"),
    [
        ("Успешное обновление 26-12-12 - Требуется перезагрузка",
         "https://github.com/sashaferrum/voipgate/commit/abc",
         ">Успешное обновление</a> 26-12-12 - Требуется перезагрузка</p>"),
        ("Подтвердите обновление в течение 15 минут.",
         "https://github.com/sashaferrum/voipgate/commit/abc",
         ">Подтвердите обновление в течение 15 минут.</a></p>"),
        ("Успешное обновление", "javascript:alert(1)",
         '>Успешное обновление</p>'),
        ("Обновление выполняется…", "",
         '>Обновление выполняется…</p>'),
    ],
)
def test_system_page_update_message_stays_in_one_paragraph(
    tmp_path, monkeypatch, message, commit_url, expected,
):
    app, client, _, _ = _client(tmp_path)
    monkeypatch.setattr(
        app.extensions["gsmgw_gateway"], "security_control",
        lambda _payload: {"configured": True, "message": message, "commit_url": commit_url},
    )
    page = client.get("/system").get_data(as_text=True)
    assert expected in page
    assert 'id="update-commit"' not in page


def test_backup_restores_hardware_and_administrator(tmp_path):
    _, client, config_path, secrets_dir = _client(tmp_path)
    hardware_path = config_path.parent / "hardware.yaml"
    original_hardware = (ROOT / "hardware.yaml").read_bytes()
    hardware_path.write_bytes(original_hardware)
    original_admin = (secrets_dir / "admin.json").read_bytes()
    original_session_key = (secrets_dir / "web-session.key").read_bytes()

    backup = client.get("/backup").data
    with tarfile.open(fileobj=io.BytesIO(backup), mode="r:gz") as archive:
        assert {"hardware.yaml", "secrets/admin.json", "secrets/web-session.key"} <= set(
            archive.getnames()
        )

    hardware_path.write_bytes(b"# changed\n" + original_hardware)
    initialize_admin(secrets_dir, "another-password-long-enough")
    (secrets_dir / "web-session.key").write_bytes(b"changed")
    response = client.post(
        "/backup",
        data={"csrf_token": _csrf(client, "/system"), "backup": (io.BytesIO(backup), "backup.tar.gz")},
    )
    assert response.status_code == 302
    assert hardware_path.read_bytes() == original_hardware
    assert (secrets_dir / "admin.json").read_bytes() == original_admin
    assert (secrets_dir / "web-session.key").read_bytes() == original_session_key


def test_backup_rejects_invalid_hardware_before_changing_data(tmp_path):
    _, client, config_path, secrets_dir = _client(tmp_path)
    original_admin = (secrets_dir / "admin.json").read_bytes()
    archive_data = io.BytesIO()
    with tarfile.open(fileobj=archive_data, mode="w:gz") as archive:
        for name, content in (
            ("config.yaml", config_path.read_bytes()),
            ("hardware.yaml", b"invalid: true\n"),
            ("secrets/admin.json", b'{"password_hash": "different"}'),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    response = client.post(
        "/backup",
        data={
            "csrf_token": _csrf(client, "/system"),
            "backup": (io.BytesIO(archive_data.getvalue()), "backup.tar.gz"),
        },
        follow_redirects=True,
    )
    assert "Не удалось восстановить" in response.get_data(as_text=True)
    assert (secrets_dir / "admin.json").read_bytes() == original_admin


def test_backup_reports_network_apply_failure_without_undoing_restore(tmp_path, monkeypatch):
    app, client, _, secrets_dir = _client(tmp_path)
    original_admin = (secrets_dir / "admin.json").read_bytes()
    backup = client.get("/backup").data
    initialize_admin(secrets_dir, "another-password-long-enough")

    def fail_apply():
        raise OSError("network request failed")

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "request_network_apply", fail_apply)
    response = client.post(
        "/backup",
        data={"csrf_token": _csrf(client, "/system"), "backup": (io.BytesIO(backup), "backup.tar.gz")},
        follow_redirects=True,
    )
    assert "Конфигурация восстановлена, но запрос применения сети не отправлен" in response.get_data(as_text=True)
    assert (secrets_dir / "admin.json").read_bytes() == original_admin


def test_cdr_shows_runtime_records_after_archives(tmp_path):
    app, _, _, _ = _client(tmp_path)
    service = app.extensions["gsmgw_gateway"]
    service.cdr_dir.mkdir()
    (service.cdr_dir / "old.csv").write_text("old\n", encoding="utf-8")
    runtime = service.runtime_dir / "cdr-csv"
    runtime.mkdir(parents=True)
    (runtime / "Master.csv").write_text("new\n", encoding="utf-8")
    assert list(service.cdr_rows()) == [["old"], ["new"]]


def test_cdr_displays_readable_incoming_and_outgoing_calls(tmp_path):
    app, client, _, _ = _client(tmp_path)
    service = app.extensions["gsmgw_gateway"]
    runtime = service.runtime_dir / "cdr-csv"
    runtime.mkdir(parents=True)
    import csv
    outgoing = ["", "", "+79991234567", "gsmgw-user-1003", "", "PJSIP/1003-abc",
                "Quectel/modem2-abc", "Dial", "Quectel/modem2/+79991234567,60",
                "2026-12-11 14:00:00", "", "", "15", "8", "ANSWERED", "", "id"]
    incoming = ["", "+79990000000", "s", "gsmgw-in-modem1", "",
                "Quectel/modem1-abc", "PJSIP/1004-abc", "Dial", "PJSIP/1004,45",
                "2026-12-11 14:01:00", "", "", "2", "0", "NO ANSWER", "", "id"]
    with (runtime / "Master.csv").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows([outgoing, incoming])
    page = client.get("/cdr").get_data(as_text=True)
    assert all(value in page for value in ("Когда", "Кто", "Интерфейс", "Кому", "Результат",
                                           "2026-12-11 14:00:00", "1003", "+79991234567",
                                           "Модем 2", "Состоялся", "8 с", "Модем 1",
                                           "1004", "Нет ответа"))
    assert "Поле 1" not in page
    assert page.index("2026-12-11 14:01:00") < page.index("2026-12-11 14:00:00")
    assert list(service.cdr_rows()) == [outgoing, incoming]


def test_cdr_virtual_number_calls_and_filters(tmp_path):
    import csv

    app, client, _, _ = _client(tmp_path)
    runtime = app.extensions["gsmgw_gateway"].runtime_dir / "cdr-csv"
    runtime.mkdir(parents=True)
    calls = [
        ["", "+74951234567", "+79991234567", "gsmgw-user-1003", "", "PJSIP/1003-abc",
         "PJSIP/virtual1-def", "Dial", "PJSIP/+79991234567@virtual1,60",
         "2026-12-11 14:00:00", "", "", "15", "8", "ANSWERED", "", "id"],
        ["", "+74951234568", "s", "gsmgw-outbound", "", "PJSIP/1004-abc",
         "", "Dial", "PJSIP/79990000000@virtual2,60",
         "2026-12-11 14:01:00", "", "", "15", "0", "NO ANSWER", "", "id"],
        ["", "+79995555555", "s", "gsmgw-in-virtual2", "", "PJSIP/virtual2-abc",
         "PJSIP/1004-def", "Dial", "PJSIP/1003&PJSIP/1004,45",
         "2026-12-11 14:02:00", "", "", "15", "8", "ANSWERED", "", "id"],
    ]
    with (runtime / "Master.csv").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(calls)

    page = client.get("/cdr", query_string={"interface": "virtual1", "caller": "1003"}).get_data(as_text=True)
    assert "<td>1003</td><td>Виртуальный 1</td><td>+79991234567</td>" in page
    assert "+74951234567</td>" not in page
    page = client.get("/cdr", query_string={"interface": "virtual2"}).get_data(as_text=True)
    assert "<td>1004</td><td>Виртуальный 2</td><td>79990000000</td>" in page
    assert "<td>+79995555555</td><td>Виртуальный 2</td><td>1004</td>" in page
    assert page.count("<tr>") == 3


def test_cdr_filters_all_records_before_selecting_latest_100(tmp_path):
    import csv
    import gzip
    from datetime import timedelta

    app, client, _, _ = _client(tmp_path)
    service = app.extensions["gsmgw_gateway"]
    service.cdr_dir.mkdir()
    runtime = service.runtime_dir / "cdr-csv"
    runtime.mkdir(parents=True)

    def call(when, source, destination, interface):
        destination_channel = {
            "internal": "PJSIP/1004-abc",
            "modem1": "Quectel/modem1-abc",
            "modem2": "Quectel/modem2-abc",
        }[interface]
        return ["", source, destination, "gsmgw-user-1003", "", "PJSIP/1003-abc",
                destination_channel, "Dial", destination_channel, when.strftime("%Y-%m-%d %H:%M:%S"),
                "", "", "15", "8", "ANSWERED", "", "id"]

    start = datetime(2026, 1, 1)
    old = [call(start + timedelta(minutes=i), "1003", "1004", "internal") for i in range(120)]
    old[31][6] = ""
    old.append(call(start + timedelta(minutes=31, seconds=59), "1003", "1004", "internal"))
    new = [call(start + timedelta(days=1, minutes=i), "1005", "+79990000000", "modem2") for i in range(510)]
    with gzip.open(service.cdr_dir / "archive.csv.gz", "wt", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(reversed(old))
    with (runtime / "Master.csv").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(reversed(new))

    page = client.get("/cdr").get_data(as_text=True)
    assert page.count("<tr>") == 101
    assert "2026-01-02 08:29:00" in page
    assert "2026-01-02 06:49:00" not in page
    assert page.index("2026-01-02 08:29:00") < page.index("2026-01-02 08:28:00")

    page = client.get("/cdr", query_string={"caller": "1003", "callee": "1004", "interface": "internal"}).get_data(as_text=True)
    assert page.count("<tr>") == 101
    assert "2026-01-01 01:59:00" in page
    assert "2026-01-01 00:19:00" not in page
    assert "Внутренний" in page
    assert page.index("2026-01-01 01:59:00") < page.index("2026-01-01 01:58:00")

    page = client.get("/cdr", query_string={
        "date_from": "2026-01-01T00:30", "date_to": "2026-01-01T00:31",
        "caller": "1003", "callee": "1004", "interface": "internal",
    }).get_data(as_text=True)
    assert page.count("<tr>") == 4
    assert "2026-01-01 00:31:59" in page
    assert "2026-01-01 00:31:00" in page and "2026-01-01 00:30:00" in page
    assert "2026-01-01 00:29:00" not in page and "2026-01-01 00:32:00" not in page
    assert client.get("/cdr", query_string={"caller": "1004"}).get_data(as_text=True).count("<tr>") == 0
    assert client.get("/cdr", query_string={"interface": "modem1"}).get_data(as_text=True).count("<tr>") == 0


def test_cdr_rejects_invalid_date_filter(tmp_path):
    _, client, _, _ = _client(tmp_path)
    page = client.get("/cdr", query_string={"date_from": "invalid"}).get_data(as_text=True)
    assert "Некорректная дата или время" in page
    page = client.get("/cdr", query_string={
        "date_from": "2026-01-02T00:00", "date_to": "2026-01-01T00:00",
    }).get_data(as_text=True)
    assert "Начало периода позже его окончания" in page


def test_security_web_controls_and_reports_errors(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)
    service = app.extensions["gsmgw_gateway"]
    calls = []

    def control(payload):
        calls.append(payload)
        if payload["action"] == "status":
            return {"firewall": True, "fail2ban": False,
                    "settings": {"maxretry": 5, "findtime": 600, "bantime": 600}}
        if payload["action"] == "fail2ban":
            raise GatewayError("Служба недоступна")
        return {}

    monkeypatch.setattr(service, "security_control", control)
    page = client.get("/security").get_data(as_text=True)
    assert "Firewall" in page and "Fail2ban" in page and 'value="5"' in page
    csrf = _csrf(client, "/security")
    client.post("/security", data={"csrf_token": csrf, "action": "firewall", "enabled": "yes"})
    assert calls[-1] == {"action": "firewall", "enabled": True, "client": "127.0.0.1"}
    page = client.post("/security", data={"csrf_token": csrf, "action": "fail2ban", "enabled": "yes"},
                       follow_redirects=True).get_data(as_text=True)
    assert "Служба недоступна" in page
    client.post("/security", data={"csrf_token": csrf, "action": "settings",
                                   "maxretry": "10", "findtime": "600", "bantime": "120"})
    assert calls[-1]["values"] == {"maxretry": 10, "findtime": 600, "bantime": 120}


def test_route_labels_use_interface_type_not_fixed_names(tmp_path):
    ethernet = tmp_path / "end0"
    (ethernet / "device").mkdir(parents=True)
    (ethernet / "type").write_text("1")
    wireless = tmp_path / "wlp2s0"
    (wireless / "wireless").mkdir(parents=True)
    assert route_label("end0", tmp_path) == "Ethernet 0"
    assert route_label("wlp2s0", tmp_path) == "Wifi"
    assert route_label("vpn0", tmp_path) == "vpn0"


def test_status_shows_wifi_and_physical_ethernet_state(tmp_path, monkeypatch):
    interfaces = tmp_path / "net"
    wifi = interfaces / "wireless-test"
    (wifi / "wireless").mkdir(parents=True)
    (wifi / "flags").write_text("0x1003")
    p2p = interfaces / "p2p-test"
    (p2p / "wireless").mkdir(parents=True)
    (p2p / "flags").write_text("0x1002")
    ethernet = interfaces / "wired-test"
    (ethernet / "device").mkdir(parents=True)
    (ethernet / "type").write_text("1")
    (ethernet / "carrier").write_text("0")
    monkeypatch.setattr("gsmgw.web.services.NETWORK_CLASS_DIR", interfaces)
    calls = []

    def runner(args, **_kwargs):
        calls.append(args)
        if args == ["iw", "dev"]:
            output = (
                "phy#0\n\tInterface p2p-test\n\t\ttype P2P-client\n"
                "\tInterface wireless-test\n\t\ttype managed\n"
            )
        elif args[0] == "iw":
            output = (
                "Connected to 00:11:22:33:44:55 (on wireless-test)\n"
                "\tSSID: Test WiFi\n"
                "\tsignal: -67 dBm\n"
            )
        elif args[0] == "ip" and args[-1] == "wireless-test":
            output = "3: wireless-test inet 192.0.2.15/24 scope global dynamic\n"
        elif args[0] == "ip":
            output = ""
        else:
            output = "OK"
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, _, _ = _client(tmp_path, runner=runner)
    page = client.get("/").get_data(as_text=True)

    assert "<h2>Wifi</h2>" in page
    assert "Включено" in page
    assert "Test WiFi" in page
    assert 'aria-label="Уровень сигнала: 4 из 5"' in page
    assert "192.0.2.15" in page
    assert "<h2>Ethernet 0</h2>" in page
    assert "Отключено" in page
    assert "нет адреса" in page
    assert ["iw", "dev", "wireless-test", "link"] in calls
    assert all("p2p-test" not in call for call in calls)


def test_network_status_does_not_confuse_wifi_with_ethernet(tmp_path):
    wifi = tmp_path / "a-wifi"
    (wifi / "device").mkdir(parents=True)
    (wifi / "wireless").mkdir()
    (wifi / "type").write_text("1")
    (wifi / "flags").write_text("0x1003")
    (wifi / "carrier").write_text("1")
    ethernet = tmp_path / "z-ethernet"
    (ethernet / "device").mkdir(parents=True)
    (ethernet / "type").write_text("1")
    (ethernet / "carrier").write_text("0")

    def runner(args, **_kwargs):
        output = "Interface a-wifi\n\ttype managed\n" if args == ["iw", "dev"] else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    status = _network_status(runner, tmp_path)
    assert status["ethernet"]["link"] == "Отключено"
    (ethernet / "type").unlink()
    assert _network_status(runner, tmp_path)["ethernet"]["link"] == "нет адаптера"


def test_system_requests_fail2ban_journal(tmp_path):
    calls = []

    def runner(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "test log", "")

    _, client, _, _ = _client(tmp_path, runner=runner)
    assert "fail2ban.log" in client.get("/system").get_data(as_text=True)
    assert ["journalctl", "--boot", "--no-pager", "--reverse", "-n", "80", "-u", "fail2ban.service"] in calls


@pytest.mark.parametrize(
    ("contact_status", "expected"),
    [
        ("Unavail", "Зарегистрирован; проверка SIP не пройдена"),
        ("Unknown", "Зарегистрирован; состояние неизвестно"),
        ("Avail", "Доступен"),
    ],
)
def test_subscriber_contact_status_distinguishes_registration(contact_status, expected):
    subscribers = [{"extension": "1001", "name": "Анна", "enabled": True}]
    contacts = (
        "Contact: 1001/sip:1001@192.0.2.1:58688;transport=TLS "
        f"e754c7de2d {contact_status} nan\n"
    )
    assert _subscriber_statuses(subscribers, contacts, "")[0]["state"] == expected


def test_status_shows_compact_modem_watchdog_and_subscriber_details(tmp_path):
    commands = []

    def runner(args, **_kwargs):
        command = args[-1]
        commands.append(command)
        modem_states = {
            "quectel show device state modem1": (
                "State : Free\nGSM Registration Status : Registered, home network\n"
                "RSSI : 17, -79 dBm\nAccess technology : LTE\n"
            ),
            "quectel show device state modem2": (
                "State : Active 1\nGSM Registration Status : No service\n"
                "+CSQ: 9,99\nAccess technology : HSDPA and HSUPA\n"
            ),
        }
        output = modem_states.get(
            command,
            {
                "pjsip show contacts": (
                    "Contact: 1001/sip:1001@192.0.2.1:5061 1a2b Avail 27.1\n"
                    "Contact: 1002/sip:1002@192.0.2.2:5061 3c4d Avail 12.0\n"
                    "Contact: 1005/sip:1005@192.0.2.5:5061 5e6f Unavail nan\n"
                ),
                "core show channels concise": (
                    "PJSIP/1002-00000001!from-internal!1002!1!Up!AppDial!\n"
                ),
                "core show channels count": (
                    "2 active channels\n1 active call\n42 calls processed\n"
                ),
                "core show uptime seconds": "System uptime: 17521\nLast reload: 65",
            }.get(command, "OK"),
        )
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, config_path, _ = _client(tmp_path, runner=runner)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["subscribers"] = [
        {
            "extension": "1001",
            "name": "Анна",
            "enabled": True,
            "outgoing": "any",
            "comment": "",
        },
        {
            "extension": "1002",
            "name": "Борис",
            "enabled": True,
            "outgoing": "any",
            "comment": "",
        },
        {
            "extension": "1003",
            "name": "Вера",
            "enabled": False,
            "outgoing": "any",
            "comment": "",
        },
        {
            "extension": "1004",
            "name": "Глеб",
            "enabled": True,
            "outgoing": "any",
            "comment": "",
        },
        {
            "extension": "1005",
            "name": "Денис",
            "enabled": True,
            "outgoing": "any",
            "comment": "",
        },
    ]
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    runtime = tmp_path / "run"
    runtime.mkdir(exist_ok=True)
    (runtime / "watchdog.json").write_text(
        json.dumps(
            {
                "last_feed": "2026-01-01T00:00:00+00:00",
                "modems": {"modem1": True, "modem2": True},
                "health_checks": {
                    "status": "error",
                    "asterisk": {"status": "ok"},
                    "pjsip": {"status": "ok"},
                    "chan_pjsip": {"status": "ok"},
                    "chan_quectel": {"status": "ok"},
                    "tls": {"status": "ok"},
                    "resources": {"status": "ok"},
                    "modems": {
                        "modem1": {"status": "error"},
                        "modem2": {"status": "ok"},
                    },
                },
                "recovery": {"action": ["power_modem", "modem1"]},
            }
        ),
        encoding="utf-8",
    )
    page = client.get("/").get_data(as_text=True)

    assert "Модем 1" in page
    assert "Включён" in page
    assert "Свободен" in page
    assert "зарегистрирован" in page
    assert "LTE" in page
    assert 'aria-label="Уровень сигнала: 3 из 5"' in page
    assert "3/5" not in page
    assert "Модем 2" in page
    assert "Включён" in page
    assert "Занят" in page
    assert "3G" in page
    assert re.search(r"Модем 2</td>\s*<td>\s*<span[^>]*>\s*ОК", page)
    assert "Узел" in page
    assert "Восстановление" in page
    assert "Анна" in page and "Доступен" in page


    assert "Борис" in page
    assert "Глеб" in page and "Не зарегистрирован" in page
    assert "Вера" in page and "Отключён" in page
    assert re.search(r"Денис</td>\s*<td>Зарегистрирован; проверка SIP не пройдена</td>", page)
    assert "Обнаруженные модемы USB" not in page
    assert "State : Free" not in page
    system_card = page.split("<h2>Система</h2>", 1)[1].split("</article>", 1)[0]
    for label, key, value in (
        ("Каналы", "asterisk-channels", "2"),
        ("Вызовы сейчас", "asterisk-calls", "1"),
        ("Вызовы всего", "asterisk-processed", "42"),
    ):
        assert f'<dt>{label}</dt><dd data-live="{key}">{value}</dd>' in system_card
    live_keys = re.findall(r'data-live="([^"]+)"', page)
    assert len(live_keys) == len(set(live_keys))
    assert {
        "modem1-signal",
        "modem2-signal",
        "virtual1-number",
        "virtual1-registration",
        "virtual1-state",
        "virtual2-number",
        "virtual2-registration",
        "virtual2-state",
        "wifi-signal",
        "watchdog-rows",
        "watchdog-alerts",
        "asterisk-errors",
        "subscribers",
    } <= set(live_keys)
    assert 'data-status-error="false"' in page
    assert "window.location.reload" not in page
    assert "Работа Asterisk" not in page
    assert "Конфиг перечитан" not in page
    assert "Последнее кормление" not in page
    assert "2026-01-01T00:00:00+00:00" not in page
    assert "<h2>Активные вызовы</h2>" not in page
    assert "<h2>Работа Asterisk</h2>" not in page
    assert "quectel show device state modem1" in commands
    assert "quectel show device state modem2" in commands
    assert "core show channels concise" in commands
    assert "System uptime:" not in page
    modem_page = client.get("/modems").get_data(as_text=True)
    assert '<pre class="modem-driver" data-live="modem1-driver">State : Free' in modem_page
    assert '<pre class="modem-driver" data-live="modem2-driver">State : Active 1' in modem_page
    assert 'data-refresh-ok="true"' in modem_page
    assert "Обновить статус" not in modem_page
    assert "Уровень RX" not in modem_page
    assert 'name="action" value="gain"' not in modem_page
    assert "const refreshInterval = 3000" in modem_page
    assert "window.location.reload" not in modem_page


def test_virtual_number_status_distinguishes_registration_busy_and_unavailable():
    virtual_numbers = {
        "virtual1": {
            "enabled": True,
            "connection": "registration",
            "number": "+74951234567",
        },
        "virtual2": {
            "enabled": True,
            "connection": "ip_auth",
            "number": "+74957654321",
        },
    }

    states = _virtual_number_statuses(
        virtual_numbers,
        "virtual1-registration/sip:provider.example 1000 Registered\n",
        "Contact: virtual1/sip:provider.example 1a2b Avail 12.0\n"
        "Contact: virtual2/sip:provider.example 3c4d Unavail 12.0\n",
        "PJSIP/+74951234567@virtual1-00000001!gsmgw-outbound!s!1!Up!Dial!\n",
    )

    assert states["virtual1"] == {
        "enabled": "Включена",
        "registration": "Зарегистрирована",
        "call_state": "Занята",
        "number": "+74951234567",
    }
    assert states["virtual2"]["registration"] == "IP-аутентификация"
    assert states["virtual2"]["call_state"] == "Недоступна"

    disabled_states = _virtual_number_statuses(
        {
            "virtual1": {"enabled": False},
            "virtual2": {"enabled": False},
        },
        None,
        None,
        None,
    )
    assert disabled_states["virtual1"]["enabled"] == "Выключена"
    assert disabled_states["virtual2"]["enabled"] == "Выключена"


def test_status_reports_unrecognized_asterisk_metrics(tmp_path):
    def runner(args, **_kwargs):
        output = {
            "core show channels count": "0 active channels\nunexpected output",
            "core show uptime seconds": "System uptime: 5\nLast reload: 1",
        }.get(args[-1], "OK")
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, _, _ = _client(tmp_path, runner=runner)
    page = client.get("/").get_data(as_text=True)

    assert '<dt>Каналы</dt><dd data-live="asterisk-channels">0</dd>' in page
    assert '<dt>Вызовы сейчас</dt><dd data-live="asterisk-calls">недоступно</dd>' in page
    assert "Не удалось распознать показатель Asterisk: активные вызовы." in page


def test_status_reports_asterisk_connection_errors(tmp_path):
    _, client, _, _ = _client(tmp_path)
    page = client.get("/").get_data(as_text=True)

    assert '<dt>Каналы</dt><dd data-live="asterisk-channels">недоступно</dd>' in page
    assert "Unable to connect to remote Asterisk" in page


def test_status_shows_last_full_flush_time(tmp_path):
    _, client, config_path, _ = _client(tmp_path)
    marker = config_path.parent / "logs" / "last-full-flush"

    page = client.get("/").get_data(as_text=True)
    assert '<dd data-live="system-last-flush">нет данных</dd>' in page
    marker.parent.mkdir()
    marker.write_text(str(int(datetime(2026, 12, 11, 21, 30, 5).timestamp())), encoding="ascii")
    page = client.get("/").get_data(as_text=True)
    assert '<dt>Логи → SD</dt><dd data-live="system-last-flush">26-12-11 / 21:30:05</dd>' in page
    marker.write_text("invalid", encoding="ascii")
    page = client.get("/").get_data(as_text=True)
    assert '<dd data-live="system-last-flush">недоступно</dd>' in page


def test_status_hides_errors_for_removed_asterisk_uptime(tmp_path):
    def runner(args, **_kwargs):
        if args[-1] == "core show uptime seconds":
            return subprocess.CompletedProcess(args, 1, "", "uptime error")
        output = "0 active channels\n0 active calls\n2 calls processed\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, _, _ = _client(tmp_path, runner=runner)
    page = client.get("/").get_data(as_text=True)
    assert '<dt>Вызовы всего</dt><dd data-live="asterisk-processed">2</dd>' in page
    assert "uptime error" not in page


def test_status_error_remains_available_for_live_refresh(tmp_path, monkeypatch):
    app, client, _, _ = _client(tmp_path)

    def fail():
        raise GatewayError("Ошибка конфигурации")

    monkeypatch.setattr(app.extensions["gsmgw_gateway"], "load_config", fail)
    page = client.get("/").get_data(as_text=True)
    assert 'data-status-error="true"' in page
    assert 'data-live="status-error">Ошибка конфигурации</div>' in page


def test_status_does_not_report_disconnected_subscribers_when_asterisk_fails(tmp_path):
    _, client, config_path, _ = _client(tmp_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["subscribers"] = [{
        "extension": "1001", "name": "Анна", "enabled": True,
        "outgoing": "any", "comment": "",
    }]
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")

    page = client.get("/").get_data(as_text=True)
    assert "Анна" in page
    assert "Нет данных" in page
    assert "Не зарегистрирован" not in page


def test_stale_watchdog_status_is_reported_as_failure(tmp_path):
    app, client, _, _ = _client(tmp_path)
    runtime = app.extensions["gsmgw_gateway"].runtime_dir
    runtime.mkdir(exist_ok=True)
    watchdog = runtime / "watchdog.json"
    watchdog.write_text('{"last_feed": "old"}', encoding="utf-8")
    old = time.time() - 60
    os.utime(watchdog, (old, old))

    page = client.get("/").get_data(as_text=True)
    assert "Watchdog" in page
    assert "Отказ" in page


def test_uninitialized_modem_does_not_show_stale_signal():
    summary = _modem_summary("State: Not initialized\nRSSI: 0, -113 dBm\n", True)
    assert summary["call_state"] == "Недоступен"
    assert summary["signal_level"] is None


@pytest.mark.parametrize("rssi,level", [(0, 1), (11, 2)])
def test_active_call_shows_reported_signal_and_3g(rssi, level):
    summary = _modem_summary(
        f"State : Active 1\nGSM Registration Status : Unknown\n"
        f"RSSI : {rssi}, -91 dBm\nAccess technology : HSDPA and HSUPA\n",
        True,
    )
    assert summary["call_state"] == "Занят"
    assert summary["registration"] == "нет данных"
    assert summary["network"] == "3G"
    assert summary["signal_level"] == level


def test_active_state_with_unknown_suffix_is_not_shown_as_busy():
    summary = _modem_summary("State: Active 1 error\nRSSI: 11, -91 dBm\n", True)
    assert summary["call_state"] == "Недоступен"
    assert summary["signal_level"] is None


def test_wifi_settings_store_password_without_rendering_it(tmp_path):
    _, client, config_path, secrets_dir = _client(tmp_path)
    csrf = _csrf(client, "/system")

    response = client.post(
        "/system",
        data={
            "csrf_token": csrf,
            "action": "wifi",
            "wifi_enabled": "yes",
            "wifi_ssid": "test network",
            "wifi_password": "valid-password",
        },
    )

    assert response.status_code == 302
    assert (secrets_dir / "wifi.psk").read_bytes() == b"valid-password"
    assert "valid-password" not in config_path.read_text(encoding="utf-8")
    assert (tmp_path / "run" / "network-apply.request").exists()
    assert "valid-password" not in client.get("/system").get_data(as_text=True)


def test_failed_asterisk_reload_rolls_back_runtime_and_config(tmp_path):
    config_path = tmp_path / "data" / "config.yaml"
    secrets_dir = tmp_path / "data" / "secrets"
    runtime = tmp_path / "run"
    config_path.parent.mkdir(parents=True)
    runtime.mkdir()
    asterisk_dir = runtime / "asterisk"
    asterisk_dir.mkdir()
    original_config = (ROOT / "config.yaml").read_bytes()
    config_path.write_bytes(original_config)
    (asterisk_dir / "pjsip.conf").write_text("old runtime\n", encoding="utf-8")
    calls = []

    def runner(args, **_kwargs):
        command = args[-1]
        calls.append(command)
        code = 1 if command == "dialplan reload" else 0
        return subprocess.CompletedProcess(args, code, "test output", "")

    gateway = Gateway(
        config_path,
        secrets_dir,
        runtime,
        asterisk_dir / "asterisk.conf",
        watchdog_socket=runtime / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=runner,
    )
    config = deepcopy(load_config(ROOT / "config.yaml"))

    try:
        gateway.save_config(config, {})
    except Exception as exc:
        assert "dialplan reload" in str(exc)
    else:
        raise AssertionError("Ожидалась ошибка перезагрузки dialplan")

    assert config_path.read_bytes() == original_config
    assert (asterisk_dir / "pjsip.conf").read_text(encoding="utf-8") == "old runtime\n"
    assert "module reload res_pjsip.so" in calls
    assert "module reload chan_quectel.so" in calls


def test_failed_config_backup_does_not_restore_unchanged_config(tmp_path, monkeypatch):
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_bytes((ROOT / "config.yaml").read_bytes())
    gateway = Gateway(
        config_path,
        tmp_path / "data" / "secrets",
        tmp_path / "run",
        tmp_path / "run" / "asterisk" / "asterisk.conf",
        watchdog_socket=tmp_path / "run" / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
    )
    writes = []
    original_write = gateway._atomic_write

    def fail_backup(path, contents, mode):
        writes.append(path.name)
        if ".bak" in path.name:
            raise PermissionError("read-only data directory")
        return original_write(path, contents, mode)

    monkeypatch.setattr(gateway, "_atomic_write", fail_backup)
    monkeypatch.setattr(gateway, "is_asterisk_running", lambda: False)

    with pytest.raises(GatewayError, match="read-only data directory") as error:
        gateway.save_config(deepcopy(load_config(config_path)), {})

    assert "ошибки отката" not in str(error.value)
    assert "config.yaml" not in writes
    assert config_path.read_bytes() == (ROOT / "config.yaml").read_bytes()


@pytest.mark.parametrize("restart_fails", [False, True])
def test_changing_tls_port_restarts_and_rolls_back_on_failure(tmp_path, monkeypatch, restart_fails):
    app, _, config_path, _ = _client(tmp_path)
    gateway = app.extensions["gsmgw_gateway"]
    original_config = config_path.read_bytes()
    runtime = gateway.asterisk_conf.parent
    runtime.mkdir(parents=True)
    (runtime / "pjsip.conf").write_text("old runtime\n", encoding="utf-8")
    config = deepcopy(load_config(config_path))
    old_port = config["sip"]["tls_port"]
    config["sip"]["tls_port"] = 15061
    ports = []
    monkeypatch.setattr(gateway, "is_asterisk_running", lambda: True)

    def restart(port):
        ports.append(port)
        assert yaml.safe_load(config_path.read_bytes())["sip"]["tls_port"] == port
        if restart_fails and port == 15061:
            raise GatewayError("не удалось запустить")

    monkeypatch.setattr(gateway, "restart_asterisk", restart)
    if restart_fails:
        with pytest.raises(GatewayError, match="не удалось запустить"):
            gateway.save_config(config, {})
        assert config_path.read_bytes() == original_config
        assert (runtime / "pjsip.conf").read_text(encoding="utf-8") == "old runtime\n"
        assert ports == [15061, old_port]
    else:
        gateway.save_config(config, {})
        assert ports == [15061]
        assert "bind=0.0.0.0:15061" in (runtime / "pjsip.conf").read_text(encoding="utf-8")


def test_restart_asterisk_checks_actual_tls_listener(tmp_path, monkeypatch):
    app, _, _, _ = _client(tmp_path)
    gateway = app.extensions["gsmgw_gateway"]
    calls = []
    monkeypatch.setattr(gateway, "security_control", lambda payload: calls.append(payload))
    monkeypatch.setattr(
        gateway, "asterisk_cli",
        lambda command: subprocess.CompletedProcess(
            command, 0, "Transport: transport-tls tls 0 0 0.0.0.0:15061\n", ""
        ),
    )
    gateway.restart_asterisk(15061)
    assert calls == [{"action": "restart-asterisk"}]


def test_saving_config_keeps_powered_off_modem_driver_stopped(tmp_path):
    config_path = tmp_path / "data" / "config.yaml"
    runtime = tmp_path / "run"
    asterisk_dir = runtime / "asterisk"
    config_path.parent.mkdir(parents=True)
    asterisk_dir.mkdir(parents=True)
    config_path.write_bytes((ROOT / "config.yaml").read_bytes())
    (config_path.parent / "modem-power.json").write_text(
        '{"modem1": false, "modem2": true}\n', encoding="utf-8"
    )
    gateway = Gateway(
        config_path,
        tmp_path / "data" / "secrets",
        runtime,
        asterisk_dir / "asterisk.conf",
        watchdog_socket=runtime / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, "", ""),
    )

    gateway.save_config(deepcopy(load_config(ROOT / "config.yaml")), {})

    states = [
        line for line in (asterisk_dir / "quectel.conf").read_text(encoding="utf-8").splitlines()
        if line.startswith("initstate=")
    ]
    assert states == ["initstate=stop", "initstate=start"]


def test_imei_checksum_validation():
    assert _valid_imei("490154203237518")
    assert not _valid_imei("490154203237519")
    assert not _valid_imei("49015420323751")


def test_power_off_stops_driver_first_and_restores_it_when_watchdog_fails(tmp_path):
    calls = []

    def runner(args, **_kwargs):
        calls.append(args[-1])
        output = "0 active channels\n" if args[-1] == "core show channels count" else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    gateway = Gateway(
        tmp_path / "config.yaml",
        tmp_path / "secrets",
        tmp_path / "run",
        tmp_path / "asterisk.conf",
        watchdog_socket=tmp_path / "missing.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=runner,
    )

    with pytest.raises(GatewayError):
        gateway.set_modem_power("modem1", "off")
    assert calls == [
        "core show channels count", "quectel stop now modem1", "quectel start modem1",
    ]


def test_modem_at_command_rejects_cli_separators(tmp_path):
    calls = []

    def runner(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "OK", "")

    gateway = Gateway(
        tmp_path / "config.yaml",
        tmp_path / "secrets",
        tmp_path / "run",
        tmp_path / "asterisk.conf",
        watchdog_socket=tmp_path / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=runner,
    )

    with pytest.raises(GatewayError, match="недопустимые символы"):
        gateway.modem_command("modem1", "AT; core restart now")
    assert calls == []


def test_modem_network_mode_preserves_at_quotes_and_does_not_claim_confirmation(tmp_path):
    calls = []

    def runner(args, **_kwargs):
        command = args[-1]
        calls.append(command)
        if command == "core show channels count":
            output = "0 active channels\n"
        elif command.startswith("quectel cmd"):
            output = '[modem2] \'AT+QCFG="nwscanmode",2\' AT command queued\n'
        else:
            output = ""
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, _, _ = _client(tmp_path, runner)
    page = client.get("/modems").get_data(as_text=True)
    assert '<option value="" selected disabled>Выберите режим</option>' in page
    response = client.post(
        "/modems/modem2/action",
        data={"csrf_token": _csrf(client, "/modems"), "action": "network", "mode": "3g"},
        follow_redirects=True,
    )

    assert 'quectel cmd modem2 AT+QCFG=\\"nwscanmode\\",2' in calls
    page = response.get_data(as_text=True)
    assert "не подтверждает применение" in page
    assert '<option value="" selected disabled>Выберите режим</option>' in page


def test_modem_network_mode_reports_rejected_queue_request(tmp_path):
    def runner(args, **_kwargs):
        output = "0 active channels" if args[-1] == "core show channels count" else "[modem2] Device not found"
        return subprocess.CompletedProcess(args, 0, output, "")

    _, client, _, _ = _client(tmp_path, runner)
    response = client.post(
        "/modems/modem2/action",
        data={"csrf_token": _csrf(client, "/modems"), "action": "network", "mode": "3g"},
        follow_redirects=True,
    )
    page = response.get_data(as_text=True)
    assert "Не удалось поставить AT-команду в очередь" in page
    assert "Команда смены режима сети отправлена" not in page


def test_modem_mutation_fails_closed_when_a_call_is_active(tmp_path):
    def runner(args, **_kwargs):
        return subprocess.CompletedProcess(args, 0, "1 active channel\n", "")

    gateway = Gateway(
        tmp_path / "config.yaml",
        tmp_path / "secrets",
        tmp_path / "run",
        tmp_path / "asterisk.conf",
        watchdog_socket=tmp_path / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=runner,
    )

    with pytest.raises(GatewayError, match="отсутствии активных вызовов"):
        gateway.ensure_idle()
