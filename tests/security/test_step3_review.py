"""攻撃者視点のレビューで再現した問題の回帰テスト。"""
import re
import sqlite3

import pytest

from tests.fakes import STEP3_VM_PATHS, fake_uuid
from tests.security import test_step3_backups, test_step3_ha, test_step3_snapshots
from tests.security.conftest import OTHER, OWN, settled, wait_for

SECOND = 9013
RULE_ID = "vp0123456789abcdef"


@pytest.fixture
def two_vms(step3, fake_pve):
    fake_pve.vms[SECOND] = {"name": "second", "status": "stopped"}
    step3.assign_vm(SECOND, step3.tenant_id("tenant-a"), fake_uuid(SECOND))
    step3._execute("UPDATE vm_ownership SET origin = 'created' WHERE vmid = ?", (SECOND,))
    return step3


def backups(user, vmid=OWN):
    return user.get(f"/api/vms/{vmid}/backups").json()["items"]


def run_backup(user, db, vmid=OWN):
    assert user.post(f"/api/vms/{vmid}/backups").status_code == 202
    assert settled(db, vmid)


def enable(user, *vmids):
    for vmid in vmids:
        assert user.put(f"/api/vms/{vmid}/ha", json={"enabled": True}).status_code == 200


def test_every_step3_vm_path_has_authorization_tests():
    """test_authorization の網羅の確認から外した経路は、ここで確かめる。"""
    templates = [
        *(path for _method, path in test_step3_backups.REQUESTS),
        *(path for _method, path, _body in test_step3_snapshots.REQUESTS),
        *(path for _method, path, _body in test_step3_ha.VM_REQUESTS),
    ]
    normalized = {
        re.sub(r"/backups/[0-9a-f]{16}", "/backups/{backup_id}", re.sub(r"/snapshots/[0-9a-f]{16}", "/snapshots/{snapshot_id}", path))
        for path in templates
    }
    assert normalized == STEP3_VM_PATHS


# 1. PVE の一覧にないバックアップ
def test_consented_delete_always_asks_pve_and_stops_when_it_refuses(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    fake_pve.backups.clear()  # 実体がない
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert wait_for(lambda: step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["state"] == "ready")
    assert OWN in fake_pve.vms
    assert len(step3.backups(OWN, step3.tenant_id("tenant-a"), fake_uuid(OWN))) == 1


def test_consented_delete_removes_volume_hidden_from_list(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    fake_pve.backups_hidden = True  # 一覧から見えないだけで、実体はある
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert wait_for(lambda: step3.owned_vm(step3.tenant_id("tenant-a"), OWN) is None)
    assert fake_pve.backups == []


# 2、3. 管理者のルール
def test_disable_does_not_rewrite_admin_rule(login, step3, fake_pve):
    carol = login("carol")
    enable(carol, OWN)
    fake_pve.ha_rules["admin-mix"] = {
        "rule": "admin-mix", "type": "resource-affinity", "affinity": "negative", "resources": f"vm:{OWN},vm:{OTHER}",
    }
    response = carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False})
    assert (response.status_code, response.json()) == (409, {"error": "in_rule"})
    assert fake_pve.ha_rules["admin-mix"]["resources"] == f"vm:{OWN},vm:{OTHER}"
    assert f"vm:{OWN}" in fake_pve.ha_resources


def test_disable_sends_purge_off(login, step3, fake_pve):
    # node-affinity のルールは読めないため、PVE に VM を外させない
    carol = login("carol")
    enable(carol, OWN)
    fake_pve.ha_rules["admin-node"]["resources"] = f"vm:{OWN}"
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False}).status_code == 200
    assert fake_pve.ha_rules["admin-node"]["resources"] == f"vm:{OWN}"
    delete = next(c for c in fake_pve.calls if c[0] == "DELETE" and "/cluster/ha/resources/" in c[1])
    assert delete[2] == "purge=0"


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_rule_cannot_conflict_with_admin_rule(login, two_vms, fake_pve, method):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    body = {"vmids": [OWN, SECOND], "affinity": "positive"}
    path = "/api/affinity-rules"
    if method == "PUT":
        path = f"{path}/{carol.post(path, json=body).json()['id']}"
    fake_pve.ha_rules["admin-mix"] = {
        "rule": "admin-mix", "type": "resource-affinity", "affinity": "negative", "resources": f"vm:{OWN},vm:{SECOND},vm:{OTHER}",
    }
    response = carol.request(method, path, json=body)
    assert (response.status_code, response.json()) == (409, {"error": "already_in_rule"})
    assert fake_pve.ha_rules["admin-mix"]["resources"] == f"vm:{OWN},vm:{SECOND},vm:{OTHER}"


