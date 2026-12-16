from copy import deepcopy
from pathlib import Path

import pytest

from gsmgw.core.asterisk import generate_asterisk_configs
from gsmgw.core.config import ConfigError, load_config, validate_config
from gsmgw.core.routing import NumberRoutingError, normalize_number

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = ROOT / "tests" / "golden" / "asterisk"


def example_config():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["sip"]["external_address"] = "198.51.100.10"
    config["sip"]["local_net"] = "192.168.10.0/24"
    config["subscribers"] = [
        {
            "extension": "1001",
            "name": "Администратор",
            "enabled": True,
            "outgoing": "any",
            "comment": "",
        },
        {
            "extension": "1002",
            "name": "Тестовый абонент",
            "enabled": True,
            "outgoing": "modem2",
            "comment": "",
        },
    ]
    config["modems"]["modem1"]["incoming_subscribers"] = ["1001", "1002"]
    config["modems"]["modem2"]["incoming_subscribers"] = ["1002"]
    return config


def example_passwords():
    return {"1001": "a1b2c3d4e5f6g7h8i9j0", "1002": "k1l2m3n4o5p6q7r8s9t0"}


def test_generated_configs_match_golden_files():
    outputs = generate_asterisk_configs(example_config(), example_passwords())

    assert set(outputs) == {
        "pjsip.conf",
        "extensions.conf",
        "quectel.conf",
        "rtp.conf",
    }
    for filename, contents in outputs.items():
        assert contents == (GOLDEN_DIR / filename).read_text(encoding="utf-8")


def test_direct_public_address_does_not_add_nat_parameters():
    config = example_config()
    config["sip"]["external_address"] = None
    config["sip"]["local_net"] = None

    pjsip = generate_asterisk_configs(config, example_passwords())["pjsip.conf"]

    assert "external_signaling_address=" not in pjsip
    assert "external_media_address=" not in pjsip
    assert "local_net=" not in pjsip


@pytest.mark.parametrize("transport", ["udp", "tcp"])
def test_subscriber_reuses_registered_tls_transport_with_virtual_numbers(transport):
    config = example_config()
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        transport=transport,
        source_addresses=["203.0.113.10/32"],
    )
    pjsip = generate_asterisk_configs(
        config, example_passwords(), trunk_passwords={"virtual1": "provider-secret"}
    )["pjsip.conf"]

    for extension in ("1001", "1002"):
        endpoint = pjsip.split(f"[{extension}]\ntype=endpoint\n", 1)[1].split("\n[", 1)[0]
        assert "transport=" not in endpoint
        assert "rewrite_contact=yes" in endpoint
    assert "[transport-tls]\ntype=transport\nprotocol=tls" in pjsip
    assert f"[virtual1]\ntype=endpoint\ntransport=transport-{transport}\n" in pjsip
    for name in ("tls", transport):
        section = pjsip.split(f"[transport-{name}]\n", 1)[1].split("\n[", 1)[0]
        assert "allow_reload=no" in section


@pytest.mark.parametrize("transport", ["udp", "tcp"])
def test_nat_parameters_are_added_to_enabled_virtual_number_transport(transport):
    config = example_config()
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        transport=transport,
        source_addresses=["203.0.113.10/32"],
    )

    pjsip = generate_asterisk_configs(
        config,
        example_passwords(),
        trunk_passwords={"virtual1": "provider-secret"},
    )["pjsip.conf"]
    section = pjsip.split(f"[transport-{transport}]\n", 1)[1].split("\n[", 1)[0]

    assert "external_signaling_address=198.51.100.10" in section
    assert "external_signaling_port=5060" in section
    assert "external_media_address=198.51.100.10" in section
    assert "local_net=192.168.10.0/24" in section


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("+79991234567", "+79991234567"),
        ("79991234567", "+79991234567"),
        ("89991234567", "+79991234567"),
        ("112", "112"),
        ("+78001234567", "+78001234567"),
    ],
)
def test_normalizes_allowed_numbers(number, expected):
    routing = load_config(ROOT / "config.yaml")["routing"]

    assert normalize_number(number, routing) == expected


