"""nftables の規則の生成と読み込み。実際の適用は検証環境のポータルで確かめる。"""
from pathlib import Path

import pytest

from vm_portal import firewall
from vm_portal.config import REPO_ROOT, ConfigError, Settings, parse_trusted_proxies

BASE_RULES = (REPO_ROOT / "deploy" / "vm-portal.nft").read_text(encoding="utf-8")


def test_no_proxy_keeps_base_rules_only():
    assert firewall.rules(()) == BASE_RULES
    assert "tcp dport 8443 drop" not in firewall.rules(())


def test_proxies_are_added_and_others_dropped_last():
    rules = firewall.rules(("192.0.2.0/24", "198.51.100.7/32", "2001:db8::/64"))
    added = rules.removeprefix(BASE_RULES).splitlines()
    assert added == [
        "add element inet vm_portal proxies_v4 { 192.0.2.0/24, 198.51.100.7/32 }",
        "add element inet vm_portal proxies_v6 { 2001:db8::/64 }",
        "add rule inet vm_portal input tcp dport 8443 drop",
    ]


def test_only_one_address_family():
    added = firewall.rules(("2001:db8::/64",)).removeprefix(BASE_RULES)
    assert "proxies_v4" not in added
    assert "proxies_v6" in added


def test_base_rules_check_proxies_before_per_source_limit():
    proxy_accept = BASE_RULES.index("ip saddr @proxies_v4 accept")
    proxy_limit = BASE_RULES.index("add @proxy_connections_v4")
    source_limit = BASE_RULES.index("add @sources_v4")
    assert proxy_limit < proxy_accept < source_limit


def test_main_loads_rules_through_stdin(monkeypatch):
    calls = []
    monkeypatch.setattr(firewall.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    firewall.main({"PORTAL_TRUSTED_PROXIES": "192.0.2.0/24"})
    (command,), options = calls[0]
    assert command == ["/usr/sbin/nft", "-f", "-"]
    assert options["check"] is True
    assert b"proxies_v4 { 192.0.2.0/24 }" in options["input"]


def test_main_refuses_invalid_range_without_loading(monkeypatch):
    monkeypatch.setattr(firewall.subprocess, "run", lambda *args, **kwargs: pytest.fail("読み込んではいけない"))
    with pytest.raises(ConfigError):
        firewall.main({"PORTAL_TRUSTED_PROXIES": "0.0.0.0/0"})


def test_service_loads_rules_through_firewall_module():
    service = (REPO_ROOT / "deploy" / "vm-portal.service").read_text(encoding="utf-8")
    assert "ExecStartPre=+/opt/vm-portal/venv/bin/python -m vm_portal.firewall" in service


def test_deploy_passes_trusted_proxies():
    script = Path(REPO_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    assert 'echo "PORTAL_TRUSTED_PROXIES=$(value PORTAL_TRUSTED_PROXIES)"' in script


# 設定
@pytest.mark.parametrize("value,expected", [
    ("", ()),
    ("  ", ()),
    ("192.0.2.1", ("192.0.2.1/32",)),
    ("192.0.2.0/24, 2001:db8::/64,", ("192.0.2.0/24", "2001:db8::/64")),
])
def test_trusted_proxies_are_normalized(value, expected):
    assert parse_trusted_proxies(value) == expected


@pytest.mark.parametrize("value", ["*", "0.0.0.0/0", "::/0", "proxy.example.invalid", "192.0.2.1/24", "192.0.2.0/33"])
def test_trusted_proxies_refuse_unsafe_values(value):
    with pytest.raises(ConfigError):
        parse_trusted_proxies(value)


ENV = {
    "PVE_API_URL": "https://pve:8006", "PVE_TOKEN_ID": "id", "PVE_TOKEN_SECRET": "secret",
    "PVE_CA_FILE": "ca.pem", "PORTAL_ORIGIN": "https://portal:8443", "PORTAL_DB": "x.sqlite3",
}


def test_settings_read_trusted_proxies():
    assert Settings.from_env(ENV).trusted_proxies == ()
    assert Settings.from_env({**ENV, "PORTAL_TRUSTED_PROXIES": "192.0.2.0/24"}).trusted_proxies == ("192.0.2.0/24",)


@pytest.mark.parametrize("value,expected", [
    ("https://Portal.Example.invalid", "https://portal.example.invalid"),
    ("https://portal.example.invalid:443/", "https://portal.example.invalid"),
    ("https://portal.example.invalid:8443", "https://portal.example.invalid:8443"),
    ("https://[2001:db8::1]:443", "https://[2001:db8::1]"),
])
def test_origin_matches_what_browsers_send(value, expected):
    assert Settings.from_env({**ENV, "PORTAL_ORIGIN": value}).origin == expected
