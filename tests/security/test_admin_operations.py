"""管理者用の操作の API（Issue #46 の 3 つ目の PR）。

権限マトリクスで承認された操作だけが動くこと、CLI と同じ検証を通ること、監査ログに経路と管理者と送信元が残ること、
内部の名前とパスワードが応答に出ないことを確かめる。
"""
import dataclasses
import io
import json

import pytest
import yaml
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, fake_uuid, settings_for
from vm_portal import admin, auth, totp
from vm_portal.admin_api import COOKIE as ADMIN_COOKIE
from vm_portal.app import COOKIE as USER_COOKIE
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix

ADMIN = "root-admin"
ADMIN_PASSWORD = "admin-password-long-enough"
MATRIX_FILE = REPO_ROOT / "docs" / "permission-matrix.yaml"
MATRIX = load_matrix(MATRIX_FILE)
NEW_PASSWORD = "brand-new-password-1"
# 経路ごとの、正しい本文の例
ROUTES = {
    ("GET", "/admin/api/tenants"): ("admin.tenant.list", None),
    ("POST", "/admin/api/tenants"): ("admin.tenant.add", {"name": "tenant-c"}),
    ("POST", "/admin/api/tenants/delete"): ("admin.tenant.delete", {"name": "tenant-c", "confirm_name": "tenant-c"}),
    ("POST", "/admin/api/tenants/mode"): ("admin.tenant.mode", {"tenant": "tenant-a", "mode": 1}),
    ("POST", "/admin/api/tenants/range"): ("admin.tenant.range", {"tenant": "tenant-a", "vmid_min": 9000, "vmid_max": 9010}),
    ("POST", "/admin/api/tenants/quota"): (
        "admin.tenant.quota", {"tenant": "tenant-a", "vms": 2, "memory_mb": 4096, "disk_gb": 64},
    ),
    ("GET", "/admin/api/users"): ("admin.user.list", None),
    ("POST", "/admin/api/users"): (
        "admin.user.add", {"username": "dave", "tenant": "tenant-a", "roles": ["step1-operator"], "password": NEW_PASSWORD},
    ),
    ("POST", "/admin/api/users/roles"): ("admin.user.roles", {"username": "alice", "roles": ["step1-operator"]}),
    ("POST", "/admin/api/users/enabled"): ("admin.user.enabled", {"username": "alice", "enabled": True}),
    ("POST", "/admin/api/users/delete"): ("admin.user.delete", {"username": "norole", "confirm_name": "norole"}),
    ("POST", "/admin/api/users/password"): ("admin.user.password", {"username": "alice", "password": NEW_PASSWORD}),
    ("GET", "/admin/api/vms"): ("admin.vm.list", None),
    ("POST", "/admin/api/vms/assign"): ("admin.vm.assign", {"vmid": 9001, "tenant": "tenant-a"}),
    ("POST", "/admin/api/vms/unassign"): ("admin.vm.unassign", {"vmid": 9004}),
}


@pytest.fixture
def secret(db):
    value = totp.new_secret()
    db.add_admin(ADMIN, auth.hash_password(ADMIN_PASSWORD), value)
    return value


def make_app(tmp_path, fake_pve, db, **changes):
    settings = dataclasses.replace(settings_for(tmp_path), admin_gui="same-origin", **changes)
    return create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())


@pytest.fixture
def admin_app(tmp_path, fake_pve, db, secret):
    return make_app(tmp_path, fake_pve, db)


def admin_login(web, secret):
    response = web.post("/admin/api/login", json={
        "username": ADMIN, "password": ADMIN_PASSWORD, "code": totp.code_at(secret, totp.current_step()),
    })
    assert response.status_code == 200
    return web


