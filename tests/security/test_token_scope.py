"""VM ごとの ACL のトークン（REQ-015）。"""
import asyncio
import logging
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from tests.unit.test_foundation import FakeAccess
from vm_portal import admin
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import MatrixError, load_matrix
from vm_portal.pve import VmNotFound

MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")
MODE_1 = MATRIX.privileges_for_mode(1)
A_VMS = (9001, 9003, 9004)


def scoped(vmids=A_VMS, held=MODE_1, inherited=0, **kwargs):
    acl = {name: inherited for name in held}
    return FakeAccess(privileges=(), vm_held={vmid: acl for vmid in vmids}, **kwargs)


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
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 10, 8192, 100)
    tenant_id = db.tenant_id("tenant-a")
    db.reserve_vm(tenant_id, 9010, "new", "node", 512, 1)
    assert db.owned_vm(tenant_id, 9010)["state"] == "creating"
    assert 9010 not in db.ready_vmids(tenant_id)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped())
    assert mode_of(db, "tenant-a") == 1


def test_refusal_names_the_vm(db):
    db.set_tenant_mode("tenant-a", 0)
    with pytest.raises(SystemExit, match=f"VM {A_VMS[-1]} "):
        admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped(A_VMS[:-1]))


def test_inherited_vm_privileges_are_refused(db):
    # /vms などの継承があると、ACL のない VM にも届く
    db.set_tenant_mode("tenant-a", 0)
    with pytest.raises(SystemExit, match="propagate 0"):
        admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped(inherited=1))
    assert mode_of(db, "tenant-a") == 0


def test_raise_does_not_check_other_tenants(db):
    # tenant-b の VM に ACL がなくても、tenant-a の引き上げは止まらない
    db.set_tenant_mode("tenant-a", 0)
    db.set_tenant_mode("tenant-b", 0)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, scoped())
    assert (mode_of(db, "tenant-a"), mode_of(db, "tenant-b")) == (1, 0)


def test_lowering_all_checks_only_tenants_being_raised(db):
    # tenant-a は下がるだけなので、ACL がなくても緊急の引き下げを止めない
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_mode("tenant-b", 0)
    admin.run(["tenant-mode", "1", "--all"], db, MATRIX, scoped((9002,)))
    assert (mode_of(db, "tenant-a"), mode_of(db, "tenant-b")) == (1, 1)


def test_lowering_one_tenant_works_while_token_is_expired(db):
    db.set_tenant_mode("tenant-a", 1)
    admin.run(["tenant-mode", "0", "--tenant", "tenant-a"], db, MATRIX, FakeAccess(unreachable=True))
    assert mode_of(db, "tenant-a") == 0


# VM ID の範囲
def test_range_is_refused_without_view_of_all_vms(db):
    # ACL のない VM が見えないと、範囲内の VM を見落とし、作成の応答から存在が分かってしまう
    with pytest.raises(SystemExit, match="VM.Audit"):
        admin.run(["tenant-range", "tenant-a", "9500", "9510"], db, MATRIX, scoped())
    assert db.audit_entries()[-1]["result"] == "failed"
    row = next(tenant for tenant in db.tenants() if tenant["name"] == "tenant-a")
    assert row["vmid_min"] is None


def test_range_is_refused_with_view_of_only_some_privileges(db):
    with pytest.raises(SystemExit, match="VM.Audit"):
        admin.run(["tenant-range", "tenant-a", "9500", "9510"], db, MATRIX, FakeAccess(privileges={"VM.Console"}))


def test_range_is_allowed_with_root_acl(db):
    admin.run(["tenant-range", "tenant-a", "9500", "9510"], db, MATRIX, FakeAccess(privileges=MODE_1))
    row = next(tenant for tenant in db.tenants() if tenant["name"] == "tenant-a")
    assert row["vmid_min"] == 9500


# 見えない VM の削除の扱い
def deleting_row(db, vmid=9001):
    tenant_id = db.tenant_id("tenant-a")
    reservation = "fixed-reservation"
    db._execute(
        "UPDATE vm_ownership SET origin = 'created', state = 'deleting', reservation = ?, task_upid = NULL WHERE vmid = ?",
        (reservation, vmid),
    )
    return tenant_id


