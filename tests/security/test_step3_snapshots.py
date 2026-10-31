"""スナップショットの認可、入力、上限、漏えいを確認する（REQ-301、REQ-307）。"""
import json
import time

import pytest

from tests.fakes import SECRET_NODE, SECRET_STORAGE, SECRET_UPID, fake_uuid
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix
from vm_portal.profile import MAX_SNAPSHOTS

OWN, ASSIGNED, OTHER, MISSING = 9011, 9001, 9012, 9999
SNAPSHOT_ID = "0123456789abcdef"
FORBIDDEN = [SECRET_NODE, SECRET_STORAGE, SECRET_UPID, "UPID", "secret-digest", "snapname", '"node"', "vp0", "description"]


@pytest.fixture
def step3(db, fake_pve):
    """carol（tenant-a、モード 3）が作成した VM と、他テナントの作成した VM を用意する。"""
    db.set_tenant_mode("tenant-a", 3)
    db.set_tenant_mode("tenant-b", 3)
    db.set_user_roles("bob", ["step3-manager"])
    a, b = db.tenant_id("tenant-a"), db.tenant_id("tenant-b")
    for vmid, tenant_id, name in ((OWN, a, "own-vm"), (OTHER, b, "other-vm")):
        fake_pve.vms[vmid] = {"name": name, "status": "stopped"}
        db.assign_vm(vmid, tenant_id, fake_uuid(vmid))
        db._execute("UPDATE vm_ownership SET origin = 'created', name = ? WHERE vmid = ?", (name, vmid))
    return db


def wait_for(condition, seconds=3):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def items(user, vmid=OWN):
    return user.get(f"/api/vms/{vmid}/snapshots").json()["items"]


def create(user, name="before-update", vmid=OWN):
    return user.post(f"/api/vms/{vmid}/snapshots", json={"name": name})


def settled(db, vmid=OWN):
    return wait_for(lambda: db.operation(vmid) is None)


REQUESTS = [
    ("GET", "/api/vms/{vmid}/snapshots", None),
    ("POST", "/api/vms/{vmid}/snapshots", {"name": "x"}),
    ("DELETE", "/api/vms/{vmid}/snapshots/" + SNAPSHOT_ID, None),
    ("POST", "/api/vms/{vmid}/snapshots/" + SNAPSHOT_ID + "/rollback", None),
]


# 認可
@pytest.mark.parametrize("method,path,body", REQUESTS)
def test_anonymous_is_rejected(client, step3, fake_pve, method, path, body):
    fake_pve.calls.clear()
    assert client.request(method, path.format(vmid=OWN), json=body).status_code == 401
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", REQUESTS)
@pytest.mark.parametrize("user", ["alice", "norole"])
def test_lower_roles_are_rejected_even_in_mode_3(login, step3, fake_pve, user, method, path, body):
    client = login(user)
    fake_pve.calls.clear()
    assert client.request(method, path.format(vmid=OWN), json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("method,path,body", REQUESTS)
def test_lower_mode_is_rejected(login, step3, fake_pve, mode, method, path, body):
    step3.set_tenant_mode("tenant-a", mode)
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.request(method, path.format(vmid=OWN), json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", REQUESTS)
def test_other_tenant_vm_looks_missing(login, step3, fake_pve, method, path, body):
    carol = login("carol")
    fake_pve.calls.clear()
    other = carol.request(method, path.format(vmid=OTHER), json=body)
    missing = carol.request(method, path.format(vmid=MISSING), json=body)
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", REQUESTS)
def test_assigned_vm_is_not_supported(login, step3, fake_pve, method, path, body):
    carol = login("carol")
    fake_pve.calls.clear()
    response = carol.request(method, path.format(vmid=ASSIGNED), json=body)
    assert response.status_code == 403
    assert response.json() == {"error": "not_supported"}
    assert fake_pve.calls == []


def test_other_tenant_snapshot_id_is_rejected(login, step3):
    carol, bob = login("carol"), login("bob")
    assert create(bob, vmid=OTHER).status_code == 202
    assert settled(step3, OTHER)
    snapshot_id = items(bob, OTHER)[0]["id"]
    # 自分の VM のパスに他の VM のスナップショットを指定しても、見つからない
    assert carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback").status_code == 404
    assert carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}").status_code == 404
    assert [row["id"] for row in items(bob, OTHER)] == [snapshot_id]


def test_reused_vmid_hides_previous_snapshots(login, step3, fake_pve):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    # 同じ VM ID の別の VM に入れ替わると、VM そのものが見つからない
    fake_pve.uuids[OWN] = "00000000-0000-4000-8000-999999999999"
    assert carol.get(f"/api/vms/{OWN}/snapshots").status_code == 404
    assert create(carol).status_code == 404


def test_step2_role_has_no_snapshot_capability():
    matrix = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")
    assert not {cap for cap in matrix.capabilities_for(["step2-creator"], 3) if cap.startswith("vm.snapshot")}


# 入力
@pytest.mark.parametrize("body", [
    {},
    {"name": ""},
    {"name": "x" * 41},
    {"name": "line\nbreak"},
    {"name": "ok", "vmstate": 1},
    {"name": "ok", "snapname": "evil"},
    {"name": "ok", "description": "x"},
    {"name": "ok", "node": "other"},
    {"name": 1},
])
def test_create_rejects_unlisted_input(login, step3, fake_pve, body):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/snapshots", json=body).status_code == 400
    assert fake_pve.calls == []


def test_portal_chooses_snapshot_name_and_never_saves_memory(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.calls.clear()
    assert create(carol, "$(reboot); ../x").status_code == 202
    assert settled(step3)
    call = next(c for c in fake_pve.calls if c[0] == "POST" and c[1].endswith("/snapshot"))
    assert call[1] == f"/nodes/{SECRET_NODE}/qemu/{OWN}/snapshot"
    assert call[3].decode().startswith("snapname=vp")
    assert "vmstate" not in call[3].decode() and "reboot" not in call[3].decode()
    assert items(carol)[0]["name"] == "$(reboot); ../x"


@pytest.mark.parametrize("snapshot_id", ["current", "vzdump", "abc", "0123456789ABCDEF", "..%2F..%2Fconfig"])
def test_invalid_snapshot_id_is_rejected(login, step3, fake_pve, snapshot_id):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback").status_code in (400, 404, 405)
    assert carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}").status_code in (400, 404, 405)
    assert fake_pve.calls == []


def test_rollback_and_delete_send_no_extra_parameters(login, step3, fake_pve):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    snapshot_id = items(carol)[0]["id"]
    fake_pve.calls.clear()
    assert carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback?start=1&force=1").status_code == 202
    assert settled(step3)
    assert carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}?force=1").status_code == 202
    assert settled(step3)
    changes = [c for c in fake_pve.calls if c[0] in ("POST", "DELETE")]
    assert [(c[2], c[3]) for c in changes] == [("", b""), ("", b"")]