@pytest.mark.parametrize(
    "number",
    [
        "81079991234567",
        "0079991234567",
        "7999123456",
        "+78031234567",
        "+78091234567",
        "113",
    ],
)
def test_rejects_disallowed_numbers(number):
    routing = load_config(ROOT / "config.yaml")["routing"]

    with pytest.raises(NumberRoutingError):
        normalize_number(number, routing)


def test_incoming_timeout_is_optional_for_existing_configurations():
    config = example_config()
    config["routing"].pop("incoming_timeout")

    validate_config(config)
    outputs = generate_asterisk_configs(config, example_passwords())

    assert "Dial(PJSIP/1001&PJSIP/1002,45)" in outputs["extensions.conf"]


def test_internal_calls_target_only_enabled_subscribers():
    config = example_config()
    config["subscribers"][1]["enabled"] = False

    dialplan = generate_asterisk_configs(
        config, {"1001": example_passwords()["1001"]}
    )["extensions.conf"]

    assert "exten => 1001,1,Dial(PJSIP/1001,45)" in dialplan
    assert "exten => 1002,1,Dial(PJSIP/1002," not in dialplan
    assert "exten => _X.,1,Hangup(21)" in dialplan


def test_enabled_short_number_takes_priority_over_internal_extension():
    config = example_config()
    config["subscribers"][1]["extension"] = "112"
    config["modems"]["modem1"]["incoming_subscribers"] = ["1001", "112"]
    config["modems"]["modem2"]["incoming_subscribers"] = ["112"]
    passwords = {"1001": example_passwords()["1001"], "112": example_passwords()["1002"]}

    dialplan = generate_asterisk_configs(config, passwords)["extensions.conf"]

    assert dialplan.count("exten => 112,1,Gosub(gsmgw-outbound") == 2
    assert "exten => 112,1,Dial(PJSIP/112," not in dialplan

    config["routing"]["short_numbers"]["112"] = False
    dialplan = generate_asterisk_configs(config, passwords)["extensions.conf"]
    assert dialplan.count("exten => 112,1,Dial(PJSIP/112,45)") == 2


def test_generator_rejects_missing_or_weak_sip_passwords():
    config = example_config()

    with pytest.raises(ConfigError, match="включённых абонентов"):
        generate_asterisk_configs(config, {"1001": "a1b2c3d4e5f6g7h8i9j0"})
    with pytest.raises(ConfigError, match="не менее 20 символов"):
        generate_asterisk_configs(
            config,
            {"1001": "short", "1002": "k1l2m3n4o5p6q7r8s9t0"},
        )


def test_short_number_whitelist_cannot_bypass_phone_number_rules():
    config = example_config()
    config["routing"]["short_numbers"]["79991234567"] = True

    with pytest.raises(ConfigError, match="длиной 1–6 цифр"):
        validate_config(config)
    with pytest.raises(NumberRoutingError):
        normalize_number(
            "79991234567",
            {
                "short_numbers": {"79991234567": True},
                "blocked_prefixes": ["+7999"],
            },
        )


def test_dialplan_has_no_routing_to_disabled_modem():
    config = example_config()
    config["modems"]["modem2"]["enabled"] = False

    outputs = generate_asterisk_configs(config, example_passwords())

    assert "Dial(Quectel/modem2/" not in outputs["extensions.conf"]
    assert 'QUECTEL_STATUS(modem1)}" = "2"' in outputs["extensions.conf"]
    assert "initstate=stop" in outputs["quectel.conf"]


