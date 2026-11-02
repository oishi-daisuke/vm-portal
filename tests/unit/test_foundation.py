import dataclasses
import sqlite3

import pytest
import yaml
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, FakePve, fake_uuid, settings_for
from vm_portal import admin, auth
from vm_portal.app import COOKIE, create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings
from vm_portal.db import Database
from vm_portal.matrix import MatrixError, load_matrix
from vm_portal.profile import choose_node
from vm_portal.pve import VmNotFound, supports, vm_disk_gb, vm_identity, vm_memory_mb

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
def test_repository_matrix_enables_approved_steps_only():
    matrix = load_matrix(MATRIX)
    step1 = {"vm.list", "vm.status", "vm.power", "vm.console"}
    step2 = {"vm.create", "vm.delete", "catalog.iso", "catalog.network"}
    step3 = {
        "vm.snapshot.read", "vm.snapshot.write", "vm.snapshot.rollback",
        "vm.backup.read", "vm.backup.run", "vm.backup.restore", "vm.backup.delete",
        "vm.ha.read", "vm.ha.write", "vm.affinity.read", "vm.affinity.write",
    }
    assert matrix.capabilities_for(["step1-operator"], 3) == step1
    assert matrix.capabilities_for(["step3-manager"], 1) == step1
    assert matrix.capabilities_for(["step3-manager"], 2) == step1 | step2
    assert matrix.capabilities_for(["step3-manager"], 3) == step1 | step2 | step3
    assert matrix.approved_steps == {0, 1, 2, 3}
    assert matrix.capabilities_for(["desktop-user"], 0) == {"desktop.console"}
    assert matrix.capabilities_for(["step3-manager"], 0) == frozenset()


def test_token_privileges_are_cumulative():
    matrix = load_matrix(MATRIX)
    assert matrix.privileges_for_mode(1) == {"VM.Audit", "VM.Console", "VM.PowerMgmt"}
    assert {"VM.Allocate", "SDN.Use"} <= matrix.privileges_for_mode(2)
    assert "VM.Config.CDROM" not in matrix.privileges_for_mode(2)
    assert {"VM.Snapshot", "VM.Backup"} <= matrix.privileges_for_mode(3)
    # VM.Snapshot だけでロールバックできるため、トークンに付けない
    assert "VM.Snapshot.Rollback" not in matrix.privileges_for_mode(3)


def test_ha_token_is_separate_and_needed_only_for_mode_3():
    matrix = load_matrix(MATRIX)
    assert matrix.ha_privileges_for_mode(2) == frozenset()
    assert matrix.ha_privileges_for_mode(3) == {"Sys.Audit", "Sys.Console"}
    # Sys の権限を VM 用のトークンに混ぜない
    assert not {name for name in matrix.privileges_for_mode(3) if name.startswith("Sys.")}


def test_ha_token_secret_is_hidden_from_repr(tmp_path):
    settings = dataclasses.replace(settings_for(tmp_path), pve_ha_token_secret="ha-secret-value")
    assert "ha-secret-value" not in repr(settings)


def test_unknown_role_gets_nothing():
    assert load_matrix(MATRIX).capabilities_for(["nope"], 3) == frozenset()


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
    assert settings.pve_api_urls == ("https://pve:8006",)
    assert "hidden-value" not in repr(settings)
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "PORTAL_ORIGIN": "http://portal"})
    with pytest.raises(ConfigError):
        Settings.from_env({k: v for k, v in env.items() if k != "PVE_CA_FILE"})
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "PVE_API_URL": "http://pve:8006"})
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "PORTAL_ORIGIN": "https://user:pw@portal"})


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
    for _ in range(auth.MAX_FAILED_LOGINS):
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
STEP3_PRIVILEGES = load_matrix(MATRIX).privileges_for_mode(3)