@pytest.fixture
def anonymous(admin_app):
    with TestClient(admin_app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as web:
        yield web


@pytest.fixture
def web(anonymous, secret):
    return admin_login(anonymous, secret)


def audits(db, action):
    return [entry for entry in db.audit_entries() if entry["action"] == action]


def rejected(response):
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"] == "rejected"
    return body["message"]


def assert_no_internal_names(text):
    for secret in (SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, "vmbr-secret", "internal-tag", "password_hash",
                   "portal-vm", "svc@pve", fake_uuid(9001), "smbios", "UPID"):
        assert secret not in text, secret


# マトリクスと経路の対応
def admin_operation_routes(app):
    admin_app = next(route.app for route in app.routes if getattr(route, "name", None) == "admin")
    found = []
    for route in admin_app.routes:
        # include_router の経路は、元のルーターの下にある
        found += route.original_router.routes if hasattr(route, "original_router") else [route]
    assert all(isinstance(route, APIRoute) for route in found)
    return found


def test_every_admin_route_declares_an_approved_operation(admin_app):
    declared = {}
    for route in admin_operation_routes(admin_app):
        name = (route.openapi_extra or {}).get("x-admin-operation")
        if name is None:
            # 認証の経路だけは操作を宣言しない
            assert route.path in {"/api/login", "/api/logout", "/api/me"}, route.path
            continue
        for method in route.methods:
            declared[(method, "/admin" + route.path)] = name
    assert declared == {key: value[0] for key, value in ROUTES.items()}
    assert set(declared.values()) == MATRIX.admin_operations


def test_matrix_operations_are_approved_and_separate_from_roles():
    data = yaml.safe_load(MATRIX_FILE.read_text(encoding="utf-8"))
    assert data["status"]["admin"] == "approved"
    assert len(MATRIX.admin_operations) == 15
    # 利用者のロールに管理者の操作は入らない
    assert not MATRIX.all_capabilities() & MATRIX.admin_operations
    assert not set(data["capabilities"]) & MATRIX.admin_operations


@pytest.mark.parametrize("status", ["proposed", None])
def test_unapproved_operations_do_not_exist(tmp_path, fake_pve, db, secret, status):
    data = yaml.safe_load(MATRIX_FILE.read_text(encoding="utf-8"))
    if status is None:
        del data["status"]["admin"]
    else:
        data["status"]["admin"] = status
    matrix_file = tmp_path / "matrix.yaml"
    matrix_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert load_matrix(matrix_file).admin_operations == frozenset()
    app = make_app(tmp_path, fake_pve, db, matrix_file=str(matrix_file))
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as web:
        admin_login(web, secret)
        for (method, path), (_name, body) in ROUTES.items():
            response = web.request(method, path, json=body)
            assert (response.status_code, response.json()) == (404, {"error": "not_found"}), path
    assert not [entry for entry in db.audit_entries() if entry["actor"].startswith("admin:") and entry["action"] != "admin.login"]


def test_unknown_operation_name_in_matrix_is_rejected(tmp_path):
    data = yaml.safe_load(MATRIX_FILE.read_text(encoding="utf-8"))
    data["admin_operations"]["tenant.wipe"] = {}
    matrix_file = tmp_path / "matrix.yaml"
    matrix_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(Exception, match="admin_operations"):
        load_matrix(matrix_file)


def test_cli_only_operations_have_no_route(web):
    for method, path in [
        ("POST", "/admin/api/networks"), ("POST", "/admin/api/isos"), ("POST", "/admin/api/admins"),
        ("POST", "/admin/api/tenants/mode/all"), ("POST", "/admin/api/vms/9001/operation-clear"),
        ("POST", "/admin/api/backups/purge"), ("POST", "/admin/api/desktops"), ("GET", "/admin/api/audit"),
    ]:
        assert web.request(method, path, json={}).status_code in (404, 405), path


def test_off_has_no_operation_routes(client, db, secret):
    for (method, path), (_name, body) in ROUTES.items():
        assert client.request(method, path, json=body).status_code in (404, 405), path


# 認証
def test_operations_require_admin_login(anonymous, db):
    for (method, path), (_name, body) in ROUTES.items():
        response = anonymous.request(method, path, json=body)
        assert (response.status_code, response.json()) == (401, {"error": "unauthenticated"}), path
    assert db.tenant_id("tenant-c") is None


def test_user_session_cannot_call_operations(admin_app, db):
    with TestClient(admin_app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as web:
        assert web.post("/api/login", json={"username": "alice", "password": PASSWORD}).status_code == 200
        web.cookies.set(ADMIN_COOKIE, web.cookies[USER_COOKIE])
        for (method, path), (_name, body) in ROUTES.items():
            assert web.request(method, path, json=body).status_code == 401, path


def test_operations_require_origin(admin_app, secret, db):
    with TestClient(admin_app, base_url=ORIGIN) as web:
        web.headers["Origin"] = ORIGIN
        admin_login(web, secret)
        for origin in (None, "https://evil.example.invalid"):
            if origin is None:
                del web.headers["Origin"]
            else:
                web.headers["Origin"] = origin
            response = web.post("/admin/api/tenants", json={"name": "tenant-c"})
            assert response.status_code == 403
    assert db.tenant_id("tenant-c") is None


def test_disabled_admin_loses_access(web, db):
    db.set_admin_enabled(ADMIN, False)
    assert web.get("/admin/api/tenants").status_code == 401


# 一覧
def test_tenant_list_has_only_portal_values(web, db):
    db.set_tenant_range("tenant-a", 9000, 9099)
    response = web.get("/admin/api/tenants")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    tenants = {tenant["name"]: tenant for tenant in response.json()}
    assert set(tenants) == {"tenant-a", "tenant-b"}
    assert tenants["tenant-a"] == {
        "name": "tenant-a", "mode": 1, "vmid_min": 9000, "vmid_max": 9099,
        "quota": {"vms": 0, "memory_mb": 0, "disk_gb": 0, "backup_gb": None}, "users": 3, "vms": 3,
    }
    assert_no_internal_names(response.text)


def test_user_list_has_no_password_hash(web, db):
    response = web.get("/admin/api/users")
    users = {user["username"]: user for user in response.json()}
    assert set(users) == {"alice", "bob", "norole", "carol"}
    assert users["alice"] == {
        "username": "alice", "tenant": "tenant-a", "roles": ["step1-operator"], "enabled": True, "desktop": False,
    }
    assert_no_internal_names(response.text)
    assert "scrypt" not in response.text


def test_vm_list_has_no_internal_names(web, db):
    response = web.get("/admin/api/vms")
    assert response.json() == [
        {"vmid": 9001, "tenant": "tenant-a", "origin": "assigned", "busy": False},
        {"vmid": 9002, "tenant": "tenant-b", "origin": "assigned", "busy": False},
        {"vmid": 9003, "tenant": "tenant-a", "origin": "assigned", "busy": False},
        {"vmid": 9004, "tenant": "tenant-a", "origin": "assigned", "busy": False},
    ]
    assert_no_internal_names(response.text)


def test_reads_are_not_audited(web, db):
    before = len(db.audit_entries())
    for path in ("/admin/api/tenants", "/admin/api/users", "/admin/api/vms"):
        assert web.get(path).status_code == 200
    assert len(db.audit_entries()) == before


# テナント
def test_tenant_add_is_audited_with_route_admin_and_source(web, db):
    response = web.post("/admin/api/tenants", json={"name": "tenant-c"})
    assert (response.status_code, response.json()) == (200, {"notices": []})
    assert db.tenant_id("tenant-c") is not None
    entries = audits(db, "tenant-add")
    assert [(e["actor"], e["result"]) for e in entries] == [(f"admin:{ADMIN}", "requested"), (f"admin:{ADMIN}", "ok")]
    # TestClient の接続元はアドレスではないので記録されない。アドレスの記録は separate-listener のテストで見る
    assert [e["source_ip"] for e in entries] == [None, None]
    assert entries[1]["tenant"] == "tenant-c"


def test_duplicate_tenant_is_conflict(web, db):
    response = web.post("/admin/api/tenants", json={"name": "tenant-a"})
    assert (response.status_code, response.json()) == (409, {"error": "conflict"})
    assert [e["result"] for e in audits(db, "tenant-add")] == ["requested", "failed"]


@pytest.mark.parametrize("name", ["", "Tenant", "-a", "a b", "a/b", "<script>", "a" * 64, "テナント"])
def test_new_tenant_name_is_allowlisted(web, db, name):
    response = web.post("/admin/api/tenants", json={"name": name})
    assert (response.status_code, response.json()) == (400, {"error": "invalid_request"})
    assert not audits(db, "tenant-add")


def test_tenant_delete_requires_matching_confirmation(web, db):
    db.add_tenant("tenant-c")
    message = rejected(web.post("/admin/api/tenants/delete", json={"name": "tenant-c", "confirm_name": "tenant-a"}))
    assert "一致しません" in message
    assert db.tenant_id("tenant-c") is not None
    assert web.post("/admin/api/tenants/delete", json={"name": "tenant-c", "confirm_name": "tenant-c"}).status_code == 200
    assert db.tenant_id("tenant-c") is None


def test_tenant_with_users_is_not_deleted(web, db):
    response = web.post("/admin/api/tenants/delete", json={"name": "tenant-a", "confirm_name": "tenant-a"})
    assert response.status_code == 409
    assert db.tenant_id("tenant-a") is not None


def test_missing_tenant_is_rejected_like_cli(web):
    message = rejected(web.post("/admin/api/tenants/delete", json={"name": "nothing", "confirm_name": "nothing"}))
    assert message == "対象がありません: nothing"


def test_raising_mode_checks_token_privileges_first(web, db, fake_pve):
    message = rejected(web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 2}))
    assert "PVE トークンの権限が足りません" in message
    assert "VM.Allocate" in message
    assert next(t for t in db.tenants() if t["name"] == "tenant-a")["mode"] == 1
    assert_no_internal_names(message)


