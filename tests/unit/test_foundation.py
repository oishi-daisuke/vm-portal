import sqlite3

import pytest
import yaml
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, FakePve, settings_for
from vm_portal import admin, auth
from vm_portal.app import COOKIE, create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings
from vm_portal.db import MAX_FAILED_LOGINS
from vm_portal.matrix import MatrixError, load_matrix
from vm_portal.pve import supports

MATRIX = REPO_ROOT / "docs" / "permission-matrix.yaml"


def write_matrix(tmp_path, data):
    path = tmp_path / "matrix.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


# パスワード
def test_password_hash_verifies_and_is_salted():
    first = auth.hash_password("a-long-password")
    assert auth.verify_password("a-long-password", first)
    assert not auth.verify_password("wrong", first)
    assert first != auth.hash_password("a-long-password")


# マトリクス
def test_repository_matrix_enables_only_step1_capabilities():
    matrix = load_matrix(MATRIX)
    expected = {"vm.list", "vm.status", "vm.power", "vm.console"}
    assert matrix.capabilities_for(["step1-operator"]) == expected
    # ステップ2と3は未承認のため、上位のロールでも有効にならない
    assert matrix.capabilities_for(["step3-manager"]) == expected


def test_unknown_role_gets_nothing():
    assert load_matrix(MATRIX).capabilities_for(["nope"]) == frozenset()


def test_matrix_rejects_circular_roles(tmp_path):
    path = write_matrix(tmp_path, {
        "pve_minimum": "9.2", "status": {"step1": "approved"}, "capabilities": {},
        "roles": {"a": {"includes": ["b"]}, "b": {"includes": ["a"]}},
    })
    with pytest.raises(MatrixError):
        load_matrix(path)


def test_matrix_rejects_undefined_capability(tmp_path):
    path = write_matrix(tmp_path, {
        "pve_minimum": "9.2", "status": {"step1": "approved"}, "capabilities": {},
        "roles": {"a": {"capabilities": ["vm.unknown"]}},
    })
    with pytest.raises(MatrixError):
        load_matrix(path)


# 設定
def test_settings_require_https_origin_and_hide_secret():
    env = {
        "PVE_API_URL": "https://pve:8006/", "PVE_TOKEN_ID": "id", "PVE_TOKEN_SECRET": "hidden-value",
        "PVE_CA_FILE": "ca.pem", "PORTAL_ORIGIN": "https://portal:8443", "PORTAL_DB": "x.sqlite3",
    }
    settings = Settings.from_env(env)
    assert settings.pve_api_url == "https://pve:8006"
    assert "hidden-value" not in repr(settings)
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "PORTAL_ORIGIN": "http://portal"})
    with pytest.raises(ConfigError):
        Settings.from_env({k: v for k, v in env.items() if k != "PVE_CA_FILE"})


# PVE のバージョン
@pytest.mark.parametrize("version,ok", [("9.2.25", True), ("9.2", True), ("10.1", True), ("9.1.9", False), ("8.4.18", False)])
def test_version_comparison(version, ok):
    assert supports(version, "9.2") is ok


def test_portal_refuses_to_start_on_old_pve(tmp_path, db):
    old = FakePve(version="9.1.9")
    app = create_app(settings_for(tmp_path), pve=old.client(), db=db)
    with pytest.raises(RuntimeError):
        with TestClient(app, base_url=ORIGIN):
            pass


# ログイン
def test_login_sets_hardened_cookie_and_me_works(client):
    response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(COOKIE)
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attribute.lower() in cookie.lower()
    me = client.get("/api/me")
    assert me.json()["username"] == "alice"
    assert me.json()["tenant"] == "tenant-a"
    assert me.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("username,password", [("alice", "wrong-password"), ("nobody", PASSWORD)])
def test_login_failure_is_uniform(client, username, password):
    response = client.post("/api/login", json={"username": username, "password": password})
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_credentials"}


