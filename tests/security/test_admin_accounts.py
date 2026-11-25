"""管理者のアカウント、TOTP、ログインの API（Issue #46 の 1 つ目の PR）。

利用者と管理者のアカウント、セッション、Cookie が混ざらないこと、既定では経路がないことを確かめる。
"""
import dataclasses
import os
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from vm_portal import admin, admin_api, auth, totp
from vm_portal.app import COOKIE as USER_COOKIE
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings
from vm_portal.matrix import load_matrix

ADMIN = "root-admin"
ADMIN_PASSWORD = "admin-password-long-enough"
BASE_ENV = {
    "PVE_API_URL": "https://pve.example.invalid:8006",
    "PVE_TOKEN_ID": "svc@pve!portal-vm",
    "PVE_TOKEN_SECRET": "secret",
    "PVE_CA_FILE": "unused",
    "PORTAL_ORIGIN": ORIGIN,
    "PORTAL_DB": "unused",
}


@pytest.fixture
def secret(db):
    value = totp.new_secret()
    db.add_admin(ADMIN, auth.hash_password(ADMIN_PASSWORD), value)
    return value


@pytest.fixture
def admin_app(tmp_path, fake_pve, db, secret):
    settings = dataclasses.replace(settings_for(tmp_path), admin_gui="same-origin")
    return create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())


@pytest.fixture
def web(admin_app):
    with TestClient(admin_app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as test_client:
        yield test_client


class Clock:
    """管理者のセッションの時刻だけを進める。TOTP は実際の時刻で計算する。"""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


def code(secret, offset=0):
    return totp.code_at(secret, totp.current_step() + offset)


def admin_login(web, secret, password=ADMIN_PASSWORD, offset=0, username=ADMIN):
    return web.post(
        "/admin/api/login", json={"username": username, "password": password, "code": code(secret, offset)},
    )


# 既定と設定
def test_admin_routes_do_not_exist_by_default(client, db, secret):
    for method, path in [("POST", "/admin/api/login"), ("GET", "/admin/api/me"), ("POST", "/admin/api/logout")]:
        response = client.request(method, path, json={})
        assert response.status_code in (404, 405), path
    assert client.post(
        "/admin/api/login", json={"username": ADMIN, "password": ADMIN_PASSWORD, "code": code(secret)},
    ).status_code in (404, 405)


def test_admin_gui_setting_defaults_to_off():
    assert Settings.from_env(BASE_ENV).admin_gui == "off"
    assert Settings.from_env({**BASE_ENV, "PORTAL_ADMIN_GUI": "same-origin"}).admin_gui == "same-origin"


@pytest.mark.parametrize("value", ["on", "true", "Same-Origin", "same-origin;x", "separate-listener"])
def test_unknown_admin_gui_value_is_rejected(value):
    # separate-listener は別のポートで待ち受ける PR で受け付ける
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE_ENV, "PORTAL_ADMIN_GUI": value})


# deploy.sh は portal.env を書く前に値を確かめる。portal.env はポータルの検証より先にシェルで読まれる
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash がありません")
@pytest.mark.parametrize("value", ["on", "separate-listener", "$(id)", "`id`", "off;echo", "same-origin x", "Same-Origin"])
def test_deploy_refuses_bad_admin_gui_before_touching_anything(tmp_path, value):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(f"PVE_API_URL=https://a:8006\nPORTAL_ADMIN_GUI={value}\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "scripts/deploy.sh"], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PORTAL_DEPLOY_ENV": env_file.as_posix()},
    )
    assert result.returncode == 1
    assert "PORTAL_ADMIN_GUI" in result.stderr


# ログイン
def test_admin_login_sets_separate_hardened_cookie(web, db, secret):
    response = admin_login(web, secret)
    assert response.status_code == 200
    assert response.json() == {"username": ADMIN}
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{admin_api.COOKIE}=")
    for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=3600"):
        assert flag.lower() in cookie.lower()
    assert web.get("/admin/api/me").json() == {"username": ADMIN}
    assert web.get("/admin/api/me").headers["cache-control"] == "no-store"
    entry = db.audit_entries()[-1]
    assert (entry["actor"], entry["action"], entry["result"]) == (f"admin:{ADMIN}", "admin.login", "ok")


