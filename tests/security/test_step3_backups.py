"""バックアップの認可、所有権、上限、漏えい、VM の削除を確認する（REQ-302、REQ-307、REQ-308）。"""
import json

import pytest

from tests.fakes import SECRET_NODE, SECRET_STORAGE, fake_uuid
from tests.security.conftest import ASSIGNED, MISSING, OTHER, OWN, settled, wait_for
from vm_portal.profile import MAX_BACKUPS

BACKUP_ID = "0123456789abcdef"
FORBIDDEN = [SECRET_NODE, SECRET_STORAGE, "UPID", "volid", "vzdump", "notes", '"node"', '"storage"']
REQUESTS = [
    ("GET", "/api/vms/{vmid}/backups"),
    ("POST", "/api/vms/{vmid}/backups"),
    ("POST", "/api/vms/{vmid}/backups/" + BACKUP_ID + "/restore"),
    ("DELETE", "/api/vms/{vmid}/backups/" + BACKUP_ID),
]


def items(user, vmid=OWN):
    return user.get(f"/api/vms/{vmid}/backups").json()["items"]


def run(user, db, vmid=OWN):
    assert user.post(f"/api/vms/{vmid}/backups").status_code == 202
    assert settled(db, vmid)


def vm_gone(db, vmid=OWN):
    return wait_for(lambda: db.owned_vm(db.tenant_id("tenant-a"), vmid) is None)


# 認可
@pytest.mark.parametrize("method,path", REQUESTS)
def test_anonymous_is_rejected(client, step3, fake_pve, method, path):
    fake_pve.calls.clear()
    assert client.request(method, path.format(vmid=OWN)).status_code == 401
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path", REQUESTS)
@pytest.mark.parametrize("user", ["alice", "norole"])
def test_lower_roles_are_rejected(login, step3, fake_pve, user, method, path):
    client = login(user)
    fake_pve.calls.clear()
    assert client.request(method, path.format(vmid=OWN)).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path", REQUESTS)
@pytest.mark.parametrize("mode", [1, 2])
def test_lower_mode_is_rejected(login, step3, fake_pve, mode, method, path):
    step3.set_tenant_mode("tenant-a", mode)
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.request(method, path.format(vmid=OWN)).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path", REQUESTS)
def test_other_tenant_vm_looks_missing(login, step3, fake_pve, method, path):
    carol = login("carol")
    fake_pve.calls.clear()
    other = carol.request(method, path.format(vmid=OTHER))
    missing = carol.request(method, path.format(vmid=MISSING))
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path", REQUESTS)
def test_assigned_vm_is_not_supported(login, step3, fake_pve, method, path):
    carol = login("carol")
    fake_pve.calls.clear()
    response = carol.request(method, path.format(vmid=ASSIGNED))
    assert (response.status_code, response.json()) == (403, {"error": "not_supported"})
    assert fake_pve.calls == []


# 所有権
def test_other_tenant_backup_id_is_rejected(login, step3, fake_pve):
    carol, bob = login("carol"), login("bob")
    run(bob, step3, OTHER)
    backup_id = items(bob, OTHER)[0]["id"]
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 404
    assert carol.delete(f"/api/vms/{OWN}/backups/{backup_id}").status_code == 404
    assert fake_pve.restored == []
    assert len(fake_pve.backups) == 1


def test_backups_on_pve_without_record_are_hidden(login, step3, fake_pve):
    # 管理者の定期バックアップや、同じ VM ID の前の VM のバックアップ
    fake_pve._new_volume(OWN)
    assert items(login("carol")) == []


