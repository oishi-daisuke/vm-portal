"""作成と削除の裏処理、実サーバーでの切断の監査、連打の上限を確認する。2 回目のレビューの回帰テスト。"""
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from websockets.sync.client import connect

from tests.conftest import PASSWORD
from tests.fakes import fake_uuid, settings_for
from vm_portal import auth
from vm_portal.app import COOKIE, create_app
from vm_portal.console import RFB_VERSION

NEW = 9011


def body(**overrides):
    return {
        "vmid": NEW, "name": "new-vm", "iso_id": "debian", "disks": [{"size_gb": 1}],
        "memory_mb": 256, "network_id": "lan", **overrides,
    }


@pytest.fixture
def carol(login, db):
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.add_iso("debian", "Debian", "s:iso/d.iso")
    db.add_network("lan", "LAN", "vmbr0", None)
    db.allow_network(db.tenant_id("tenant-a"), "lan")
    return login("carol")


def tenant_row(db, vmid=NEW):
    return db.owned_vm(db.tenant_id("tenant-a"), vmid)


def wait_until(predicate, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def create_audit(db):
    return [e["result"] for e in db.audit_entries() if e["action"] == "vm.create"]


def test_failed_task_does_not_adopt_vm_with_same_name(carol, db, fake_pve):
    # 作成タスクが失敗した後に、同じ ID と名前の基盤用 VM が現れても取り込まない
    fake_pve.create_silently_fails = True
    assert carol.post("/api/vms", json=body()).status_code == 202
    fake_pve.vms[NEW] = {"name": "new-vm", "status": "running", "tags": "vm-portal-infra"}
    assert wait_until(lambda: tenant_row(db) is None)
    assert carol.get(f"/api/vms/{NEW}").status_code == 404
    assert carol.delete(f"/api/vms/{NEW}").status_code == 404
    assert NEW in fake_pve.vms


def test_unreachable_task_keeps_reservation(carol, db, fake_pve):
    # PVE に聞けない間に予約を解除すると、持ち主のない VM とクォータの超過につながる
    fake_pve.task_unreachable = True
    assert carol.post("/api/vms", json=body()).status_code == 202
    time.sleep(0.3)
    assert tenant_row(db)["state"] == "creating"
    fake_pve.task_unreachable = False
    assert wait_until(lambda: tenant_row(db)["state"] == "ready")
    assert tenant_row(db)["vm_uuid"] == fake_uuid(NEW)


def test_create_timeout_keeps_reservation_and_quota(carol, db, fake_pve):
    db.set_tenant_quota("tenant-a", 4, 4096, 100)  # 既存の 3 台と、この 1 台で上限
    fake_pve.create_times_out = True
    assert carol.post("/api/vms", json=body()).status_code == 502
    assert tenant_row(db)["state"] == "creating"
    assert create_audit(db)[-1] == "unknown"
    fake_pve.create_times_out = False
    assert carol.post("/api/vms", json=body(vmid=9012)).status_code == 403
    assert carol.get(f"/api/vms/{NEW}").status_code == 404


def test_row_with_unknown_result_is_not_adopted_on_restart(tmp_path, db, fake_pve):
    from fastapi.testclient import TestClient

    from tests.fakes import ORIGIN

    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.reserve_vm(db.tenant_id("tenant-a"), NEW, "new-vm", "secret-node-1", 1, 1)
    fake_pve.vms[NEW] = {"name": "new-vm", "status": "running"}
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db)
    with TestClient(app, base_url=ORIGIN):
        time.sleep(0.2)
    assert tenant_row(db)["state"] == "creating"
    assert tenant_row(db)["vm_uuid"] == ""


def test_stale_create_does_not_touch_new_reservation(carol, db, fake_pve):
    # 作成中に管理者が解除して作り直しても、古い処理は新しい予約を変えない
    fake_pve.create_stays_locked = True
    assert carol.post("/api/vms", json=body()).status_code == 202
    db.unassign_vm(NEW)
    db.reserve_vm(db.tenant_id("tenant-a"), NEW, "second", "secret-node-1", 1, 1)
    fake_pve.create_stays_locked = False
    assert wait_until(lambda: create_audit(db)[-1] == "abandoned")
    row = tenant_row(db)
    assert (row["name"], row["state"]) == ("second", "creating")


def wait_ready(db):
    assert wait_until(lambda: tenant_row(db) and tenant_row(db)["state"] == "ready")