def test_login_locks_after_repeated_failures(client):
    for _ in range(MAX_FAILED_LOGINS):
        client.post("/api/login", json={"username": "alice", "password": "wrong-password"})
    response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 401


def test_disabled_user_loses_session(client, db):
    client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    db.set_user_enabled("alice", False)
    assert client.get("/api/me").status_code == 401
    response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 401


def test_logout_invalidates_session(client):
    response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    token = response.cookies[COOKIE]
    assert client.post("/api/logout").status_code == 204
    client.cookies.set(COOKIE, token)
    assert client.get("/api/me").status_code == 401


def test_session_stored_only_as_hash(client, db):
    response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    token = response.cookies[COOKIE]
    assert db.session_user(token) is None
    assert db.session_user(auth.token_hash(token)).username == "alice"


def test_mutation_requires_matching_origin(app):
    with TestClient(app, base_url=ORIGIN) as test_client:
        body = {"username": "alice", "password": PASSWORD}
        assert test_client.post("/api/login", json=body).status_code == 403
        evil = {"Origin": "https://evil.example.invalid"}
        assert test_client.post("/api/login", json=body, headers=evil).status_code == 403


def test_validation_error_does_not_echo_input(client):
    response = client.post("/api/login", json={"username": "alice", "password": "x", "extra": "echo-me"})
    assert response.status_code == 400
    assert "echo-me" not in response.text


def test_security_headers_present(client):
    headers = client.get("/api/me").headers
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"


# 監査ログ
def test_login_is_audited(client, db):
    client.post("/api/login", json={"username": "alice", "password": "wrong-password"})
    client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert [(e["actor"], e["action"], e["result"]) for e in db.audit_entries()] == [
        ("alice", "login", "failed"), ("alice", "login", "ok"),
    ]


def test_audit_log_is_append_only(db):
    db.audit("alice", "login", "ok")
    with pytest.raises(sqlite3.IntegrityError):
        db._execute("DELETE FROM audit_log")
    with pytest.raises(sqlite3.IntegrityError):
        db._execute("UPDATE audit_log SET result = 'x'")


# 管理者用 CLI
def test_admin_cli_registers_and_audits(db, monkeypatch):
    matrix = load_matrix(MATRIX)
    admin.run(["tenant-add", "tenant-c"], db, matrix)
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "a-long-enough-password")
    admin.run(["user-add", "carol", "--tenant", "tenant-c", "--role", "step1-operator"], db, matrix)
    admin.run(["vm-assign", "9010", "--tenant", "tenant-c"], db, matrix)
    user = db.user_by_name("carol")
    assert user.roles == {"step1-operator"}
    assert db.owns_vm(user.tenant_id, 9010)
    assert db.audit_entries()[-1]["action"] == "vm-assign"
    admin.run(["vm-unassign", "9010"], db, matrix)
    assert not db.owns_vm(user.tenant_id, 9010)


def test_admin_cli_deletes_user_and_empty_tenant(db):
    matrix = load_matrix(MATRIX)
    # VM や利用者が残るテナントは削除できない
    with pytest.raises(sqlite3.IntegrityError):
        admin.run(["tenant-delete", "tenant-b"], db, matrix)
    admin.run(["user-delete", "bob"], db, matrix)
    admin.run(["vm-unassign", "9002"], db, matrix)
    admin.run(["tenant-delete", "tenant-b"], db, matrix)
    assert db.user_by_name("bob") is None
    assert db.tenant_id("tenant-b") is None


def test_admin_cli_rejects_unknown_role_and_short_password(db, monkeypatch):
    matrix = load_matrix(MATRIX)
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "a-long-enough-password")
    with pytest.raises(SystemExit):
        admin.run(["user-add", "x", "--tenant", "tenant-a", "--role", "root"], db, matrix)
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "short")
    with pytest.raises(SystemExit):
        admin.run(["user-add", "x", "--tenant", "tenant-a"], db, matrix)
    assert db.user_by_name("x") is None