def test_raising_mode_succeeds_with_privileges(web, db, fake_pve):
    fake_pve.token_privilege_names = sorted(MATRIX.privileges_for_mode(2))
    response = web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 2})
    assert response.status_code == 200, response.text
    assert next(t for t in db.tenants() if t["name"] == "tenant-a")["mode"] == 2
    assert audits(db, "tenant-mode")[-1]["result"] == "mode=2"


def test_raising_to_mode_3_checks_ha_token(web, db, fake_pve):
    fake_pve.token_privilege_names = sorted(MATRIX.privileges_for_mode(3))
    fake_pve.ha_held = {}
    message = rejected(web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 3}))
    assert "portal-ha トークンの権限が足りません" in message
    assert next(t for t in db.tenants() if t["name"] == "tenant-a")["mode"] == 1


def test_unapproved_mode_is_rejected(web, db):
    message = rejected(web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 4}))
    assert "承認されていません" in message


def test_lowering_mode_returns_notices_without_pve_details(web, db, fake_pve):
    db.set_tenant_mode("tenant-a", 2)
    fake_pve.permissions_error = True
    response = web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 1})
    assert response.status_code == 200
    assert response.json()["notices"] == ["注意: PVE トークンの権限を確認できませんでした"]
    assert_no_internal_names(response.text)