@pytest.mark.parametrize("change", ["password", "code", "username", "disabled"])
def test_admin_login_failure_is_uniform(web, db, secret, change):
    if change == "disabled":
        db.set_admin_enabled(ADMIN, False)
    response = admin_login(
        web, secret,
        password="wrong-password-xxxxxxxx" if change == "password" else ADMIN_PASSWORD,
        offset=5 if change == "code" else 0,
        username="nobody" if change == "username" else ADMIN,
    )
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_credentials"}
    assert "set-cookie" not in response.headers


def test_same_code_cannot_be_used_twice(web, secret):
    # 区切りの境目をまたいでも同じコードを送る
    body = {"username": ADMIN, "password": ADMIN_PASSWORD, "code": code(secret)}
    assert web.post("/admin/api/login", json=body).status_code == 200
    web.cookies.clear()
    assert web.post("/admin/api/login", json=body).status_code == 401


def test_admin_login_locks_after_repeated_failures(web, secret):
    for _ in range(auth.MAX_FAILED_LOGINS):
        assert admin_login(web, secret, password="wrong-password-xxxxxxxx").status_code == 401
    assert admin_login(web, secret).status_code == 401


def test_admin_and_user_lockouts_are_counted_separately(web, secret):
    for _ in range(auth.MAX_FAILED_LOGINS):
        web.post("/api/login", json={"username": ADMIN, "password": "wrong"})
    assert admin_login(web, secret).status_code == 200


@pytest.mark.parametrize("body", [
    {"username": ADMIN, "password": ADMIN_PASSWORD},
    {"username": ADMIN, "password": ADMIN_PASSWORD, "code": "12345"},
    {"username": ADMIN, "password": ADMIN_PASSWORD, "code": "abcdef"},
    {"username": ADMIN, "password": ADMIN_PASSWORD, "code": "123456", "tenant": "tenant-a"},
])
def test_admin_login_rejects_malformed_input(web, body):
    response = web.post("/admin/api/login", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}


def test_admin_login_requires_origin(admin_app, secret):
    with TestClient(admin_app, base_url=ORIGIN) as no_origin:
        response = no_origin.post(
            "/admin/api/login", json={"username": ADMIN, "password": ADMIN_PASSWORD, "code": code(secret)},
        )
    assert response.status_code == 403


# 利用者と管理者の分離
def test_user_credentials_do_not_work_for_admin(web):
    response = web.post("/admin/api/login", json={"username": "alice", "password": PASSWORD, "code": "000000"})
    assert response.status_code == 401


def test_admin_credentials_do_not_work_for_user(web):
    assert web.post("/api/login", json={"username": ADMIN, "password": ADMIN_PASSWORD}).status_code == 401


def test_admin_session_is_not_a_user_session(web, secret):
    assert admin_login(web, secret).status_code == 200
    assert web.get("/api/me").status_code == 401
    assert web.get("/api/vms").status_code == 401


def test_user_session_is_not_an_admin_session(web):
    assert web.post("/api/login", json={"username": "carol", "password": PASSWORD}).status_code == 200
    assert web.get("/api/me").status_code == 200
    assert web.get("/admin/api/me").status_code == 401
    assert web.post("/admin/api/logout").status_code == 401


def test_user_cookie_value_is_not_accepted_as_admin_cookie(web):
    response = web.post("/api/login", json={"username": "carol", "password": PASSWORD})
    token = response.cookies[USER_COOKIE]
    web.cookies.clear()
    web.cookies.set(admin_api.COOKIE, token)
    assert web.get("/admin/api/me").status_code == 401


def test_admin_session_is_stored_only_as_hash(web, db, secret):
    admin_login(web, secret)
    token = web.cookies[admin_api.COOKIE]
    conn = db._connect()
    try:
        rows = conn.execute("SELECT token_hash FROM admin_sessions").fetchall()
    finally:
        conn.close()
    assert [row["token_hash"] for row in rows] == [auth.token_hash(token)]


# セッションの期限
def test_idle_admin_session_expires(web, secret, monkeypatch):
    clock = Clock(1_000_000.0)
    monkeypatch.setattr(admin_api, "time", clock)
    assert admin_login(web, secret).status_code == 200
    clock.now += admin_api.IDLE_SECONDS - 1
    assert web.get("/admin/api/me").status_code == 200
    clock.now += admin_api.IDLE_SECONDS + 1
    assert web.get("/admin/api/me").status_code == 401
    clock.now -= admin_api.IDLE_SECONDS
    # 期限切れのセッションは削除され、時刻が戻っても使えない
    assert web.get("/admin/api/me").status_code == 401