def test_delete_timeout_keeps_checking_until_vm_is_gone(carol, db, fake_pve):
    carol.post("/api/vms", json=body())
    wait_ready(db)
    fake_pve.delete_times_out = True
    assert carol.delete(f"/api/vms/{NEW}").status_code == 502
    # VM は消えているので、確認の後で所有権を解除する
    assert wait_until(lambda: tenant_row(db) is None)


def test_failed_delete_task_restores_vm(carol, db, fake_pve):
    carol.post("/api/vms", json=body())
    wait_ready(db)
    fake_pve.delete_task_fails = True
    assert carol.delete(f"/api/vms/{NEW}").status_code == 202
    assert wait_until(lambda: tenant_row(db)["state"] == "ready")
    assert NEW in fake_pve.vms
    assert carol.get(f"/api/vms/{NEW}").status_code == 200


def test_single_blank_listing_does_not_release_vm(carol, db, fake_pve):
    carol.post("/api/vms", json=body())
    wait_ready(db)
    fake_pve.delete_times_out = True
    fake_pve.delete_task_fails = True  # VM は残る
    assert carol.delete(f"/api/vms/{NEW}").status_code == 502
    original = fake_pve._resources
    blanks = iter([[]])
    fake_pve._resources = lambda: next(blanks, None) or original()
    time.sleep(0.2)
    assert tenant_row(db) is not None


@pytest.mark.parametrize("stale", [{}, {"status": "running"}])
def test_list_status_comes_from_vm_not_stale_resources(login, fake_pve, stale):
    # 作成直後の VM は /cluster/resources の状態が欠けるか、前の VM の値になる
    alice = login("alice")
    original = fake_pve._resources
    fake_pve._resources = lambda: [{**{k: v for k, v in vm.items() if k != "status"}, **stale} for vm in original()]
    assert alice.get("/api/vms").json()[0]["status"] == "stopped"


def test_login_counter_recovers_after_database_error(app, db, monkeypatch):
    from fastapi.testclient import TestClient

    from tests.fakes import ORIGIN

    original = db.user_by_name
    monkeypatch.setattr(db, "user_by_name", lambda _name: (_ for _ in ()).throw(ValueError("boom")))
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, raise_server_exceptions=False) as client:
        for _ in range(auth.MAX_CONCURRENT_LOGINS + 1):
            assert client.post("/api/login", json={"username": "alice", "password": "wrong"}).status_code == 500
        monkeypatch.setattr(db, "user_by_name", original)
        app.state.login_guard._failures.clear()
        response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 200


def test_mutations_are_limited_per_user(login, db, fake_pve):
    alice, bob = login("alice"), login("bob")
    codes = [alice.post("/api/vms/9001/power", json={"action": "start"}).status_code for _ in range(auth.MUTATIONS_PER_MINUTE + 1)]
    assert codes[:-1] == [202] * auth.MUTATIONS_PER_MINUTE
    assert codes[-1] == 429
    assert alice.get("/api/vms").status_code == 200
    assert bob.post("/api/vms/9002/power", json={"action": "start"}).status_code == 202


@pytest.fixture
def real_server(tmp_path, fake_pve, db):
    """実際の uvicorn で動かす。切断時の挙動は TestClient では再現できない。"""
    settings = settings_for(tmp_path)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    app = create_app(settings, pve=fake_pve.client(), db=db)
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical"))
    thread = threading.Thread(target=server.run, args=([sock],), daemon=True)
    thread.start()
    assert wait_until(lambda: server.started)
    yield f"127.0.0.1:{sock.getsockname()[1]}", settings.origin
    server.should_exit = True
    thread.join(5)
    sock.close()


def test_disconnect_is_audited_on_real_server(real_server, fake_pve, db):
    address, origin = real_server
    fake_pve.vms[9001]["status"] = "running"
    with httpx.Client(base_url=f"http://{address}", headers={"Origin": origin}) as client:
        login = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
        cookie = f"{COOKIE}={login.cookies[COOKIE]}"
        path = client.post("/api/vms/9001/console", headers={"Cookie": cookie}).json()["path"]
    with connect(f"ws://{address}{path}", origin=origin, additional_headers={"Cookie": cookie}, subprotocols=["binary"]) as socket_:
        assert socket_.recv() == RFB_VERSION
        socket_.send(RFB_VERSION)
        socket_.recv()
        socket_.send(b"\x01")
        socket_.recv()
    assert wait_until(lambda: ("vm.console.disconnect", "ok") in [(e["action"], e["result"]) for e in db.audit_entries()])