# 4. 管理者の設定変更の巻き戻し
@pytest.mark.parametrize("change", [
    {"net0": "virtio,bridge=vmbr-quarantine"},
    {"net0": "virtio,bridge=vmbr-secret,tag=99"},
    {"memory": 512},
    {"cores": 8},
    {"scsi1": "storage:vm-disk-2,size=100G"},
])
def test_rollback_and_restore_refuse_after_admin_changes_config(login, step3, fake_pve, change):
    carol = login("carol")
    assert carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"}).status_code == 202
    assert settled(step3)
    run_backup(carol, step3)
    snapshot_id = carol.get(f"/api/vms/{OWN}/snapshots").json()["items"][0]["id"]
    backup_id = backups(carol)[0]["id"]
    fake_pve.config_extra = change
    fake_pve.calls.clear()
    for path in (f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback", f"/api/vms/{OWN}/backups/{backup_id}/restore"):
        response = carol.post(path)
        assert (response.status_code, response.json()) == (409, {"error": "config_changed"})
    assert not [c for c in fake_pve.calls if c[0] == "POST"]
    assert fake_pve.restored == []


def test_rollback_and_restore_work_when_config_is_unchanged(login, step3):
    carol = login("carol")
    assert carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"}).status_code == 202
    assert settled(step3)
    snapshot_id = carol.get(f"/api/vms/{OWN}/snapshots").json()["items"][0]["id"]
    assert carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback").status_code == 202


# 5. 同時のバックアップ
def test_concurrent_backups_reserve_capacity(login, two_vms, fake_pve):
    carol = login("carol")
    two_vms._execute("UPDATE vm_ownership SET disk_gb = 1 WHERE vmid IN (?, ?)", (OWN, SECOND))
    two_vms.set_tenant_backup_quota("tenant-a", 1)
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups").status_code == 202
    response = carol.post(f"/api/vms/{SECOND}/backups")
    assert (response.status_code, response.json()) == (403, {"error": "backup_capacity"})


# 6. 削除と完了の競合
def test_backup_finishing_during_delete_needs_consent(login, step3, fake_pve):
    carol = login("carol")
    state = carol.app.state
    original = state.pve.vm_status

    async def finish_backup_meanwhile(vmid, node=None):
        tenant_id = step3.tenant_id("tenant-a")
        if not step3.backups(OWN, tenant_id, fake_uuid(OWN)):
            problem, op = step3.begin_backup(OWN, tenant_id, fake_uuid(OWN), "node", "carol", 3)
            assert problem is None
            assert step3.finish_operation(op, True, {"volid": "storage:backup/a.vma.zst", "size": 1, "ctime": 1})
        return await original(vmid, node=node)

    state.pve.vm_status = finish_backup_meanwhile
    response = carol.delete(f"/api/vms/{OWN}")
    assert (response.status_code, response.json()) == (409, {"error": "has_backups"})
    assert step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["state"] == "ready"
    assert OWN in fake_pve.vms


# 7. ロールを持たない利用者
def test_step2_role_cannot_delete_backups_through_vm_delete(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    step3.set_user_roles("carol", ["step2-creator"])
    response = carol.delete(f"/api/vms/{OWN}?delete_backups=true")
    assert (response.status_code, response.json()) == (403, {"error": "backups_forbidden"})
    assert len(fake_pve.backups) == 1
    assert OWN in fake_pve.vms
    assert step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["state"] == "ready"


# 8. リストアの失敗
def restore(user, db):
    backup_id = backups(user)[0]["id"]
    assert user.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    assert settled(db)


def test_failed_restore_stays_listed_and_keeps_backups(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    fake_pve.operation_task_fails = True
    fake_pve.restore_blanks_config = True
    restore(carol, step3)
    assert wait_for(lambda: step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["restore_failed"] == 1)
    row = next(vm for vm in carol.get("/api/vms").json() if vm["vmid"] == OWN)
    assert (row["status"], row["name"]) == ("restore_failed", "own-vm")
    assert len(step3.backups(OWN, step3.tenant_id("tenant-a"), fake_uuid(OWN))) == 1
    # 操作は受け付けない
    assert carol.post(f"/api/vms/{OWN}/power", json={"action": "start"}).status_code == 404
    assert carol.delete(f"/api/vms/{OWN}").status_code == 404
    # 管理者が回復して解除すると、元に戻る
    fake_pve.config_blanked.clear()
    fake_pve.operation_task_fails = False
    assert step3.clear_restore_failed(OWN) == 1
    assert next(vm for vm in carol.get("/api/vms").json() if vm["vmid"] == OWN)["status"] == "stopped"


def test_restore_failure_with_intact_vm_is_not_flagged(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    fake_pve.operation_task_fails = True
    restore(carol, step3)
    assert wait_for(lambda: step3.audit_entries()[-1]["result"] == "failed")
    assert step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["restore_failed"] == 0


# 10. 止まったリストアの間の別の VM
def test_ha_read_during_restore_rejects_different_vm(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    backup_id = backups(carol)[0]["id"]
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    fake_pve.uuids[OWN] = "00000000-0000-4000-8000-999999999999"
    assert carol.get(f"/api/vms/{OWN}/ha").status_code == 404


# 11. 裏の処理の例外
def test_watch_retries_after_database_error(login, step3, monkeypatch):
    carol = login("carol")
    original = step3.finish_operation
    failures = []

    def flaky(op, succeeded, backup=None):
        if not failures:
            failures.append(1)
            raise sqlite3.OperationalError("database is locked")
        return original(op, succeeded, backup)

    monkeypatch.setattr(step3, "finish_operation", flaky)
    assert carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"}).status_code == 202
    assert settled(step3)
    assert failures == [1]
    assert [row["state"] for row in step3.snapshots(OWN, fake_uuid(OWN))] == ["ready"]


# 13. 監査ログ
def test_rule_removed_with_vm_is_audited(login, two_vms, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    rule_id = carol.post("/api/affinity-rules", json={"vmids": [OWN, SECOND], "affinity": "positive"}).json()["id"]
    assert carol.delete(f"/api/vms/{OWN}").status_code == 202
    assert wait_for(lambda: two_vms.owned_vm(two_vms.tenant_id("tenant-a"), OWN) is None)
    entries = [(e["action"], e["target"], e["result"]) for e in two_vms.audit_entries()]
    assert ("vm.affinity.delete", f"rule:{rule_id}", "ok") in entries


def test_backups_removed_with_vm_are_audited(login, step3):
    carol = login("carol")
    run_backup(carol, step3)
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert wait_for(lambda: step3.owned_vm(step3.tenant_id("tenant-a"), OWN) is None)
    entries = [(e["action"], e["target"], e["result"]) for e in step3.audit_entries()]
    assert ("vm.backup.delete", f"vm:{OWN}", "ok") in entries


def test_probing_rule_id_is_audited(login, step3):
    carol = login("carol")
    assert carol.delete(f"/api/affinity-rules/{RULE_ID}").status_code == 404
    last = step3.audit_entries()[-1]
    assert (last["action"], last["target"], last["result"]) == ("vm.affinity.access", f"rule:{RULE_ID}", "not_found")


# 14. VM の削除だけが失敗
def test_refused_vm_delete_is_recorded_as_such(login, step3, fake_pve):
    carol = login("carol")
    run_backup(carol, step3)
    fake_pve.vm_delete_refused = True
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert wait_for(lambda: any(e["result"] == "vm_delete_failed" for e in step3.audit_entries()))
    assert step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["state"] == "ready"
    assert not any(e["result"] == "backup_delete_failed" for e in step3.audit_entries())


# 16. ノード数の推測
@pytest.mark.parametrize("count", [2, 3, 4, 8])
def test_unowned_vms_never_reveal_node_count(login, step3, fake_pve, count):
    carol = login("carol")
    fake_pve.calls.clear()
    body = {"vmids": list(range(9900, 9900 + count)), "affinity": "negative"}
    response = carol.post("/api/affinity-rules", json=body)
    assert (response.status_code, response.json()) == (404, {"error": "not_found"})