def test_pve_failure_is_upstream_error_without_details(web, db, fake_pve):
    fake_pve.permissions_error = True
    response = web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": 2})
    assert (response.status_code, response.json()) == (502, {"error": "upstream_unavailable"})
    assert [e["result"] for e in audits(db, "tenant-mode")] == ["requested", "failed"]


@pytest.mark.parametrize("mode", ["2", 2.0, True, -1, 10, None])
def test_mode_must_be_a_plain_integer(web, mode):
    response = web.post("/admin/api/tenants/mode", json={"tenant": "tenant-a", "mode": mode})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}


def test_range_rejects_overlap_and_foreign_vms(web, db):
    db.set_tenant_range("tenant-b", 9000, 9002)
    assert rejected(
        web.post("/admin/api/tenants/range", json={"tenant": "tenant-a", "vmid_min": 9001, "vmid_max": 9010}),
    ) == "他のテナントの範囲と重なっています"
    # tenant-b の VM 9002 が範囲に入る
    db.set_tenant_range("tenant-b", 8000, 8010)
    assert rejected(
        web.post("/admin/api/tenants/range", json={"tenant": "tenant-a", "vmid_min": 9001, "vmid_max": 9010}),
    ) == "範囲内にこのテナントのものではない VM があります: [9002]"
    assert web.post(
        "/admin/api/tenants/range", json={"tenant": "tenant-a", "vmid_min": 9100, "vmid_max": 9199},
    ).status_code == 200
    tenant = next(t for t in db.tenants() if t["name"] == "tenant-a")
    assert (tenant["vmid_min"], tenant["vmid_max"]) == (9100, 9199)


