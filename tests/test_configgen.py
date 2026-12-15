from copy import deepcopy
from pathlib import Path

import yaml

from gsmgw.configgen import generate_runtime_configs
from gsmgw.core.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def test_generates_boot_configs_from_persisted_settings(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config = load_config(ROOT / "config.yaml")
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        source_addresses=["203.0.113.10/32"],
    )
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True),
        encoding="utf-8",
    )
    passwords_path = tmp_path / "secrets" / "sip-passwords.yaml"
    passwords_path.parent.mkdir()
    passwords_path.write_text("{}\n", encoding="utf-8")
    trunk_passwords_path = passwords_path.parent / "trunk-passwords.yaml"
    trunk_passwords_path.write_text("virtual1: provider-secret\n", encoding="utf-8")
    runtime_dir = tmp_path / "run" / "asterisk"
    monkeypatch.setattr("gsmgw.configgen.CONFIG_PATH", config_path)
    monkeypatch.setattr("gsmgw.configgen.PASSWORDS_PATH", passwords_path)
    monkeypatch.setattr(
        "gsmgw.configgen.TRUNK_PASSWORDS_PATH", trunk_passwords_path
    )
    monkeypatch.setattr("gsmgw.configgen.RUNTIME_DIR", runtime_dir)

    generate_runtime_configs()

    assert {
        path.name for path in runtime_dir.iterdir()
    } == {
        "asterisk.conf",
        "cdr.conf",
        "extensions.conf",
        "logger.conf",
        "modules.conf",
        "pjsip.conf",
        "quectel.conf",
        "rtp.conf",
    }
    assert "astetcdir => /run/gsmgw/asterisk" in (
        runtime_dir / "asterisk.conf"
    ).read_text(encoding="utf-8")
    asterisk_conf = (runtime_dir / "asterisk.conf").read_text(encoding="utf-8")
    assert "astdbdir => /run/gsmgw/astdb" in asterisk_conf
    assert "astspooldir => /run/gsmgw/spool" in asterisk_conf
    assert "astlogdir => /run/gsmgw" in asterisk_conf
    assert "nocolor = yes" in asterisk_conf
    assert "[csv]" in (runtime_dir / "cdr.conf").read_text(encoding="utf-8")
    assert "console => notice,warning,error,security" in (
        runtime_dir / "logger.conf"
    ).read_text(encoding="utf-8")
    assert "password=provider-secret" in (
        runtime_dir / "pjsip.conf"
    ).read_text(encoding="utf-8")
    for directory in ("astdb", "spool", "cdr-csv"):
        assert (runtime_dir.parent / directory).is_dir()


def test_manually_powered_off_modem_is_not_started_by_driver(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(load_config(ROOT / "config.yaml"), allow_unicode=True),
        encoding="utf-8",
    )
    (tmp_path / "modem-power.json").write_text(
        '{"modem1": false, "modem2": true}\n', encoding="utf-8"
    )
    passwords_path = tmp_path / "sip-passwords.yaml"
    passwords_path.write_text("{}\n", encoding="utf-8")
    runtime_dir = tmp_path / "run" / "asterisk"
    monkeypatch.setattr("gsmgw.configgen.CONFIG_PATH", config_path)
    monkeypatch.setattr("gsmgw.configgen.PASSWORDS_PATH", passwords_path)
    monkeypatch.setattr("gsmgw.configgen.RUNTIME_DIR", runtime_dir)

    generate_runtime_configs()

    states = [
        line for line in (runtime_dir / "quectel.conf").read_text(encoding="utf-8").splitlines()
        if line.startswith("initstate=")
    ]
    assert states == ["initstate=stop", "initstate=start"]
