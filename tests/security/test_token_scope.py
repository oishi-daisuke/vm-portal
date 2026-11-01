"""VM ごとの ACL のトークン（REQ-015）。"""
import logging

import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, settings_for
from tests.unit.test_foundation import FakeAccess
from vm_portal import admin
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix

MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")
MODE_1 = MATRIX.privileges_for_mode(1)
A_VMS = (9001, 9003, 9004)


def scoped(vmids=A_VMS, held=MODE_1, **kwargs):
    return FakeAccess(privileges=(), vm_held={vmid: held for vmid in vmids}, **kwargs)


def mode_of(db, name):
    return next(tenant["mode"] for tenant in db.tenants() if tenant["name"] == name)


# マトリクス
def test_matrix_allows_vm_acl_only_up_to_mode_1():
    assert MATRIX.vm_acl_max_mode == 1


def test_missing_setting_denies_vm_acl(tmp_path):
    text = (REPO_ROOT / "docs" / "permission-matrix.yaml").read_text(encoding="utf-8")
    path = tmp_path / "matrix.yaml"
    path.write_text(text.replace("vm_acl_max_mode: 1", ""), encoding="utf-8")
    assert load_matrix(path).vm_acl_max_mode == -1


def test_console_modes_need_no_cluster_wide_privileges():
    # VM ごとの ACL で足りる権限だけを求める
    assert all(name.startswith("VM.") for name in MODE_1)


# モードの引き上げ
def test_raise_to_mode_1_with_acl_on_every_vm(db):
    db.set_tenant_mode("tenant-a", 0)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped())
    assert mode_of(db, "tenant-a") == 1


def test_raise_is_refused_when_one_vm_has_no_acl(db):
    db.set_tenant_mode("tenant-a", 0)
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped(A_VMS[:-1]))
    assert mode_of(db, "tenant-a") == 0


def test_raise_is_refused_when_one_privilege_is_missing(db):
    db.set_tenant_mode("tenant-a", 0)
    with pytest.raises(SystemExit, match="VM.PowerMgmt"):
        admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped(held={"VM.Audit", "VM.Console"}))
    assert mode_of(db, "tenant-a") == 0


def test_acl_of_other_tenant_does_not_count(db):
    db.set_tenant_mode("tenant-b", 0)
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["tenant-mode", "1", "--tenant", "tenant-b"], db, MATRIX, scoped())
    assert mode_of(db, "tenant-b") == 0


def test_raise_all_checks_every_tenant(db):
    db.set_tenant_mode("tenant-a", 0)
    db.set_tenant_mode("tenant-b", 0)
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["tenant-mode", "1", "--all"], db, MATRIX, scoped())
    admin.run(["tenant-mode", "1", "--all"], db, MATRIX, scoped((*A_VMS, 9002)))
    assert (mode_of(db, "tenant-a"), mode_of(db, "tenant-b")) == (1, 1)


def test_vm_acl_cannot_reach_mode_2(db):
    # VM の作成には / の権限が必要になる
    held = MATRIX.privileges_for_mode(2)
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["tenant-mode", "2", "--tenant", "tenant-a"], db, MATRIX, scoped(held=held))
    assert mode_of(db, "tenant-a") == 1


def test_vm_being_created_is_not_checked(db):
    db.set_tenant_mode("tenant-a", 0)
    db.reserve_vm(db.tenant_id("tenant-a"), 9010, "new", "node", 512, 1)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped())
    assert mode_of(db, "tenant-a") == 1


# 割り当て
def test_assign_is_refused_without_acl_on_the_vm(db):
    with pytest.raises(SystemExit, match="権限が足りません"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, scoped())
    assert 9020 not in db.ready_vmids()
    assert db.audit_entries()[-1]["result"] == "failed"


def test_assign_with_acl_on_the_vm(db):
    admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, scoped((9020,)))
    assert 9020 in db.ready_vmids(db.tenant_id("tenant-a"))


def test_assign_to_mode_2_tenant_needs_its_privileges(db):
    db.set_tenant_mode("tenant-a", 2)
    with pytest.raises(SystemExit, match="VM.Allocate"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, scoped((9020,)))


# 不要な権限の通知
def test_cli_suggests_vm_acl_when_highest_mode_allows(db, capsys):
    admin.run(["tenant-mode", "1", "--all"], db, MATRIX, FakeAccess(privileges=MODE_1))
    assert "VM ごとの ACL に絞れます" in capsys.readouterr().out


def test_cli_does_not_suggest_vm_acl_above_mode_1(db, capsys):
    db.set_tenant_mode("tenant-b", 2)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, FakeAccess(privileges=MATRIX.privileges_for_mode(2)))
    assert "VM ごとの ACL" not in capsys.readouterr().out


# 起動時の確認
def start_portal(tmp_path, fake_pve, db):
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/me").status_code == 401


def token_warnings(caplog):
    return [record.getMessage() for record in caplog.records if "PVE トークン" in record.getMessage()]


def test_startup_accepts_vm_acl(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert token_warnings(caplog) == []


def test_startup_warns_when_one_vm_has_no_acl(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()[:-1]}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("足りません" in message for message in token_warnings(caplog))


def test_startup_suggests_vm_acl_for_root_acl(tmp_path, fake_pve, db, caplog):
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("VM ごとの ACL に絞れます" in message for message in token_warnings(caplog))


def test_startup_requires_root_acl_above_mode_1(tmp_path, fake_pve, db, caplog):
    db.set_tenant_mode("tenant-a", 2)
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: sorted(MATRIX.privileges_for_mode(2)) for vmid in db.ready_vmids()}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("足りません" in message for message in token_warnings(caplog))


def test_vm_privileges_never_reach_the_browser(tmp_path, fake_pve, db):
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()}
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        assert client.get("/api/access/permissions").status_code == 404