def test_range_rejects_reversed_values_like_cli(web):
    assert rejected(
        web.post("/admin/api/tenants/range", json={"tenant": "tenant-a", "vmid_min": 9010, "vmid_max": 9000}),
    ) == "VM ID の範囲が正しくありません"


def test_quota_is_set_and_backup_options_are_exclusive(web, db):
    body = {"tenant": "tenant-a", "vms": 2, "memory_mb": 4096, "disk_gb": 64}
    assert web.post("/admin/api/tenants/quota", json={**body, "backup_gb": 10, "backup_default": True}).status_code == 400
    assert web.post("/admin/api/tenants/quota", json={**body, "backup_gb": 10}).status_code == 200
    tenant = next(t for t in db.tenants() if t["name"] == "tenant-a")
    assert (tenant["quota_vms"], tenant["quota_memory_mb"], tenant["quota_disk_gb"], tenant["quota_backup_gb"]) == (2, 4096, 64, 10)
    assert web.post("/admin/api/tenants/quota", json=body).status_code == 200
    assert next(t for t in db.tenants() if t["name"] == "tenant-a")["quota_backup_gb"] == 10
    assert web.post("/admin/api/tenants/quota", json={**body, "backup_default": True}).status_code == 200
    assert next(t for t in db.tenants() if t["name"] == "tenant-a")["quota_backup_gb"] is None


@pytest.mark.parametrize("change", [{"vms": -1}, {"memory_mb": "1"}, {"disk_gb": 1.5}, {"extra": 1}])
def test_quota_input_is_allowlisted(web, change):
    body = {"tenant": "tenant-a", "vms": 2, "memory_mb": 4096, "disk_gb": 64, **change}
    assert web.post("/admin/api/tenants/quota", json=body).status_code == 400


# 利用者
def test_user_add_does_not_leak_password(web, db, anonymous):
    response = web.post("/admin/api/users", json={
        "username": "dave", "tenant": "tenant-a", "roles": ["step1-operator"], "password": NEW_PASSWORD,
    })
    assert response.status_code == 200
    assert NEW_PASSWORD not in response.text
    for entry in db.audit_entries():
        assert NEW_PASSWORD not in json.dumps(entry, ensure_ascii=False)
    with TestClient(anonymous.app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as user:
        assert user.post("/api/login", json={"username": "dave", "password": NEW_PASSWORD}).status_code == 200


@pytest.mark.parametrize("body,expected", [
    ({"password": "short-pass"}, "パスワードは12文字以上にしてください"),
    ({"roles": ["root"]}, "未定義のロールです: ['root']"),
    ({"tenant": "nothing"}, "テナントがありません: nothing"),
])
def test_user_add_uses_cli_validation(web, db, body, expected):
    request = {"username": "dave", "tenant": "tenant-a", "roles": ["step1-operator"], "password": NEW_PASSWORD, **body}
    assert rejected(web.post("/admin/api/users", json=request)) == expected
    assert db.user_by_name("dave") is None


def test_cli_gives_the_same_messages(db, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("short-pass\n"))
    with pytest.raises(SystemExit, match="パスワードは12文字以上にしてください"):
        admin.run(["user-add", "dave", "--tenant", "tenant-a", "--password-stdin"], db, MATRIX, None)
    with pytest.raises(SystemExit, match="VM ID の範囲が正しくありません"):
        admin.run(["tenant-range", "tenant-a", "9010", "9000"], db, MATRIX, None)


@pytest.mark.parametrize("username", ["", "-dave", "da ve", "dave/x", "<b>", "d" * 65])
def test_new_username_is_allowlisted(web, db, username):
    response = web.post("/admin/api/users", json={
        "username": username, "tenant": "tenant-a", "roles": [], "password": NEW_PASSWORD,
    })
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}