class FakeAccess:
    def __init__(self, privileges=STEP3_PRIVILEGES, isos=("nfs:iso/debian.iso",), config=None, existing=(), unreachable=False, ha_held=None, vm_held=None):
        self.held = frozenset(privileges)
        self.vm_held = vm_held or {}
        self.ha_held = {"Sys.Audit": 0, "Sys.Console": 0} if ha_held is None else ha_held
        self.deleted_volumes = []
        self.existing = set(existing)
        self.unreachable = unreachable
        self.isos = isos
        self.custom_config = config

    def config(self, vmid):
        if self.custom_config:
            return self.custom_config(vmid)
        return {"smbios1": f"uuid={fake_uuid(vmid)}", "tags": "customer", "memory": 2048, "scsi0": "nfs:vm,size=32G"}

    def privileges(self):
        if self.unreachable:
            raise SystemExit("PVE に問い合わせできません")
        return self.held

    def vm_privileges(self, vmid):
        # 実機と同じく、/ から継承した権限は 1、VM の ACL は 0
        return {name: 1 for name in self.held} | dict(self.vm_held.get(vmid, {}))

    def ha_privileges(self):
        return self.ha_held

    def delete_volume(self, volid):
        self.deleted_volumes.append(volid)

    def vmids(self):
        return self.existing

    def iso_exists(self, volid):
        return volid in self.isos


def test_admin_cli_registers_and_audits(db, monkeypatch):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    monkeypatch.setenv("PORTAL_ADMIN_ACTOR", "operator1")
    admin.run(["tenant-add", "tenant-c"], db, matrix, pve)
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "a-long-enough-password")
    admin.run(["user-add", "dave", "--tenant", "tenant-c", "--role", "step1-operator"], db, matrix, pve)
    admin.run(["vm-assign", "9010", "--tenant", "tenant-c"], db, matrix, pve)
    user = db.user_by_name("dave")
    assert user.roles == {"step1-operator"}
    assert user.tenant_mode == 1
    row = db.owned_vm(user.tenant_id, 9010)
    assert (row["vm_uuid"], row["memory_mb"], row["disk_gb"], row["origin"]) == (fake_uuid(9010), 2048, 32, "assigned")
    entry = db.audit_entries()[-1]
    assert (entry["action"], entry["actor"], entry["tenant"]) == ("vm-assign", "cli:operator1", "tenant-c")
    admin.run(["vm-unassign", "9010"], db, matrix, pve)
    assert db.owned_vm_uuid(user.tenant_id, 9010) is None
    admin.run(["user-roles", "dave", "--role", "step3-manager"], db, matrix, pve)
    assert db.user_by_name("dave").roles == {"step3-manager"}