def run_portal_briefly(tmp_path, fake_pve, db, seconds=0.6):
    settings = replace(settings_for(tmp_path), vm_task_seconds=seconds, vm_poll_seconds=0.01)
    app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN) as client:
        time.sleep(seconds + 0.5)
        assert client.get("/api/me").status_code == 401


def test_invisible_vm_is_not_treated_as_deleted(tmp_path, fake_pve, db):
    tenant_id = deleting_row(db)
    fake_pve.token_privilege_names = []
    fake_pve.visible_vmids = set()
    run_portal_briefly(tmp_path, fake_pve, db)
    assert db.owned_vm(tenant_id, 9001) is not None
    results = [entry["result"] for entry in db.audit_entries() if entry["action"] == "vm.delete"]
    assert "ok" not in results and results == ["timeout"]


def test_invisible_vm_keeps_its_affinity_rule(tmp_path, fake_pve, db):
    tenant_id = deleting_row(db)
    db.save_rule("vp0123456789abcdef", tenant_id, "positive", [9001, 9003])
    fake_pve.token_privilege_names = []
    fake_pve.visible_vmids = set()
    run_portal_briefly(tmp_path, fake_pve, db)
    assert not [call for call in fake_pve.calls if call[0] == "DELETE" and "/cluster/ha/rules" in call[1]]
    assert not [entry for entry in db.audit_entries() if entry["action"] == "vm.affinity.delete"]


def assert_not_released(db, tenant_id):
    assert db.owned_vm(tenant_id, 9001) is not None
    assert "ok" not in [entry["result"] for entry in db.audit_entries() if entry["action"] == "vm.delete"]


def test_invisible_vm_with_partial_root_acl_is_not_treated_as_deleted(tmp_path, fake_pve, db):
    # / に権限があっても、VM.Audit がなければ一覧に出ない
    tenant_id = deleting_row(db)
    fake_pve.token_privilege_names = ["VM.Console"]
    fake_pve.visible_vmids = set()
    run_portal_briefly(tmp_path, fake_pve, db)
    assert_not_released(db, tenant_id)


def test_invisible_vm_with_root_acl_without_inherit_is_not_treated_as_deleted(tmp_path, fake_pve, db):
    # / の propagate 0 は VM に届かない
    tenant_id = deleting_row(db)
    fake_pve.token_privilege_names = []
    fake_pve.root_uninherited_names = sorted(MODE_1)
    fake_pve.visible_vmids = set()
    run_portal_briefly(tmp_path, fake_pve, db)
    assert_not_released(db, tenant_id)


def test_vm_with_no_access_is_not_treated_as_deleted(tmp_path, fake_pve, db):
    tenant_id = deleting_row(db)
    fake_pve.vm_no_access = {9001}
    fake_pve.visible_vmids = set(fake_pve.vms) - {9001}
    run_portal_briefly(tmp_path, fake_pve, db)
    assert_not_released(db, tenant_id)


def test_unresolved_delete_warns_the_operator(tmp_path, fake_pve, db, caplog):
    deleting_row(db)
    fake_pve.token_privilege_names = []
    fake_pve.visible_vmids = set()
    with caplog.at_level(logging.WARNING):
        run_portal_briefly(tmp_path, fake_pve, db)
    assert any("9001" in record.getMessage() and "削除" in record.getMessage() for record in caplog.records)


def test_delete_is_released_after_visibility_returns(tmp_path, fake_pve, db):
    # 権限の確認に失敗している間は解放せず、回復したら完了する
    tenant_id = deleting_row(db)
    fake_pve.permissions_error = True
    del fake_pve.vms[9001]
    run_portal_briefly(tmp_path, fake_pve, db)
    assert_not_released(db, tenant_id)
    fake_pve.permissions_error = False
    run_portal_briefly(tmp_path, fake_pve, db)
    assert db.owned_vm(tenant_id, 9001) is None