def test_virtual_number_registration_and_incoming_fanout_are_generated():
    config = example_config()
    line = config["virtual_numbers"]["virtual1"]
    line.update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        caller_id_header="pai",
        source_addresses=["203.0.113.10/32"],
        incoming_subscribers=["1001", "1002"],
    )
    config["subscribers"][0]["outgoing"] = "virtual1"

    outputs = generate_asterisk_configs(
        config,
        example_passwords(),
        trunk_passwords={"virtual1": "provider-secret"},
    )

    assert "[virtual1]\ntype=endpoint" in outputs["pjsip.conf"]
    assert "outbound_auth=virtual1-auth" in outputs["pjsip.conf"]
    assert "send_pai=yes" in outputs["pjsip.conf"]
    assert "type=registration" in outputs["pjsip.conf"]
    assert "client_uri=sip:account-1@sip.provider.example:5060" in outputs["pjsip.conf"]
    assert "match=203.0.113.10/32" in outputs["pjsip.conf"]
    assert "password=provider-secret" in outputs["pjsip.conf"]
    assert "Dial(PJSIP/1001&PJSIP/1002,45)" in outputs["extensions.conf"]
    assert "Dial(PJSIP/${GSMGW_DIALED}@virtual1,60)" in outputs["extensions.conf"]
    assert "Dial(Quectel/modem1/${GSMGW_NUMBER},60)" in outputs["extensions.conf"]


def test_ip_authenticated_virtual_number_uses_source_identification_without_registration():
    config = example_config()
    line = config["virtual_numbers"]["virtual2"]
    line.update(
        enabled=True,
        connection="ip_auth",
        server="sip.provider.example",
        number="74951234567",
        source_addresses=["203.0.113.0/24", "2001:db8::/32"],
    )

    pjsip = generate_asterisk_configs(
        config, example_passwords()
    )["pjsip.conf"]

    assert "[virtual2-registration]" not in pjsip
    assert "[virtual2-auth]" not in pjsip
    assert "[virtual2-identify]" in pjsip
    assert "match=203.0.113.0/24,2001:db8::/32" in pjsip


@pytest.mark.parametrize("connection", ["registration", "ip_auth"])
def test_virtual_number_incoming_caller_id_comes_from_provider(connection):
    config = example_config()
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        connection=connection,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        source_addresses=["203.0.113.10/32"],
    )

    outputs = generate_asterisk_configs(
        config, example_passwords(), trunk_passwords={"virtual1": "provider-secret"}
    )
    endpoint = outputs["pjsip.conf"].split(
        "[virtual1]\ntype=endpoint\n", 1
    )[1].split("\n[", 1)[0]

    assert "callerid=" not in endpoint
    assert "trust_id_inbound=yes" not in endpoint
    assert "Set(CALLERID(num)=+74951234567)" in outputs["extensions.conf"]
    assert 'callerid="Администратор" <1001>' in outputs["pjsip.conf"]


def test_virtual_number_number_formats_and_any_priority():
    config = example_config()
    line = config["virtual_numbers"]["virtual1"]
    line.update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="74951234567",
        source_addresses=["203.0.113.10/32"],
        number_format="trunk_8",
    )
    config["subscribers"][0]["outgoing"] = "any_virtual_first"

    outputs = generate_asterisk_configs(
        config, example_passwords(), trunk_passwords={"virtual1": "secret"}
    )
    dialplan = outputs["extensions.conf"]

    assert "Set(GSMGW_DIALED=8${GSMGW_NUMBER:2})" in dialplan
    assert dialplan.index("Gosub(gsmgw-trunk-availability,s,1(virtual1))") < dialplan.index(
        'GotoIf($["${QUECTEL_STATUS(modem1)}" = "2"]?dial_modem1)'
    )


def test_registration_password_is_required_only_for_registration_mode():
    config = example_config()
    line = config["virtual_numbers"]["virtual1"]
    line.update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        source_addresses=["203.0.113.10/32"],
    )

    with pytest.raises(ConfigError, match="trunk_passwords.virtual1"):
        generate_asterisk_configs(config, example_passwords())