def test_reused_vmid_cannot_reach_previous_backups(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    # VM ID が別の VM に再利用され、新しい固有値で登録し直された
    new_uuid = "00000000-0000-4000-8000-999999999999"
    fake_pve.uuids[OWN] = new_uuid
    step3._execute("UPDATE vm_ownership SET vm_uuid = ? WHERE vmid = ?", (new_uuid, OWN))
    assert items(carol) == []
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 404
    assert carol.delete(f"/api/vms/{OWN}/backups/{backup_id}").status_code == 404
    assert fake_pve.restored == []
    assert len(fake_pve.backups) == 1


@pytest.mark.parametrize("backup_id", ["current", "abc", "0123456789ABCDEF", "nfs:backup%2Fother.vma.zst"])
def test_invalid_backup_id_is_rejected(login, step3, fake_pve, backup_id):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code in (400, 404, 405)
    assert carol.delete(f"/api/vms/{OWN}/backups/{backup_id}").status_code in (400, 404, 405)
    assert fake_pve.calls == []


# 渡すパラメータ
def test_vzdump_receives_only_portal_values(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.calls.clear()
    response = carol.post(
        f"/api/vms/{OWN}/backups?all=1&dumpdir=/tmp&script=/x&storage=evil&mode=stop",
        json={"mode": "stop", "dumpdir": "/tmp"},
    )
    assert response.status_code == 202
    assert settled(step3)
    call = next(c for c in fake_pve.calls if c[1].endswith("/vzdump"))
    assert call[3].decode() == f"vmid={OWN}&storage={SECRET_STORAGE}&mode=snapshot&compress=zstd&remove=0"
    assert call[2] == ""


def test_restore_receives_only_recorded_archive(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    response = carol.post(
        f"/api/vms/{OWN}/backups/{backup_id}/restore?start=1&storage=evil&unique=1", json={"start": 1},
    )
    assert response.status_code == 202
    assert settled(step3)
    assert fake_pve.restored == [{
        "vmid": str(OWN), "archive": f"{SECRET_STORAGE}:backup/vzdump-qemu-{OWN}-1.vma.zst", "force": "1",
    }]


def test_not_configured_storage_is_reported(tmp_path, step3, fake_pve):
    import dataclasses

    from fastapi.testclient import TestClient

    from tests.conftest import PASSWORD
    from tests.fakes import ORIGIN, settings_for
    from vm_portal.app import create_app

    settings = dataclasses.replace(settings_for(tmp_path), vm_storage="", backup_storage="")
    app = create_app(settings, pve=fake_pve.client(), db=step3)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as carol:
        assert carol.post("/api/login", json={"username": "carol", "password": PASSWORD}).status_code == 200
        response = carol.post(f"/api/vms/{OWN}/backups")
    assert (response.status_code, response.json()) == (503, {"error": "not_configured"})
    assert step3.operation(OWN) is None


# 動作
def test_lifecycle(login, step3, fake_pve):
    carol = login("carol")
    assert items(carol) == []
    run(carol, step3)
    listed = items(carol)
    assert [(row["size_bytes"], row["state"]) for row in listed] == [(1024, "ready")]
    backup_id = listed[0]["id"]
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    assert settled(step3)
    assert carol.delete(f"/api/vms/{OWN}/backups/{backup_id}").status_code == 202
    assert settled(step3)
    assert items(carol) == []
    assert fake_pve.backups == []


def test_restore_needs_stopped_vm(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    fake_pve.vms[OWN]["status"] = "running"
    response = carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore")
    assert (response.status_code, response.json()) == (409, {"error": "must_be_stopped"})
    assert fake_pve.restored == []


def test_restore_forgets_snapshots(login, step3):
    carol = login("carol")
    assert carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"}).status_code == 202
    assert settled(step3)
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    assert settled(step3)
    assert step3.snapshots(OWN, fake_uuid(OWN)) == []


def test_vm_stays_visible_while_restoring(login, step3, fake_pve):
    # リストアの間は PVE の設定から固有値が消える。別の VM に入れ替わったと判断しない
    carol = login("carol")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    fake_pve.config_blanked.add(OWN)

    row = next(vm for vm in carol.get("/api/vms").json() if vm["vmid"] == OWN)
    assert (row["status"], row["name"]) == ("restoring", "own-vm")
    snapshots = carol.get(f"/api/vms/{OWN}/snapshots")
    assert (snapshots.status_code, snapshots.json()["busy"]) == (200, True)
    backups = carol.get(f"/api/vms/{OWN}/backups")
    assert (backups.status_code, backups.json()["busy"]) == (200, True)
    assert [item["id"] for item in backups.json()["items"]] == [backup_id]
    assert carol.get(f"/api/vms/{OWN}/ha").status_code == 200
    # 操作は受け付けない
    assert carol.post(f"/api/vms/{OWN}/power", json={"action": "start"}).status_code == 404
    assert carol.post(f"/api/vms/{OWN}/backups").status_code == 404
    assert carol.delete(f"/api/vms/{OWN}").status_code == 404
    assert OWN in fake_pve.vms


def test_restoring_state_is_not_visible_to_other_tenant(login, step3, fake_pve):
    carol, bob = login("carol"), login("bob")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    assert OWN not in [vm["vmid"] for vm in bob.get("/api/vms").json()]
    assert bob.get(f"/api/vms/{OWN}/snapshots").status_code == 404


def test_failed_restore_keeps_snapshot_records(login, step3, fake_pve):
    carol = login("carol")
    assert carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"}).status_code == 202
    assert settled(step3)
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    fake_pve.operation_task_fails = True
    assert carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore").status_code == 202
    assert settled(step3)
    assert len(step3.snapshots(OWN, fake_uuid(OWN))) == 1
    assert step3.audit_entries()[-1]["result"] == "failed"


def test_failed_run_leaves_no_record(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_task_fails = True
    run(carol, step3)
    assert items(carol) == []


def test_two_new_volumes_are_not_claimed(login, step3, fake_pve):
    # 管理者の定期バックアップと重なると、どちらが自分のものか分からない
    carol = login("carol")
    fake_pve.backup_extra_volume = True
    run(carol, step3)
    assert items(carol) == []
    assert wait_for(lambda: step3.audit_entries()[-1]["result"] == "ambiguous")


def test_volume_older_than_task_is_not_claimed(login, step3, fake_pve):
    carol = login("carol")
    original = fake_pve._new_volume

    def old_volume(vmid):
        original(vmid)
        fake_pve.backups[-1]["ctime"] = 1
    fake_pve._new_volume = old_volume
    run(carol, step3)
    assert items(carol) == []


def test_backup_not_listed_by_pve_keeps_record_and_usage(login, step3, fake_pve):
    # 別のノードから見えないだけかもしれない。記録を消すと上限が戻り、実体だけが残る
    carol = login("carol")
    for _ in range(MAX_BACKUPS):
        run(carol, step3)
    fake_pve.backups_hidden = True
    body = carol.get(f"/api/vms/{OWN}/backups").json()
    assert [row["state"] for row in body["items"]] == ["missing"] * MAX_BACKUPS
    assert body["capacity"]["used_bytes"] > 0
    response = carol.post(f"/api/vms/{OWN}/backups")
    assert (response.status_code, response.json()) == (403, {"error": "backup_limit"})


def test_failed_delete_restores_backup(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    backup_id = items(carol)[0]["id"]
    fake_pve.volume_delete_fails = True
    assert carol.delete(f"/api/vms/{OWN}/backups/{backup_id}").status_code == 502
    assert [row["state"] for row in items(carol)] == ["ready"]


# 上限
def test_limit_per_vm(login, step3):
    carol = login("carol")
    for _ in range(MAX_BACKUPS):
        run(carol, step3)
    response = carol.post(f"/api/vms/{OWN}/backups")
    assert (response.status_code, response.json()) == (403, {"error": "backup_limit"})
    assert carol.get(f"/api/vms/{OWN}/backups").json()["limit"] == MAX_BACKUPS


def test_capacity_defaults_to_disk_quota(login, step3):
    carol = login("carol")
    run(carol, step3)
    step3.set_tenant_quota("tenant-a", 10, 8192, 0)
    response = carol.post(f"/api/vms/{OWN}/backups")
    assert (response.status_code, response.json()) == (403, {"error": "backup_capacity"})


def test_capacity_can_differ_from_disk_quota(login, step3):
    carol = login("carol")
    step3.set_tenant_quota("tenant-a", 10, 8192, 0)
    step3.set_tenant_backup_quota("tenant-a", 1)
    body = carol.get(f"/api/vms/{OWN}/backups").json()
    assert body["capacity"] == {"limit_bytes": 1024**3, "used_bytes": 0}
    run(carol, step3)
    assert carol.get(f"/api/vms/{OWN}/backups").json()["capacity"]["used_bytes"] == 1024


def test_capacity_counts_whole_tenant_only(login, step3, fake_pve):
    carol, bob = login("carol"), login("bob")
    step3.set_tenant_quota("tenant-b", 10, 8192, 0)
    step3.set_tenant_backup_quota("tenant-b", 1)
    run(carol, step3)
    assert bob.get(f"/api/vms/{OTHER}/backups").json()["capacity"]["used_bytes"] == 0


def test_operation_excludes_snapshot_on_same_vm(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups").status_code == 202
    response = carol.post(f"/api/vms/{OWN}/snapshots", json={"name": "s"})
    assert (response.status_code, response.json()) == (409, {"error": "busy"})


# VM の削除（REQ-308）
def test_vm_with_backups_needs_explicit_consent(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    response = carol.delete(f"/api/vms/{OWN}")
    assert (response.status_code, response.json()) == (409, {"error": "has_backups"})
    assert OWN in fake_pve.vms
    assert len(fake_pve.backups) == 1


def test_vm_delete_with_consent_removes_backups_first(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    run(carol, step3)
    fake_pve._new_volume(OWN)  # 管理者のバックアップ
    fake_pve.calls.clear()
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert vm_gone(step3)
    assert OWN not in fake_pve.vms
    # ポータルの記録にないものは消さない
    assert [b["volid"] for b in fake_pve.backups] == [f"{SECRET_STORAGE}:backup/vzdump-qemu-{OWN}-3.vma.zst"]
    methods = [(c[0], "content" in c[1]) for c in fake_pve.calls if c[0] == "DELETE"]
    assert methods == [("DELETE", True), ("DELETE", True), ("DELETE", False)]


def test_failed_backup_delete_keeps_vm(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    fake_pve.volume_delete_fails = True
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert wait_for(lambda: step3.owned_vm(step3.tenant_id("tenant-a"), OWN)["state"] == "ready")
    assert OWN in fake_pve.vms
    assert any(e["result"] == "backup_delete_failed" for e in step3.audit_entries())
    assert len(items(carol)) == 1


def test_mode_2_tenant_can_still_delete_vm_with_backups(login, step3, fake_pve):
    carol = login("carol")
    run(carol, step3)
    step3.set_tenant_mode("tenant-a", 2)
    assert carol.delete(f"/api/vms/{OWN}").status_code == 409
    assert carol.delete(f"/api/vms/{OWN}?delete_backups=true").status_code == 202
    assert vm_gone(step3)


def test_vm_without_backups_needs_no_consent(login, step3, fake_pve):
    carol = login("carol")
    assert carol.delete(f"/api/vms/{OWN}").status_code == 202
    assert vm_gone(step3)


def test_vm_with_unused_disk_is_not_deleted(login, step3, fake_pve):
    # リストアで同じ VM ID の別のディスクが取り込まれると、削除で一緒に消える
    carol = login("carol")
    fake_pve.unused_disk = True
    response = carol.delete(f"/api/vms/{OWN}?delete_backups=true")
    assert (response.status_code, response.json()) == (409, {"error": "needs_admin"})
    assert OWN in fake_pve.vms
    assert step3.audit_entries()[-1]["result"] == "needs_admin"


# 漏えい
def test_responses_hide_internal_values(login, step3):
    carol = login("carol")
    responses = [carol.post(f"/api/vms/{OWN}/backups")]
    assert settled(step3)
    responses.append(carol.get(f"/api/vms/{OWN}/backups"))
    backup_id = items(carol)[0]["id"]
    responses.append(carol.post(f"/api/vms/{OWN}/backups/{backup_id}/restore"))
    assert settled(step3)
    responses.append(carol.delete(f"/api/vms/{OWN}/backups/{backup_id}"))
    for response in responses:
        text = response.text + json.dumps(dict(response.headers))
        for word in FORBIDDEN:
            assert word not in text, word


def test_list_contains_only_public_fields(login, step3):
    carol = login("carol")
    run(carol, step3)
    body = carol.get(f"/api/vms/{OWN}/backups").json()
    assert set(body) == {"items", "limit", "busy", "capacity"}
    assert set(body["items"][0]) == {"id", "created_at", "size_bytes", "state"}


def test_operations_are_audited(login, step3):
    carol = login("carol")
    run(carol, step3)
    assert wait_for(lambda: step3.audit_entries()[-1]["result"] == "ok")
    entries = [(e["actor"], e["action"], e["target"], e["result"]) for e in step3.audit_entries()]
    assert ("carol", "vm.backup.run", f"vm:{OWN}", "requested") in entries
    assert ("carol", "vm.backup.run", f"vm:{OWN}", "accepted") in entries
    assert ("carol", "vm.backup.run", f"vm:{OWN}", "ok") in entries