def test_token_privileges_ignore_acl_without_inherit(fake_pve):
    fake_pve.token_privilege_names = ["VM.Audit"]
    fake_pve.root_uninherited_names = ["VM.Console"]

    async def call():
        client = fake_pve.client()
        try:
            return await client.token_privileges()
        finally:
            await client.aclose()
    assert asyncio.run(call()) == {"VM.Audit"}


def test_vm_absent_with_view_of_all_vms_is_released(tmp_path, fake_pve, db):
    tenant_id = deleting_row(db)
    del fake_pve.vms[9001]
    run_portal_briefly(tmp_path, fake_pve, db)
    assert db.owned_vm(tenant_id, 9001) is None
    assert [entry["result"] for entry in db.audit_entries() if entry["action"] == "vm.delete"] == ["ok"]


# VM の作り直しの手順
def test_documented_rebuild_steps_work(db):
    db.set_tenant_mode("tenant-a", 0)
    db.add_user("dana", "unused", db.tenant_id("tenant-a"), ["desktop-user"])
    db.bind_desktop(db.user_by_name("dana").id, 9001)
    pve = scoped()
    # 紐付けたままでは解除できない。手順の順番が必要な理由
    with pytest.raises(SystemExit, match="関連するデータ"):
        admin.run(["vm-unassign", "9001"], db, MATRIX, pve)
    for command in (
        ["desktop-unbind", "dana"], ["vm-unassign", "9001"],
        ["vm-assign", "9001", "--tenant", "tenant-a"], ["desktop-bind", "dana", "9001"],
    ):
        admin.run(command, db, MATRIX, pve)
    assert 9001 in db.ready_vmids()


def test_docs_list_unbind_before_unassign():
    text = (REPO_ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    assert text.index("`desktop-unbind`、`vm-unassign`、`vm-assign`、`desktop-bind`") >= 0


# 割り当て
def test_assign_is_refused_without_acl_on_the_vm(db):
    def no_acl_config(_vmid):
        raise VmNotFound()

    # 実機では ACL がないと VM が見えない。VM がないという案内にしない
    with pytest.raises(SystemExit, match="VM 9020 への権限が足りません"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, scoped(config=no_acl_config))
    assert 9020 not in db.ready_vmids()
    assert db.audit_entries()[-1]["result"] == "failed"


def test_assign_is_refused_with_inherited_privileges(db):
    with pytest.raises(SystemExit, match="propagate 0"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, scoped((9020,), inherited=1))
    assert 9020 not in db.ready_vmids()


def test_assign_to_mode_2_tenant_is_refused_with_vm_acl_only(db):
    # VM の ACL だけではモード 2 を提供できない。案内はロールの設定にする
    db.set_tenant_mode("tenant-a", 2)
    pve = scoped((9020,), held=MATRIX.privileges_for_mode(2))
    with pytest.raises(SystemExit, match="token-privileges 2"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, pve)
    assert 9020 not in db.ready_vmids()


def test_assign_is_refused_when_matrix_denies_vm_acl(db, tmp_path):
    text = (REPO_ROOT / "docs" / "permission-matrix.yaml").read_text(encoding="utf-8")
    path = tmp_path / "matrix.yaml"
    path.write_text(text.replace("vm_acl_max_mode: 1", "vm_acl_max_mode: -1"), encoding="utf-8")
    with pytest.raises(SystemExit, match="token-privileges 1"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, load_matrix(path), scoped((9020,)))
    assert 9020 not in db.ready_vmids()


def test_assign_is_refused_with_no_access_under_root_acl(db):
    pve = FakeAccess(privileges=MODE_1)
    pve.vm_privileges = lambda _vmid: {}
    with pytest.raises(SystemExit, match="VM 9020 への権限が足りません"):
        admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, pve)


def test_assign_with_root_acl_is_not_refused(db):
    admin.run(["vm-assign", "9020", "--tenant", "tenant-a"], db, MATRIX, FakeAccess(privileges=MODE_1))
    assert 9020 in db.ready_vmids()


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


def all_ready_acl(db, held=MODE_1, inherited=0):
    return scoped(db.ready_vmids(), held, inherited)


