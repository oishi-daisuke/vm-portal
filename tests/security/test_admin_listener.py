"""管理者用の GUI を別のポートで待ち受ける設定（Issue #46 の 2 つ目の PR）。

利用者用のポートに管理者用の経路がないこと、管理者用のポートは許可した送信元と Origin だけを受け付けること、
nftables とデプロイの検証が同じ値を見ることを確かめる。
"""
import asyncio
import dataclasses
import os
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from vm_portal import __main__ as entry
from vm_portal import auth, firewall, totp
from vm_portal.admin_api import COOKIE as ADMIN_COOKIE
from vm_portal.app import COOKIE as USER_COOKIE
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings, parse_admin_gui

ADMIN = "root-admin"
ADMIN_PASSWORD = "admin-password-long-enough"
ADMIN_ORIGIN = "https://portal.example.invalid:9443"
ALLOWED = ("192.0.2.10", 50000)
DENIED = ("198.51.100.20", 50000)
BASE_ENV = {
    "PVE_API_URL": "https://pve.example.invalid:8006",
    "PVE_TOKEN_ID": "svc@pve!portal-vm",
    "PVE_TOKEN_SECRET": "secret",
    "PVE_CA_FILE": "unused",
    "PORTAL_ORIGIN": ORIGIN,
    "PORTAL_DB": "unused",
}
SEPARATE_ENV = {
    **BASE_ENV,
    "PORTAL_ADMIN_GUI": "separate-listener",
    "PORTAL_ADMIN_LISTEN": "192.0.2.1:9443",
    "PORTAL_ADMIN_ALLOWED_SOURCES": "192.0.2.0/24,2001:db8::/64",
    "PORTAL_ADMIN_ORIGIN": ADMIN_ORIGIN,
}


@pytest.fixture
def secret(db):
    value = totp.new_secret()
    db.add_admin(ADMIN, auth.hash_password(ADMIN_PASSWORD), value)
    return value


def separate_settings(tmp_path, **changes):
    return dataclasses.replace(
        settings_for(tmp_path),
        admin_gui="separate-listener",
        admin_listen_host="192.0.2.1",
        admin_listen_port=9443,
        admin_allowed_sources=("192.0.2.0/24", "2001:db8::/64"),
        admin_origin=ADMIN_ORIGIN,
        **changes,
    )


@pytest.fixture
def portal(tmp_path, fake_pve, db, secret):
    return create_app(separate_settings(tmp_path), pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())


@pytest.fixture
def user_web(portal):
    with TestClient(portal, base_url=ORIGIN, headers={"Origin": ORIGIN}) as test_client:
        yield test_client


def admin_client(portal, client=ALLOWED, origin=ADMIN_ORIGIN):
    headers = {"Origin": origin} if origin else {}
    return TestClient(portal.state.admin_site, base_url=ADMIN_ORIGIN, headers=headers, client=client)


@pytest.fixture
def admin_web(portal, user_web):
    # 利用者用のアプリを起動してから使う。両方が同じ DB を見る
    with admin_client(portal) as test_client:
        yield test_client


def code(secret, offset=0):
    return totp.code_at(secret, totp.current_step() + offset)


def login_body(secret, offset=0):
    return {"username": ADMIN, "password": ADMIN_PASSWORD, "code": code(secret, offset)}


# 設定
def test_separate_listener_settings_are_read():
    settings = Settings.from_env(SEPARATE_ENV)
    assert settings.admin_gui == "separate-listener"
    assert (settings.admin_listen_host, settings.admin_listen_port) == ("192.0.2.1", 9443)
    assert settings.admin_allowed_sources == ("192.0.2.0/24", "2001:db8::/64")
    assert settings.admin_origin == ADMIN_ORIGIN