def test_roles_change_applies_to_existing_session(web, login, db):
    alice = login("alice")
    assert alice.get("/api/vms").status_code == 200
    assert web.post("/admin/api/users/roles", json={"username": "alice", "roles": []}).status_code == 200
    assert alice.get("/api/vms").status_code == 403
    assert audits(db, "user-roles")[-1]["result"] == "roles="


def test_disabling_user_ends_sessions(web, login, db):
    alice = login("alice")
    assert web.post("/admin/api/users/enabled", json={"username": "alice", "enabled": False}).status_code == 200
    assert alice.get("/api/me").status_code == 401
    assert [e["result"] for e in audits(db, "user-disable")] == ["requested", "ok"]
    assert web.post("/admin/api/users/enabled", json={"username": "alice", "enabled": True}).status_code == 200
    assert db.user_by_name("alice").enabled


@pytest.mark.parametrize("enabled", ["false", 0, None])
def test_enabled_must_be_boolean(web, db, enabled):
    assert web.post("/admin/api/users/enabled", json={"username": "alice", "enabled": enabled}).status_code == 400
    assert db.user_by_name("alice").enabled


def test_user_delete_requires_matching_confirmation(web, db):
    assert "一致しません" in rejected(
        web.post("/admin/api/users/delete", json={"username": "norole", "confirm_name": "alice"}),
    )
    assert db.user_by_name("norole") is not None
    assert web.post("/admin/api/users/delete", json={"username": "norole", "confirm_name": "norole"}).status_code == 200
    assert db.user_by_name("norole") is None