def test_admin_session_ends_after_one_hour_even_when_active(web, secret, monkeypatch):
    clock = Clock(1_000_000.0)
    monkeypatch.setattr(admin_api, "time", clock)
    assert admin_login(web, secret).status_code == 200
    for _ in range(admin_api.SESSION_SECONDS // 600):
        clock.now += 600
        if clock.now >= 1_000_000.0 + admin_api.SESSION_SECONDS:
            break
        assert web.get("/admin/api/me").status_code == 200
    clock.now = 1_000_000.0 + admin_api.SESSION_SECONDS + 1
    assert web.get("/admin/api/me").status_code == 401


def test_logout_ends_admin_session(web, db, secret):
    admin_login(web, secret)
    token = web.cookies[admin_api.COOKIE]
    assert web.post("/admin/api/logout").status_code == 204
    web.cookies.set(admin_api.COOKIE, token)
    assert web.get("/admin/api/me").status_code == 401
    assert db.audit_entries()[-1]["action"] == "admin.logout"


@pytest.mark.parametrize("change", [
    lambda db: db.set_admin_enabled(ADMIN, False),
    lambda db: db.set_admin_password(ADMIN, auth.hash_password("another-long-password")),
    lambda db: db.set_admin_totp(ADMIN, totp.new_secret()),
    lambda db: db.delete_admin(ADMIN),
])
def test_account_changes_end_admin_sessions(web, db, secret, change):
    admin_login(web, secret)
    assert change(db) == 1
    assert web.get("/admin/api/me").status_code == 401


# 漏えい
def test_totp_secret_and_password_never_leave_the_server(web, db, secret):
    responses = [admin_login(web, secret), web.get("/admin/api/me"), web.post("/admin/api/logout")]
    responses.append(admin_login(web, secret, password="wrong-password-xxxxxxxx", offset=1))
    for response in responses:
        assert secret not in response.text
        assert ADMIN_PASSWORD not in response.text
    for entry in db.audit_entries():
        assert secret not in str(entry) and ADMIN_PASSWORD not in str(entry)


# CLI
@pytest.fixture
def matrix():
    return load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")


def test_cli_adds_admin_and_shows_totp_once(db, matrix, monkeypatch, capsys):
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: ADMIN_PASSWORD)
    admin.run(["admin-add", "ops-admin"], db, matrix, None)
    output = capsys.readouterr().out
    stored = db.admin_by_name("ops-admin")
    assert stored.totp_secret in output
    assert "otpauth://totp/vm-portal:ops-admin?" in output
    assert auth.verify_password(ADMIN_PASSWORD, stored.password_hash)
    for entry in db.audit_entries():
        assert stored.totp_secret not in str(entry) and ADMIN_PASSWORD not in str(entry)
    assert db.audit_entries()[-1]["target"] == "admin:ops-admin"
    # 管理者は利用者の表に入らない
    assert db.user_by_name("ops-admin") is None


@pytest.mark.parametrize(("name", "password"), [
    ("ops-admin", "short-password"),
    ("Ops Admin", ADMIN_PASSWORD),
    ("", ADMIN_PASSWORD),
    ("x" * 65, ADMIN_PASSWORD),
])
def test_cli_rejects_weak_admin(db, matrix, monkeypatch, name, password):
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: password)
    with pytest.raises(SystemExit):
        admin.run(["admin-add", name], db, matrix, None)
    assert db.admins() == []
    assert db.audit_entries()[-1]["result"] == "failed"


def test_cli_totp_reset_replaces_secret(db, matrix, secret, capsys):
    admin.run(["admin-totp-reset", ADMIN], db, matrix, None)
    new_secret = db.admin_by_name(ADMIN).totp_secret
    assert new_secret != secret
    assert new_secret in capsys.readouterr().out


def test_cli_manages_admins(db, matrix, secret, monkeypatch, capsys):
    admin.run(["admin-disable", ADMIN], db, matrix, None)
    assert not db.admin_by_name(ADMIN).enabled
    admin.run(["admin-enable", ADMIN], db, matrix, None)
    admin.run(["admin-list"], db, matrix, None)
    assert f"{ADMIN} enabled=True" in capsys.readouterr().out
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "another-long-password")
    admin.run(["admin-password", ADMIN], db, matrix, None)
    assert auth.verify_password("another-long-password", db.admin_by_name(ADMIN).password_hash)
    admin.run(["admin-delete", ADMIN], db, matrix, None)
    assert db.admin_by_name(ADMIN) is None
    with pytest.raises(SystemExit):
        admin.run(["admin-delete", ADMIN], db, matrix, None)