def test_admin_cli_deletes_user_and_empty_tenant(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    # VM や利用者が残るテナントは削除できない
    with pytest.raises(SystemExit):
        admin.run(["tenant-delete", "tenant-b"], db, matrix, pve)
    admin.run(["user-delete", "bob"], db, matrix, pve)
    admin.run(["vm-unassign", "9002"], db, matrix, pve)
    admin.run(["tenant-delete", "tenant-b"], db, matrix, pve)
    assert db.user_by_name("bob") is None
    assert db.tenant_id("tenant-b") is None


def test_admin_cli_sets_backup_quota_and_defaults_to_disk(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    tenant_id = db.tenant_id("tenant-a")
    admin.run(["tenant-quota", "tenant-a", "--vms", "1", "--memory-mb", "512", "--disk-gb", "2"], db, matrix, pve)
    assert db.backup_capacity(tenant_id)["limit_bytes"] == 2 * 1024**3
    admin.run(["tenant-quota", "tenant-a", "--vms", "1", "--memory-mb", "512", "--disk-gb", "2", "--backup-gb", "5"], db, matrix, pve)
    assert db.backup_capacity(tenant_id)["limit_bytes"] == 5 * 1024**3
    # 省略しても、絞った値は戻らない
    admin.run(["tenant-quota", "tenant-a", "--vms", "2", "--memory-mb", "512", "--disk-gb", "2"], db, matrix, pve)
    assert db.backup_capacity(tenant_id)["limit_bytes"] == 5 * 1024**3
    admin.run(["tenant-quota", "tenant-a", "--vms", "2", "--memory-mb", "512", "--disk-gb", "2", "--backup-default"], db, matrix, pve)
    assert db.backup_capacity(tenant_id)["limit_bytes"] == 2 * 1024**3


def test_admin_cli_cannot_unassign_vm_with_backups_until_purged(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    tenant_id = db.tenant_id("tenant-a")
    db.set_tenant_quota("tenant-a", 1, 512, 2)
    problem, op = db.begin_backup(9001, tenant_id, fake_uuid(9001), "node", "carol", 3)
    assert problem is None
    assert db.finish_operation(op, True, {"volid": "nfs:backup/a.vma.zst", "size": 1, "ctime": 1})
    with pytest.raises(SystemExit, match="関連するデータ"):
        admin.run(["vm-unassign", "9001"], db, matrix, pve)
    admin.run(["backup-purge", "9001"], db, matrix, pve)
    assert pve.deleted_volumes == ["nfs:backup/a.vma.zst"]
    admin.run(["vm-unassign", "9001"], db, matrix, pve)
    with pytest.raises(SystemExit, match="対象がありません"):
        admin.run(["backup-purge", "9001"], db, matrix, pve)


def test_admin_cli_purge_refuses_running_operation_and_supports_record_only(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    tenant_id = db.tenant_id("tenant-a")
    db.set_tenant_quota("tenant-a", 1, 512, 2)
    problem, op = db.begin_backup(9001, tenant_id, fake_uuid(9001), "node", "carol", 3)
    assert problem is None
    assert db.finish_operation(op, True, {"volid": "nfs:backup/a.vma.zst", "size": 1, "ctime": 1})
    problem, restore = db.begin_backup_change(9001, tenant_id, fake_uuid(9001), op["target_id"], "backup.restore", "node", "carol")
    assert problem is None
    with pytest.raises(SystemExit, match="処理を実行中"):
        admin.run(["backup-purge", "9001"], db, matrix, pve)
    assert pve.deleted_volumes == []
    assert db.finish_operation(restore, True)
    admin.run(["backup-purge", "9001", "--record-only"], db, matrix, pve)
    assert pve.deleted_volumes == []
    assert db.backups_of_vm(9001) == []


def test_admin_cli_clears_restore_failure(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    db.mark_restore_failed(9001)
    assert db.owned_vm(db.tenant_id("tenant-a"), 9001)["restore_failed"] == 1
    admin.run(["vm-restore-clear", "9001"], db, matrix, pve)
    assert db.owned_vm(db.tenant_id("tenant-a"), 9001)["restore_failed"] == 0
    with pytest.raises(SystemExit, match="対象がありません"):
        admin.run(["vm-restore-clear", "9001"], db, matrix, pve)


def test_admin_cli_clears_rule_record_before_unassign(db, capsys):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    db.save_rule("vp0123456789abcdef", db.tenant_id("tenant-a"), "positive", [9001, 9003])
    with pytest.raises(SystemExit, match="関連するデータ"):
        admin.run(["vm-unassign", "9001"], db, matrix, pve)
    admin.run(["vm-rule-clear", "9001"], db, matrix, pve)
    assert "vp0123456789abcdef" in capsys.readouterr().out
    admin.run(["vm-unassign", "9001"], db, matrix, pve)
    with pytest.raises(SystemExit, match="対象がありません"):
        admin.run(["vm-rule-clear", "9003"], db, matrix, pve)


# モード
def mode_of(db, name):
    return next(t["mode"] for t in db.tenants() if t["name"] == name)


def test_admin_cli_switches_mode_per_tenant_and_all(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    admin.run(["tenant-mode", "2", "--tenant", "tenant-a"], db, matrix, pve)
    assert (mode_of(db, "tenant-a"), mode_of(db, "tenant-b")) == (2, 1)
    entry = db.audit_entries()[-1]
    assert (entry["action"], entry["target"], entry["result"]) == ("tenant-mode", "tenant-a", "mode=2")
    admin.run(["tenant-mode", "2", "--all"], db, matrix, pve)
    assert mode_of(db, "tenant-b") == 2
    admin.run(["tenant-mode", "1", "--all"], db, matrix, pve)
    assert (mode_of(db, "tenant-a"), mode_of(db, "tenant-b")) == (1, 1)


def test_admin_cli_refuses_mode_without_token_privileges(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess(privileges=matrix.privileges_for_mode(1))
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["tenant-mode", "2", "--tenant", "tenant-a"], db, matrix, pve)
    assert mode_of(db, "tenant-a") == 1


def test_admin_cli_allows_mode_3_with_both_tokens(db):
    admin.run(["tenant-mode", "3", "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess())
    assert mode_of(db, "tenant-a") == 3


@pytest.mark.parametrize("ha_held,message", [
    ({"Sys.Audit": 0}, "権限が足りません"),
    ({}, "権限が足りません"),
    ({"Sys.Audit": 1, "Sys.Console": 1}, "継承"),
])
def test_admin_cli_refuses_mode_3_with_unsafe_ha_token(db, ha_held, message):
    with pytest.raises(SystemExit, match=message):
        admin.run(["tenant-mode", "3", "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess(ha_held=ha_held))
    assert mode_of(db, "tenant-a") == 1


def test_admin_cli_lists_ha_privileges_only_for_mode_3(db, capsys):
    matrix = load_matrix(MATRIX)
    admin.run(["token-privileges", "2"], db, matrix, FakeAccess())
    assert "portal-ha" not in capsys.readouterr().out
    admin.run(["token-privileges", "3"], db, matrix, FakeAccess())
    assert "portal-ha: Sys.Audit,Sys.Console" in capsys.readouterr().out


@pytest.mark.parametrize("mode", [-1, 4])
def test_admin_cli_refuses_unapproved_mode(db, mode):
    with pytest.raises(SystemExit):
        admin.run(["tenant-mode", str(mode), "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess())
    assert mode_of(db, "tenant-a") == 1


@pytest.mark.parametrize("target", [["--tenant", "tenant-a"], ["--all"]])
def test_lowering_mode_works_without_pve(db, capsys, target):
    # トークンの失効や障害の後でも、ポータル側で遮断できる
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_mode("tenant-b", 1)
    admin.run(["tenant-mode", "1", *target], db, load_matrix(MATRIX), FakeAccess(unreachable=True))
    assert mode_of(db, "tenant-a") == 1
    assert "確認できませんでした" in capsys.readouterr().out


def test_raising_mode_needs_pve(db):
    with pytest.raises(SystemExit):
        admin.run(["tenant-mode", "2", "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess(unreachable=True))
    assert mode_of(db, "tenant-a") == 1


def test_range_refuses_foreign_vms_but_allows_own(db):
    matrix = load_matrix(MATRIX)
    with pytest.raises(SystemExit, match="ものではない VM"):
        admin.run(["tenant-range", "tenant-a", "9000", "9009"], db, matrix, FakeAccess(existing={9002}))
    admin.run(["tenant-range", "tenant-a", "9000", "9009"], db, matrix, FakeAccess(existing={9001}))


@pytest.mark.parametrize("tags", ["a,vm-portal-infra", "a vm-portal-infra", "VM-PORTAL-INFRA", "a;vm-portal-infra"])
def test_infrastructure_tag_variants_are_refused(db, tags):
    pve = FakeAccess(config=lambda _vmid: {"smbios1": "uuid=abc", "tags": tags})
    with pytest.raises(SystemExit):
        admin.run(["vm-assign", "9010", "--tenant", "tenant-a"], db, load_matrix(MATRIX), pve)


@pytest.mark.parametrize("volid", ["nfs:iso/debian.iso\n"])
def test_trailing_newline_is_refused(db, volid):
    with pytest.raises(SystemExit):
        admin.run(["iso-add", "debian", "--name", "x", "--volid", volid], db, load_matrix(MATRIX), FakeAccess(isos=(volid,)))


def test_admin_cli_warns_about_excess_privileges_after_lowering(db, capsys):
    matrix = load_matrix(MATRIX)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, matrix, FakeAccess())
    assert "不要な権限" in capsys.readouterr().out


def test_token_privileges_command_prints_mode_privileges(db, capsys):
    admin.run(["token-privileges", "1"], db, load_matrix(MATRIX), FakeAccess())
    assert capsys.readouterr().out.strip() == "VM.Audit,VM.Console,VM.PowerMgmt"


# デスクトップ
def test_admin_cli_binds_desktop(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    admin.run(["desktop-bind", "alice", "9001"], db, matrix, pve)
    assert db.desktop_vmid(db.user_by_name("alice").id) == 9001
    entry = db.audit_entries()[-1]
    assert (entry["action"], entry["target"], entry["result"]) == ("desktop-bind", "vm:9001", "user=alice")
    # 紐付けが残る VM の割り当ては解除できない
    with pytest.raises(SystemExit):
        admin.run(["vm-unassign", "9001"], db, matrix, pve)
    admin.run(["desktop-unbind", "alice"], db, matrix, pve)
    assert db.desktop_vmid(db.user_by_name("alice").id) is None
    admin.run(["vm-unassign", "9001"], db, matrix, pve)


def test_deleting_user_frees_desktop(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    admin.run(["desktop-bind", "alice", "9001"], db, matrix, pve)
    admin.run(["user-delete", "alice"], db, matrix, pve)
    admin.run(["desktop-bind", "norole", "9001"], db, matrix, pve)
    assert db.desktop_vmid(db.user_by_name("norole").id) == 9001


@pytest.mark.parametrize("command", [
    ["desktop-bind", "alice", "9002"],  # 他のテナントの VM
    ["desktop-bind", "alice", "9999"],  # 登録のない VM
    ["desktop-bind", "nobody", "9001"],
    ["desktop-unbind", "alice"],  # 紐付けがない
    ["desktop-unbind", "nobody"],
])
def test_admin_cli_rejects_invalid_desktop_commands(db, command):
    with pytest.raises(SystemExit):
        admin.run(command, db, load_matrix(MATRIX), FakeAccess())


def test_desktop_binding_is_one_to_one(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    admin.run(["desktop-bind", "alice", "9001"], db, matrix, pve)
    with pytest.raises(SystemExit):  # 同じ VM を別の利用者へ
        admin.run(["desktop-bind", "carol", "9001"], db, matrix, pve)
    with pytest.raises(SystemExit):  # 同じ利用者に別の VM を
        admin.run(["desktop-bind", "alice", "9003"], db, matrix, pve)


def test_created_vm_cannot_be_bound(db):
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 9, 100, 100)
    db.reserve_vm(db.tenant_id("tenant-a"), 9010, "vm", "node", 1, 1)
    with pytest.raises(SystemExit):
        admin.run(["desktop-bind", "alice", "9010"], db, load_matrix(MATRIX), FakeAccess())


def test_mode_0_is_selectable_without_pve(db):
    admin.run(["tenant-mode", "0", "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess(unreachable=True))
    assert mode_of(db, "tenant-a") == 0


# VM の作成の準備
def test_admin_cli_manages_range_quota_and_catalog(db):
    matrix = load_matrix(MATRIX)
    pve = FakeAccess()
    admin.run(["tenant-range", "tenant-a", "9010", "9019"], db, matrix, pve)
    admin.run(["tenant-quota", "tenant-a", "--vms", "2", "--memory-mb", "1024", "--disk-gb", "10"], db, matrix, pve)
    admin.run(["iso-add", "debian", "--name", "Debian", "--volid", "nfs:iso/debian.iso"], db, matrix, pve)
    admin.run(["network-add", "lan", "--name", "LAN", "--bridge", "vmbr0", "--tag", "100"], db, matrix, pve)
    admin.run(["network-allow", "lan", "--tenant", "tenant-a"], db, matrix, pve)
    tenant = next(t for t in db.tenants() if t["name"] == "tenant-a")
    assert (tenant["vmid_min"], tenant["vmid_max"], tenant["quota_vms"]) == (9010, 9019, 2)
    assert db.iso("debian")["volid"] == "nfs:iso/debian.iso"
    assert db.tenant_network(tenant["id"], "lan")["tag"] == 100
    admin.run(["network-deny", "lan", "--tenant", "tenant-a"], db, matrix, pve)
    assert db.tenant_network(tenant["id"], "lan") is None
    admin.run(["iso-delete", "debian"], db, matrix, pve)
    admin.run(["network-delete", "lan"], db, matrix, pve)


@pytest.mark.parametrize("command", [
    ["tenant-range", "tenant-b", "9015", "9025"],
    ["tenant-range", "tenant-b", "50", "60"],
    ["tenant-range", "tenant-b", "9030", "9020"],
    ["tenant-quota", "tenant-a", "--vms", "-1", "--memory-mb", "1", "--disk-gb", "1"],
    ["iso-add", "debian", "--name", "x", "--volid", "nfs:iso/missing.iso"],
    ["iso-add", "debian", "--name", "x", "--volid", "nfs:vm-100-disk-0.qcow2"],
    ["iso-add", "BAD ID", "--name", "x", "--volid", "nfs:iso/debian.iso"],
    ["network-add", "lan", "--name", "x", "--bridge", "vmbr0,firewall=0"],
    ["network-add", "lan", "--name", "x", "--bridge", "vmbr0", "--tag", "5000"],
])
def test_admin_cli_rejects_invalid_settings(db, command):
    matrix = load_matrix(MATRIX)
    db.set_tenant_range("tenant-a", 9010, 9019)
    with pytest.raises(SystemExit):
        admin.run(command, db, matrix, FakeAccess())


# v0.1.0 の DB からの移行
def test_database_migrates_v1_schema(tmp_path):
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE tenants (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
        CREATE TABLE vm_ownership (vmid INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, vm_uuid TEXT NOT NULL);
        INSERT INTO tenants (name) VALUES ('old');
        INSERT INTO vm_ownership VALUES (9000, 1, 'uuid-1');
    """)
    conn.commit()
    conn.close()
    db = Database(str(path))
    tenant = db.tenants()[0]
    assert (tenant["mode"], tenant["quota_vms"], tenant["vmid_min"]) == (1, 0, None)
    row = db.owned_vm(1, 9000)
    assert (row["vm_uuid"], row["origin"], row["state"]) == ("uuid-1", "assigned", "ready")
    Database(str(path))  # 2 回目も失敗しない


def test_choose_node_prefers_least_allocated():
    vms = [{"node": "a", "maxmem": 8}, {"node": "b", "maxmem": 2}, {"node": "c", "maxmem": 4}, {"node": "x", "maxmem": 1}]
    assert choose_node(("a", "b", "c"), vms) == "b"
    assert choose_node(("a", "b"), []) == "a"


def test_vm_disk_gb_handles_units():
    assert vm_disk_gb({"scsi0": "nfs:a,size=512M"}) == 1
    assert vm_disk_gb({"scsi0": "nfs:a,size=1024K"}) == 1
    assert vm_disk_gb({"scsi0": "nfs:a,size=1536M", "scsi1": "nfs:b,size=1536M"}) == 3


def test_vm_memory_mb_reads_both_forms():
    assert vm_memory_mb({"memory": 2048}) == 2048
    assert vm_memory_mb({"memory": "current=4096"}) == 4096
    assert vm_memory_mb({}) == 0


def test_vm_disk_gb_ignores_cdrom():
    config = {"scsi0": "nfs:vm,size=32G", "scsi1": "nfs:vm2,iothread=1,size=1T", "ide2": "nfs:iso/x.iso,media=cdrom,size=350M", "net0": "virtio"}
    assert vm_disk_gb(config) == 32 + 1024


def test_admin_cli_rejects_unknown_role_and_short_password(db, monkeypatch):
    matrix = load_matrix(MATRIX)
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "a-long-enough-password")
    with pytest.raises(SystemExit):
        admin.run(["user-add", "x", "--tenant", "tenant-a", "--role", "root"], db, matrix, FakeAccess())
    monkeypatch.setattr(admin, "_read_password", lambda _stdin: "short")
    with pytest.raises(SystemExit):
        admin.run(["user-add", "x", "--tenant", "tenant-a"], db, matrix, FakeAccess())
    assert db.user_by_name("x") is None


@pytest.mark.parametrize("command", [
    ["user-disable", "alicee"], ["user-enable", "alicee"], ["user-delete", "nobody"],
    ["vm-unassign", "123456"], ["tenant-delete", "none"], ["tenant-mode", "2", "--tenant", "none"],
    ["tenant-range", "none", "9000", "9001"], ["iso-delete", "none"], ["network-delete", "none"],
    ["user-roles", "nobody", "--role", "step1-operator"],
])
def test_admin_cli_fails_without_target(db, command):
    with pytest.raises(SystemExit):
        admin.run(command, db, load_matrix(MATRIX), FakeAccess())
    assert [e["result"] for e in db.audit_entries()] == ["requested", "failed"]


def test_admin_cli_records_before_changing(db, monkeypatch):
    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "audit", fail)
    with pytest.raises(sqlite3.OperationalError):
        admin.run(["tenant-mode", "2", "--all"], db, load_matrix(MATRIX), FakeAccess())
    assert mode_of(db, "tenant-a") == 1


def test_lowering_mode_survives_unexpected_privilege_error(db, capsys):
    class Broken(FakeAccess):
        def privileges(self):
            raise FileNotFoundError("ca.pem")

    db.set_tenant_mode("tenant-a", 2)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, load_matrix(MATRIX), Broken())
    assert mode_of(db, "tenant-a") == 1
    assert db.audit_entries()[-1]["result"] == "mode=1"


def test_vm_assign_refuses_vm_in_other_tenant_range(db):
    db.set_tenant_range("tenant-b", 9020, 9029)
    with pytest.raises(SystemExit, match="他のテナント"):
        admin.run(["vm-assign", "9025", "--tenant", "tenant-a"], db, load_matrix(MATRIX), FakeAccess())


def test_range_refuses_vm_bound_to_user(db):
    matrix = load_matrix(MATRIX)
    admin.run(["desktop-bind", "alice", "9001"], db, matrix, FakeAccess())
    with pytest.raises(SystemExit, match="ものではない VM"):
        admin.run(["tenant-range", "tenant-a", "9000", "9009"], db, matrix, FakeAccess(existing={9001}))


def test_admin_cli_refuses_infrastructure_vm_and_missing_vm(db):
    matrix = load_matrix(MATRIX)

    def infra(_vmid):
        return {"smbios1": "uuid=abc", "tags": "other;vm-portal-infra"}

    def missing(vmid):
        raise VmNotFound(vmid)

    def no_uuid(_vmid):
        return {"tags": "customer"}

    for read_config in (infra, missing, no_uuid):
        with pytest.raises(SystemExit):
            admin.run(["vm-assign", "9010", "--tenant", "tenant-a"], db, matrix, FakeAccess(config=read_config))
    assert db.owned_vm_uuid(db.tenant_id("tenant-a"), 9010) is None


# VM の固有値
@pytest.mark.parametrize("config,expected", [
    ({"smbios1": "uuid=ABC-123"}, "abc-123"),
    ({"smbios1": "base64=1,uuid=abc-123,family=x"}, "abc-123"),
    ({"smbios1": "family=uuid=abc"}, None),
    ({}, None),
])
def test_vm_identity(config, expected):
    assert vm_identity(config) == expected