def test_password_reset_ends_sessions_and_hides_password(web, login, db, admin_app):
    alice = login("alice")
    response = web.post("/admin/api/users/password", json={"username": "alice", "password": NEW_PASSWORD})
    assert response.status_code == 200
    assert NEW_PASSWORD not in response.text
    assert alice.get("/api/me").status_code == 401
    with TestClient(admin_app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as user:
        assert user.post("/api/login", json={"username": "alice", "password": PASSWORD}).status_code == 401
        assert user.post("/api/login", json={"username": "alice", "password": NEW_PASSWORD}).status_code == 200
    for entry in db.audit_entries():
        assert NEW_PASSWORD not in json.dumps(entry, ensure_ascii=False)


def test_password_reset_checks_length_and_target(web, db):
    assert rejected(web.post("/admin/api/users/password", json={"username": "alice", "password": "short"})) == (
        "パスワードは12文字以上にしてください"
    )
    assert rejected(web.post("/admin/api/users/password", json={"username": "nobody", "password": NEW_PASSWORD})) == (
        "対象がありません: nobody"
    )


def test_cli_user_password_ends_sessions(db, login, monkeypatch):
    alice = login("alice")
    monkeypatch.setattr("sys.stdin", io.StringIO(NEW_PASSWORD + "\n"))
    admin.run(["user-password", "alice", "--password-stdin"], db, MATRIX, None)
    assert alice.get("/api/me").status_code == 401
    assert auth.verify_password(NEW_PASSWORD, db.user_by_name("alice").password_hash)
    entry = db.audit_entries()[-1]
    assert (entry["action"], entry["result"]) == ("user-password", "ok")
    assert NEW_PASSWORD not in json.dumps(entry, ensure_ascii=False)


# VM の割り当て
def test_unassign_and_assign_again(web, db):
    assert web.post("/admin/api/vms/unassign", json={"vmid": 9001}).status_code == 200
    assert 9001 not in db.owned_vms(db.tenant_id("tenant-a"))
    response = web.post("/admin/api/vms/assign", json={"vmid": 9001, "tenant": "tenant-a"})
    assert response.status_code == 200, response.text
    assert 9001 in db.owned_vms(db.tenant_id("tenant-a"))
    assert_no_internal_names(response.text)
    assert audits(db, "vm-assign")[-1]["target"] == "vm:9001"


def test_assign_missing_vm_is_rejected_without_internal_names(web, db):
    message = rejected(web.post("/admin/api/vms/assign", json={"vmid": 9999, "tenant": "tenant-a"}))
    assert message == "VM がありません: 9999"


def test_assign_into_other_tenants_range_is_rejected(web, db):
    db.unassign_vm(9001)
    db.set_tenant_range("tenant-b", 9000, 9010)
    assert "他のテナントの VM ID の範囲" in rejected(
        web.post("/admin/api/vms/assign", json={"vmid": 9001, "tenant": "tenant-a"}),
    )


def test_unassign_missing_vm_is_rejected(web):
    assert rejected(web.post("/admin/api/vms/unassign", json={"vmid": 9999})) == "対象がありません: 9999"


# 共通
@pytest.mark.parametrize("body", [{"name": "tenant-c", "extra": 1}, {}, [], "tenant-c"])
def test_unknown_fields_and_shapes_are_rejected(web, db, body):
    assert web.post("/admin/api/tenants", json=body).status_code == 400
    assert db.tenant_id("tenant-c") is None


def test_rejections_are_audited_as_failed(web, db):
    rejected(web.post("/admin/api/users/password", json={"username": "alice", "password": "short"}))
    entries = audits(db, "user-password")
    assert [e["result"] for e in entries] == ["requested", "failed"]
    assert all(e["actor"] == f"admin:{ADMIN}" for e in entries)


def test_mutations_are_rate_limited_per_admin(web):
    limiter = next(route.app for route in web.app.routes if getattr(route, "name", None) == "admin").state.admin_action_limiter
    limiter._limit = 2
    for _ in range(2):
        web.post("/admin/api/tenants/quota", json={"tenant": "tenant-a", "vms": 1, "memory_mb": 1, "disk_gb": 1})
    response = web.post("/admin/api/tenants/quota", json={"tenant": "tenant-a", "vms": 1, "memory_mb": 1, "disk_gb": 1})
    assert (response.status_code, response.json()) == (429, {"error": "too_many_requests"})


def test_separate_listener_serves_the_same_operations(tmp_path, fake_pve, db, secret):
    settings = dataclasses.replace(
        settings_for(tmp_path), admin_gui="separate-listener", admin_listen_host="192.0.2.1", admin_listen_port=9443,
        admin_allowed_sources=("192.0.2.0/24",), admin_origin="https://portal.example.invalid:9443",
    )
    app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    origin = "https://portal.example.invalid:9443"
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as user:
        assert user.get("/admin/api/tenants").status_code == 404
        with TestClient(app.state.admin_site, base_url=origin, headers={"Origin": origin}, client=("192.0.2.5", 1)) as web:
            admin_login(web, secret)
            assert web.post("/admin/api/tenants", json={"name": "tenant-c"}).status_code == 200
            assert audits(db, "tenant-add")[-1]["source_ip"] == "192.0.2.5"
            assert {t["name"] for t in web.get("/admin/api/tenants").json()} == {"tenant-a", "tenant-b", "tenant-c"}