@pytest.mark.parametrize("name", ["PORTAL_ADMIN_LISTEN", "PORTAL_ADMIN_ALLOWED_SOURCES", "PORTAL_ADMIN_ORIGIN"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_separate_listener_refuses_to_start_without_each_value(name, value):
    env = dict(SEPARATE_ENV)
    if value is None:
        del env[name]
    else:
        env[name] = value
    with pytest.raises(ConfigError, match=name):
        Settings.from_env(env)


@pytest.mark.parametrize("value,expected", [
    ("127.0.0.1:9443", ("127.0.0.1", 9443)),
    ("0.0.0.0:1024", ("0.0.0.0", 1024)),
    ("[::1]:65535", ("::1", 65535)),
    ("[2001:0DB8::1]:9443", ("2001:db8::1", 9443)),
])
def test_listen_address_is_normalized(value, expected):
    settings = Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_LISTEN": value})
    assert (settings.admin_listen_host, settings.admin_listen_port) == expected


@pytest.mark.parametrize("value", [
    # 名前は解決の結果で待ち受けるアドレスが変わる
    "localhost:9443", "admin.example.invalid:9443",
    # 利用者用のポートと同じ、特権が要るポート、範囲の外
    "192.0.2.1:8443", "192.0.2.1:443", "192.0.2.1:80", "192.0.2.1:0", "192.0.2.1:65536", "192.0.2.1:99999",
    # 形の違い
    "192.0.2.1", "9443", ":9443", "192.0.2.1:", "[192.0.2.1]:9443", "::1:9443", "[::ffff:192.0.2.1]:9443",
    "[fe80::1%eth0]:9443", "192.0.2.256:9443", "192.0.2.1:9443;id", "192.0.02.1:9443",
])
def test_bad_listen_address_is_refused(value):
    with pytest.raises(ConfigError, match="PORTAL_ADMIN_LISTEN"):
        Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_LISTEN": value})


@pytest.mark.parametrize("value,expected", [
    ("192.0.2.7", ("192.0.2.7/32",)),
    ("192.0.2.0/25,192.0.2.128/25,", ("192.0.2.0/24",)),
    ("2001:db8::/64,203.0.113.0/24", ("203.0.113.0/24", "2001:db8::/64")),
])
def test_allowed_sources_are_normalized(value, expected):
    settings = Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_ALLOWED_SOURCES": value})
    assert settings.admin_allowed_sources == expected


@pytest.mark.parametrize("value", [
    ",", "*", "admin.example.invalid", "192.0.2.1/24", "192.0.2.0/33", "::ffff:0:0/96", "fe80::%eth0/64",
    "192.0.2.0/24, 198.51.100.0/24", "192.0.2.0/24;id",
    "192.0.2.0/24,fe80::1%x }; add rule inet vm_portal input tcp dport 9443 accept; #",
])
def test_bad_allowed_sources_are_refused(value):
    with pytest.raises(ConfigError, match="PORTAL_ADMIN_ALLOWED_SOURCES"):
        Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_ALLOWED_SOURCES": value})


@pytest.mark.parametrize("value", ["http://portal.example.invalid:9443", "https://a.invalid/admin", "https://h.invalid;x"])
def test_bad_admin_origin_is_refused(value):
    with pytest.raises(ConfigError, match="PORTAL_ADMIN_ORIGIN"):
        Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_ORIGIN": value})


@pytest.mark.parametrize("value", [ORIGIN, ORIGIN + ":443", ORIGIN.upper().replace("HTTPS", "https")])
def test_admin_origin_must_differ_from_user_origin(value):
    # 同じ Origin では、利用者用の画面のスクリプトから管理者用の API を呼べる
    with pytest.raises(ConfigError, match="PORTAL_ADMIN_ORIGIN"):
        Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_ORIGIN": value})


@pytest.mark.parametrize("mode", ["off", "same-origin"])
def test_other_modes_do_not_listen_on_admin_port(mode):
    settings = Settings.from_env({**SEPARATE_ENV, "PORTAL_ADMIN_GUI": mode})
    assert settings.admin_gui == mode
    assert (settings.admin_listen_port, settings.admin_allowed_sources, settings.admin_origin) == (0, (), "")


# 利用者用のポート
def test_user_port_has_no_admin_routes(user_web, secret):
    for method, path in [("POST", "/admin/api/login"), ("GET", "/admin/api/me"), ("POST", "/admin/api/logout")]:
        response = user_web.request(method, path, json=login_body(secret))
        unknown = user_web.request(method, "/no-such-path/api/me", json=login_body(secret))
        # 存在しない経路と同じ応答にする
        assert (response.status_code, response.json()) == (unknown.status_code, unknown.json()), path
    assert ADMIN_COOKIE not in user_web.cookies


def test_user_port_mounts_only_static_files(portal):
    mounts = [route.name for route in portal.routes if getattr(route, "app", None) is not None and route.path == ""]
    assert "admin" not in [getattr(route, "name", None) for route in portal.routes]
    assert mounts in ([], ["static"])


def test_other_modes_create_no_admin_site(tmp_path, fake_pve, db):
    for mode in ("off", "same-origin"):
        settings = dataclasses.replace(settings_for(tmp_path), admin_gui=mode)
        app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
        assert not hasattr(app.state, "admin_site")


# 管理者用のポート
def test_admin_login_works_on_admin_port(admin_web, db, secret):
    response = admin_web.post("/admin/api/login", json=login_body(secret))
    assert response.status_code == 200
    assert response.json() == {"username": ADMIN}
    assert admin_web.get("/admin/api/me").json() == {"username": ADMIN}
    assert response.headers["Cache-Control"] == "no-store"
    assert "set-cookie" in response.headers
    assert response.headers["set-cookie"].startswith(f"{ADMIN_COOKIE}=")
    assert USER_COOKIE not in admin_web.cookies
    (record,) = [row for row in db.audit_entries() if row["action"] == "admin.login"]
    assert (record["actor"], record["result"], record["source_ip"]) == (f"admin:{ADMIN}", "ok", ALLOWED[0])


def test_admin_port_requires_login(admin_web):
    response = admin_web.get("/admin/api/me")
    assert (response.status_code, response.json()) == (401, {"error": "unauthenticated"})


@pytest.mark.parametrize("client", [
    DENIED, ("2001:db8:1::5", 50000), ("testclient", 50000), ("::ffff:198.51.100.20", 50000), ("fe80::1%eth0", 1),
])
def test_admin_port_refuses_sources_outside_allowed(portal, user_web, db, secret, client):
    with admin_client(portal, client=client) as web:
        for method, path in [("POST", "/admin/api/login"), ("GET", "/admin/api/me"), ("GET", "/"), ("GET", "/x")]:
            response = web.request(method, path, json=login_body(secret) if method == "POST" else None)
            assert (response.status_code, response.json()) == (403, {"error": "forbidden"}), path
            assert "set-cookie" not in response.headers
    # 拒否した要求は、ログインの試行として数えず、記録もしない
    assert not [row for row in db.audit_entries() if row["action"] == "admin.login"]


@pytest.mark.parametrize("client", [("2001:db8::5", 50000), ("::ffff:192.0.2.10", 50000)])
def test_admin_port_accepts_each_allowed_family(portal, user_web, secret, client):
    with admin_client(portal, client=client) as web:
        assert web.post("/admin/api/login", json=login_body(secret)).status_code == 200


def test_forwarded_headers_do_not_change_admin_source(portal, user_web, secret):
    with admin_client(portal, client=DENIED) as web:
        response = web.post(
            "/admin/api/login", json=login_body(secret),
            headers={"X-Forwarded-For": ALLOWED[0], "X-Real-IP": ALLOWED[0], "Forwarded": f"for={ALLOWED[0]}"},
        )
    assert response.status_code == 403


@pytest.mark.parametrize("origin", [None, ORIGIN, "https://evil.example.invalid", ADMIN_ORIGIN + "/", "null"])
def test_admin_port_requires_admin_origin(portal, user_web, secret, origin):
    with admin_client(portal, origin=origin) as web:
        response = web.post("/admin/api/login", json=login_body(secret))
        assert (response.status_code, response.json()) == (403, {"error": "forbidden"})
        assert "set-cookie" not in response.headers


def test_admin_port_logout_requires_admin_origin(admin_web, secret):
    assert admin_web.post("/admin/api/login", json=login_body(secret)).status_code == 200
    response = admin_web.post("/admin/api/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 403
    assert admin_web.get("/admin/api/me").status_code == 200


def test_admin_port_has_only_admin_routes(admin_web):
    for method, path in [("GET", "/"), ("GET", "/index.html"), ("POST", "/api/login"), ("GET", "/api/me"),
                         ("GET", "/api/vms"), ("GET", "/docs"), ("GET", "/openapi.json"), ("GET", "/admin/docs")]:
        response = admin_web.request(method, path, json={})
        assert response.status_code in (404, 405), path
        assert response.json() in ({"error": "not_found"}, {"error": "invalid_request"}), path


def test_admin_port_refuses_websocket(admin_web):
    with pytest.raises(Exception):
        with admin_web.websocket_connect("/api/console"):
            pass


def test_admin_port_headers_use_admin_origin(admin_web, secret):
    response = admin_web.get("/admin/api/me")
    policy = response.headers["Content-Security-Policy"]
    assert "connect-src 'self' wss://portal.example.invalid:9443;" in policy
    assert "frame-ancestors 'none'" in policy
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"


def test_admin_port_limits_body_size(admin_web):
    response = admin_web.post("/admin/api/login", content=b"x" * (64 * 1024), headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_admin_port_does_not_accept_user_session(user_web, admin_web):
    assert user_web.post("/api/login", json={"username": "alice", "password": PASSWORD}).status_code == 200
    assert user_web.get("/api/me").status_code == 200
    # Cookie はポートで分かれないので、同じ値が管理者用のポートにも送られる
    admin_web.cookies.set(USER_COOKIE, user_web.cookies[USER_COOKIE])
    response = admin_web.get("/admin/api/me")
    assert (response.status_code, response.json()) == (401, {"error": "unauthenticated"})
    admin_web.cookies.set(ADMIN_COOKIE, user_web.cookies[USER_COOKIE])
    assert admin_web.get("/admin/api/me").status_code == 401


def test_admin_session_is_not_a_user_session(user_web, admin_web, secret):
    assert admin_web.post("/admin/api/login", json=login_body(secret)).status_code == 200
    token = admin_web.cookies[ADMIN_COOKIE]
    user_web.cookies.set(ADMIN_COOKIE, token)
    user_web.cookies.set(USER_COOKIE, token)
    assert user_web.get("/api/me").status_code == 401


def test_admin_port_counts_failures_separately_from_user_port(user_web, admin_web, secret):
    for _ in range(auth.MAX_FAILED_LOGINS + 1):
        user_web.post("/api/login", json={"username": ADMIN, "password": "wrong-password"})
    assert admin_web.post("/admin/api/login", json=login_body(secret)).status_code == 200


# 起動
def test_admin_server_does_not_trust_forwarded_headers(portal, monkeypatch):
    monkeypatch.setenv("PORTAL_TLS_CERT", "cert.pem")
    monkeypatch.setenv("PORTAL_TLS_KEY", "key.pem")
    config = entry.admin_config(portal)
    assert config.app is portal.state.admin_site
    assert (config.host, config.port) == ("192.0.2.1", 9443)
    assert config.proxy_headers is False
    assert config.forwarded_allow_ips == []
    assert config.access_log is False
    assert config.server_header is False
    assert (config.ssl_certfile, config.ssl_keyfile) == ("cert.pem", "key.pem")


@pytest.mark.parametrize("mode", ["off", "same-origin"])
def test_other_modes_start_only_user_port(tmp_path, fake_pve, db, monkeypatch, mode):
    settings = dataclasses.replace(settings_for(tmp_path), admin_gui=mode)
    app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    calls = []
    monkeypatch.setattr(entry, "create_app", lambda: app)
    monkeypatch.setattr(entry.uvicorn, "run", lambda target, **options: calls.append((target, options)))
    monkeypatch.setattr(entry, "serve_all", lambda servers: pytest.fail("別のポートで待ち受けてはいけない"))
    monkeypatch.setenv("PORTAL_TLS_CERT", "cert.pem")
    monkeypatch.setenv("PORTAL_TLS_KEY", "key.pem")
    entry.main()
    ((target, options),) = calls
    assert target is app
    assert options["port"] == 8443


def test_separate_listener_starts_both_ports(portal, monkeypatch):
    started = []

    async def fake_serve_all(servers):
        started.extend(servers)

    monkeypatch.setattr(entry, "create_app", lambda: portal)
    monkeypatch.setattr(entry.uvicorn, "run", lambda *args, **kwargs: pytest.fail("両方のポートを起動する"))
    monkeypatch.setattr(entry, "serve_all", fake_serve_all)
    monkeypatch.setenv("PORTAL_TLS_CERT", "cert.pem")
    monkeypatch.setenv("PORTAL_TLS_KEY", "key.pem")
    entry.main()
    user, admin = started
    assert (user.config.app, user.config.port) == (portal, 8443)
    assert (admin.config.app, admin.config.port) == (portal.state.admin_site, 9443)
    assert admin.config.proxy_headers is False


class FakeServer:
    def __init__(self, finish_first=False):
        self.should_exit = False
        self.finish_first = finish_first

    async def serve(self):
        while not self.should_exit and not self.finish_first:
            await asyncio.sleep(0.01)


def test_serve_all_stops_every_port_when_one_stops(monkeypatch):
    loop_handlers = []
    monkeypatch.setattr(
        asyncio.AbstractEventLoop, "add_signal_handler", lambda self, sig, handler: loop_handlers.append(sig),
        raising=False,
    )
    servers = [FakeServer(), FakeServer(finish_first=True)]

    async def run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, handler: loop_handlers.append(sig))
        await asyncio.wait_for(entry.serve_all(servers), 5)

    asyncio.run(run())
    assert all(server.should_exit for server in servers)
    assert len(loop_handlers) == 2


# nftables
def test_firewall_opens_admin_port_only_to_allowed_sources():
    base = firewall.rules(())
    added = firewall.rules((), (9443, ("192.0.2.0/24", "2001:db8::/64"))).removeprefix(base).splitlines()
    assert added[-1] == "add rule inet vm_portal input tcp dport 9443 drop"
    assert "add element inet vm_portal admin_sources_v4 { 192.0.2.0/24 }" in added
    assert "add element inet vm_portal admin_sources_v6 { 2001:db8::/64 }" in added
    accepts = [line for line in added if line.endswith("accept")]
    assert accepts == [
        "add rule inet vm_portal input tcp dport 9443 ip saddr @admin_sources_v4 accept",
        "add rule inet vm_portal input tcp dport 9443 ip6 saddr @admin_sources_v6 accept",
    ]
    # 許可した送信元でも、同時接続の上限を超えたら落とす
    for version, family in ((4, "ip"), (6, "ip6")):
        limit = added.index(
            f"add rule inet vm_portal input tcp dport 9443 {family} saddr @admin_sources_v{version} ct state new "
            f"add @admin_connections_v{version} {{ {family} saddr ct count over 16 }} drop"
        )
        assert limit < added.index(accepts[version // 6])


def test_firewall_without_v6_sources_still_drops_v6():
    added = firewall.rules((), (9443, ("192.0.2.0/24",))).removeprefix(firewall.rules(())).splitlines()
    assert not [line for line in added if line.startswith("add element inet vm_portal admin_sources_v6")]
    assert added[-1] == "add rule inet vm_portal input tcp dport 9443 drop"


def test_firewall_keeps_proxy_rules_with_admin_port():
    added = firewall.rules(("192.0.2.0/24",), (9443, ("198.51.100.0/24",))).removeprefix(firewall.rules(()))
    assert "add rule inet vm_portal input tcp dport 8443 drop" in added
    assert "add rule inet vm_portal input tcp dport 9443 drop" in added


@pytest.mark.parametrize("mode", ["", "off", "same-origin"])
def test_firewall_main_adds_no_admin_rules_in_other_modes(monkeypatch, mode):
    calls = []
    monkeypatch.setattr(firewall.subprocess, "run", lambda *args, **kwargs: calls.append(kwargs["input"]))
    firewall.main({**SEPARATE_ENV, "PORTAL_ADMIN_GUI": mode})
    assert b"admin_sources" not in calls[0]
    assert calls[0] == firewall.rules(()).encode()


def test_firewall_main_loads_admin_rules(monkeypatch):
    calls = []
    monkeypatch.setattr(firewall.subprocess, "run", lambda *args, **kwargs: calls.append(kwargs["input"]))
    firewall.main(SEPARATE_ENV)
    assert b"add element inet vm_portal admin_sources_v4 { 192.0.2.0/24 }" in calls[0]
    assert b"tcp dport 9443 drop" in calls[0]


@pytest.mark.parametrize("change", [
    {"PORTAL_ADMIN_LISTEN": ""},
    {"PORTAL_ADMIN_ALLOWED_SOURCES": "192.0.2.0/24,fe80::1%x }; add rule inet vm_portal input tcp dport 9443 accept"},
    {"PORTAL_ADMIN_LISTEN": "192.0.2.1:8443"},
    {"PORTAL_ADMIN_GUI": "separate"},
])
def test_firewall_main_refuses_bad_admin_settings_without_loading(monkeypatch, change):
    monkeypatch.setattr(firewall.subprocess, "run", lambda *args, **kwargs: pytest.fail("読み込んではいけない"))
    with pytest.raises(ConfigError):
        firewall.main({**SEPARATE_ENV, **change})


def test_firewall_and_portal_read_the_same_settings():
    settings = Settings.from_env(SEPARATE_ENV)
    parsed = parse_admin_gui(SEPARATE_ENV)
    assert parsed["admin_listen_port"] == settings.admin_listen_port
    assert parsed["admin_allowed_sources"] == settings.admin_allowed_sources


# デプロイ
def deploy(tmp_path, lines):
    env_file = tmp_path / "deploy.env"
    env_file.write_text("PVE_API_URL=https://a:8006\nPORTAL_ADMIN_GUI=separate-listener\n" + lines, encoding="utf-8")
    return subprocess.run(
        ["bash", "scripts/deploy.sh"], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PORTAL_DEPLOY_ENV": env_file.as_posix()},
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash がありません")
@pytest.mark.parametrize("lines,name", [
    ("PORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24\n", "PORTAL_ADMIN_LISTEN"),
    ("PORTAL_ADMIN_LISTEN=$(id):9443\nPORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24\n", "PORTAL_ADMIN_LISTEN"),
    ("PORTAL_ADMIN_LISTEN=admin.invalid:9443\nPORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24\n", "PORTAL_ADMIN_LISTEN"),
    ("PORTAL_ADMIN_LISTEN=192.0.2.1:9443\n", "PORTAL_ADMIN_ALLOWED_SOURCES"),
    ("PORTAL_ADMIN_LISTEN=192.0.2.1:9443\nPORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24;id\n", "PORTAL_ADMIN_ALLOWED_SOURCES"),
    ("PORTAL_ADMIN_LISTEN=192.0.2.1:9443\nPORTAL_ADMIN_ALLOWED_SOURCES=`id`\n", "PORTAL_ADMIN_ALLOWED_SOURCES"),
    ("PORTAL_ADMIN_LISTEN=192.0.2.1:9443\nPORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24\nPORTAL_ADMIN_ORIGIN=https://a;id\n",
     "PORTAL_ADMIN_ORIGIN"),
    ("PORTAL_ADMIN_LISTEN=192.0.2.1:9443\nPORTAL_ADMIN_ALLOWED_SOURCES=192.0.2.0/24\nPORTAL_ADMIN_ORIGIN=https://$(id)\n",
     "PORTAL_ADMIN_ORIGIN"),
])
def test_deploy_refuses_bad_separate_listener_before_touching_anything(tmp_path, lines, name):
    result = deploy(tmp_path, lines)
    assert result.returncode == 1
    assert name in result.stderr


def test_deploy_writes_admin_settings_to_portal_env():
    script = (REPO_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    for line in ('echo "PORTAL_ADMIN_LISTEN=$ADMIN_LISTEN"', 'echo "PORTAL_ADMIN_ALLOWED_SOURCES=$ADMIN_SOURCES"',
                 'echo "PORTAL_ADMIN_ORIGIN=$ADMIN_ORIGIN"'):
        assert line in script
    # 検証は portal.env を書くより前に行う
    assert script.index("ADMIN_SOURCES=$(value") < script.index("git status --porcelain")


def test_env_example_lists_admin_listener_settings():
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    for name in ("PORTAL_ADMIN_LISTEN=", "PORTAL_ADMIN_ALLOWED_SOURCES=", "PORTAL_ADMIN_ORIGIN="):
        assert name in example