# 動作
def test_lifecycle(login, step3, fake_pve):
    carol = login("carol")
    assert items(carol) == []
    assert create(carol, "first").status_code == 202
    assert settled(step3)
    listed = items(carol)
    assert [(row["name"], row["state"]) for row in listed] == [("first", "ready")]
    snapshot_id = listed[0]["id"]
    assert carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback").status_code == 202
    assert settled(step3)
    assert carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}").status_code == 202
    assert settled(step3)
    assert items(carol) == []
    assert fake_pve.snapshots[OWN] == []


def test_rollback_needs_stopped_vm(login, step3, fake_pve):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    snapshot_id = items(carol)[0]["id"]
    fake_pve.vms[OWN]["status"] = "running"
    response = carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback")
    assert (response.status_code, response.json()) == (409, {"error": "must_be_stopped"})
    assert step3.operation(OWN) is None


def test_running_vm_can_take_snapshot(login, step3, fake_pve):
    fake_pve.vms[OWN]["status"] = "running"
    assert create(login("carol")).status_code == 202


def test_failed_task_removes_pending_snapshot(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_task_fails = True
    assert create(carol).status_code == 202
    assert settled(step3)
    assert items(carol) == []
    assert step3.audit_entries()[-1]["result"] == "failed"


def test_refused_request_clears_operation(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_fails = True
    assert create(carol).status_code == 502
    assert step3.operation(OWN) is None
    fake_pve.operation_fails = False
    assert items(carol) == []


def test_unknown_result_blocks_vm_until_admin_clears(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_times_out = True
    assert create(carol).status_code == 502
    assert step3.operation(OWN) is not None
    fake_pve.operation_times_out = False
    assert create(carol).status_code == 409
    assert step3.clear_operation(OWN)
    assert step3.operation(OWN) is None
    assert items(carol) == []


def test_failed_delete_restores_snapshot(login, step3, fake_pve):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    snapshot_id = items(carol)[0]["id"]
    fake_pve.operation_task_fails = True
    assert carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}").status_code == 202
    assert settled(step3)
    assert [row["state"] for row in items(carol)] == ["ready"]


def test_snapshot_removed_outside_portal_is_forgotten(login, step3, fake_pve):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    fake_pve.snapshots[OWN].clear()
    assert items(carol) == []
    assert step3.snapshots(OWN, fake_uuid(OWN)) == []


def test_admin_snapshot_is_not_shown(login, step3, fake_pve):
    fake_pve.snapshots[OWN] = ["admin-before-maintenance"]
    assert items(login("carol")) == []


# 同時実行と上限
def test_second_operation_is_refused_while_busy(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_stays_running = True
    assert create(carol).status_code == 202
    response = create(carol)
    assert (response.status_code, response.json()) == (409, {"error": "busy"})


def test_vm_delete_is_refused_while_busy(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_stays_running = True
    assert create(carol).status_code == 202
    response = carol.delete(f"/api/vms/{OWN}")
    assert (response.status_code, response.json()) == (409, {"error": "busy"})
    assert OWN in fake_pve.vms


def test_limit_counts_pending_and_finished(login, step3):
    carol = login("carol")
    for index in range(MAX_SNAPSHOTS):
        assert create(carol, f"s{index}").status_code == 202
        assert settled(step3)
    response = create(carol, "over")
    assert (response.status_code, response.json()) == (403, {"error": "snapshot_limit"})
    assert len(items(carol)) == MAX_SNAPSHOTS
    assert carol.get(f"/api/vms/{OWN}/snapshots").json()["limit"] == MAX_SNAPSHOTS


def test_limit_applies_per_vm(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.vms[9013] = {"name": "second", "status": "stopped"}
    step3.assign_vm(9013, step3.tenant_id("tenant-a"), fake_uuid(9013))
    step3._execute("UPDATE vm_ownership SET origin = 'created' WHERE vmid = 9013")
    for index in range(MAX_SNAPSHOTS):
        create(carol, f"s{index}")
        assert settled(step3)
    assert create(carol, vmid=9013).status_code == 202


# 漏えい、記録
def test_responses_hide_internal_values(login, step3):
    carol = login("carol")
    responses = [create(carol, "visible")]
    assert settled(step3)
    responses.append(carol.get(f"/api/vms/{OWN}/snapshots"))
    snapshot_id = items(carol)[0]["id"]
    responses.append(carol.post(f"/api/vms/{OWN}/snapshots/{snapshot_id}/rollback"))
    assert settled(step3)
    responses.append(carol.delete(f"/api/vms/{OWN}/snapshots/{snapshot_id}"))
    for response in responses:
        text = response.text + json.dumps(dict(response.headers))
        for word in FORBIDDEN:
            assert word not in text, word


def test_list_contains_only_public_fields(login, step3):
    carol = login("carol")
    create(carol, "visible")
    assert settled(step3)
    body = carol.get(f"/api/vms/{OWN}/snapshots").json()
    assert set(body) == {"items", "limit"}
    assert set(body["items"][0]) == {"id", "name", "created_at", "state"}


def test_pve_failure_hides_details(login, step3, fake_pve):
    carol = login("carol")
    fake_pve.operation_fails = True
    response = create(carol)
    assert response.json() == {"error": "upstream_unavailable"}


def test_operations_are_audited(login, step3):
    carol = login("carol")
    create(carol)
    assert settled(step3)
    assert wait_for(lambda: step3.audit_entries()[-1]["result"] == "ok")
    entries = [(e["actor"], e["tenant"], e["action"], e["target"], e["result"]) for e in step3.audit_entries()]
    assert ("carol", "tenant-a", "vm.snapshot.create", f"vm:{OWN}", "requested") in entries
    assert ("carol", "tenant-a", "vm.snapshot.create", f"vm:{OWN}", "accepted") in entries
    assert ("carol", "tenant-a", "vm.snapshot.create", f"vm:{OWN}", "ok") in entries


def test_list_shows_protectable_only_to_step3(login, step3):
    rows = {vm["vmid"]: vm for vm in login("carol").get("/api/vms").json()}
    assert rows[OWN]["protectable"] is True
    assert rows[ASSIGNED]["protectable"] is False
    assert all("protectable" not in vm for vm in login("alice").get("/api/vms").json())


def test_unfinished_operation_resumes_after_restart(tmp_path, step3, fake_pve):
    from fastapi.testclient import TestClient

    from tests.fakes import ORIGIN, OPERATION_UPID, settings_for
    from vm_portal.app import create_app

    problem, op, _snapname = step3.begin_snapshot(OWN, fake_uuid(OWN), "pending", SECRET_NODE, "carol", MAX_SNAPSHOTS)
    assert problem is None
    step3.set_operation_task(op, OPERATION_UPID)
    with TestClient(create_app(settings_for(tmp_path), pve=fake_pve.client(), db=step3), base_url=ORIGIN):
        assert settled(step3)
    assert [row["state"] for row in step3.snapshots(OWN, fake_uuid(OWN))] == ["ready"]