def test_cli_does_not_suggest_vm_acl_with_partial_root_acl(db, capsys):
    pve = scoped(db.ready_vmids())
    pve.held = frozenset({"VM.Audit"})
    db.set_tenant_mode("tenant-a", 2)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, pve)
    assert "VM ごとの ACL に絞れます" not in capsys.readouterr().out


def test_startup_does_not_suggest_vm_acl_with_partial_root_acl(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = ["VM.Audit"]
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert not any("VM ごとの ACL に絞れます" in message for message in token_warnings(caplog))


def test_cli_warns_about_excess_on_vm_acl(db, capsys):
    pve = all_ready_acl(db, held={*MODE_1, "VM.Allocate"})
    admin.run(["tenant-mode", "1", "--all"], db, MATRIX, pve)
    assert "VM.Allocate" in capsys.readouterr().out


def test_cli_warns_about_inherited_vm_acl(db, capsys):
    db.set_tenant_mode("tenant-a", 2)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, all_ready_acl(db, inherited=1))
    assert "propagate 0" in capsys.readouterr().out


def test_cli_is_quiet_with_correct_vm_acl(db, capsys):
    db.set_tenant_mode("tenant-a", 2)
    admin.run(["tenant-mode", "1", "--tenant", "tenant-a"], db, MATRIX, all_ready_acl(db))
    assert "注意" not in capsys.readouterr().out


# マトリクスの値の検証
@pytest.mark.parametrize("value", ["false", "true", '"1"', "1.9", "99", "2", "-2", "null", "[1]"])
def test_invalid_vm_acl_max_mode_is_refused(tmp_path, value):
    text = (REPO_ROOT / "docs" / "permission-matrix.yaml").read_text(encoding="utf-8")
    path = tmp_path / "matrix.yaml"
    path.write_text(text.replace("vm_acl_max_mode: 1", f"vm_acl_max_mode: {value}"), encoding="utf-8")
    with pytest.raises(MatrixError):
        load_matrix(path)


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
    assert any("足りない" in message for message in token_warnings(caplog))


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


def test_startup_warning_names_the_vm(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = []
    missing = db.ready_vmids()[-1]
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids() if vmid != missing}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any(str(missing) in message for message in token_warnings(caplog))


def test_startup_warns_about_excess_on_vm_acl(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: [*MODE_1, "VM.Allocate"] for vmid in db.ready_vmids()}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("VM.Allocate" in message for message in token_warnings(caplog))


def test_startup_warns_about_inherited_vm_acl(tmp_path, fake_pve, db, caplog):
    fake_pve.token_privilege_names = []
    fake_pve.vm_inherited_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()}
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("propagate 0" in message for message in token_warnings(caplog))


def test_startup_survives_permission_failure(tmp_path, fake_pve, db, caplog):
    fake_pve.permissions_error = True
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("確認できませんでした" in message for message in token_warnings(caplog))


@pytest.mark.parametrize("body", [[], "text", {"/": "text"}, 1])
def test_startup_survives_unexpected_permission_response(tmp_path, fake_pve, db, caplog, body):
    fake_pve.permissions_body = body
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    # 権限なしとして扱うので、足りないと警告する
    assert any("足りない" in message for message in token_warnings(caplog))


@pytest.mark.parametrize("raw", [[1], "text", 1])
def test_startup_survives_response_that_is_not_an_object(tmp_path, fake_pve, db, caplog, raw):
    fake_pve.permissions_raw = raw
    with caplog.at_level(logging.WARNING):
        start_portal(tmp_path, fake_pve, db)
    assert any("確認できませんでした" in message for message in token_warnings(caplog))


# 漏えい
def test_privilege_names_never_reach_the_browser(tmp_path, fake_pve, db):
    fake_pve.token_privilege_names = []
    fake_pve.vm_privilege_names = {vmid: sorted(MODE_1) for vmid in db.ready_vmids()}
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        login = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
        assert login.status_code == 200
        bodies = [login.text, client.get("/api/me").text, client.get("/api/vms").text]
    assert not any(name in body for name in MODE_1 for body in bodies)
    assert not any("/vms/" in body or "acl" in body.lower() for body in bodies)
