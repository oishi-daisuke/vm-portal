"""3 回目のレビューの回帰テスト。VM 名の置き換え、別の VM の取り込み、連打の上限を確認する。"""
import asyncio
import struct
import time

import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, SCREEN, SERVER_DATA, VM_NAME_IN_VNC, settings_for
from vm_portal import auth
from vm_portal.app import COOKIE, create_app
from vm_portal.console import CONSOLE_NAME, MAX_SERVER_NAME, ByteStream, RfbError, forward_server_init
from vm_portal.pve import PveError, created_by_task

NEW = 9011
UPID = "UPID:node:000ABC:00DEF:6A000000:qmcreate:9011:svc@pve!portal-vm:"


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


def row_of(db, vmid=NEW):
    return db.owned_vm(db.tenant_id("tenant-a"), vmid)


def wait_until(predicate, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# VM 名
def test_console_replaces_vm_name_in_server_init(login, fake_pve):
    alice = login("alice")
    fake_pve.vms[9001]["status"] = "running"
    path = alice.post("/api/vms/9001/console").json()["path"]
    headers = {"origin": ORIGIN, "cookie": f"{COOKIE}={alice.cookies.get(COOKIE)}"}
    with alice.websocket_connect(path, headers=headers, subprotocols=["binary"]) as socket:
        socket.receive_bytes()
        socket.send_bytes(b"RFB 003.008\n")
        socket.receive_bytes()
        socket.send_bytes(b"\x01")
        socket.receive_bytes()
        socket.send_bytes(b"\x01")  # ClientInit
        server_init = socket.receive_bytes()
    assert b"secret-vm-name" not in server_init
    assert server_init == SERVER_DATA


def run_forward(chunks):
    sent = []

    async def main():
        queue = list(chunks)

        async def receive():
            return queue.pop(0)

        async def noop(_data):
            pass

        async def send_to_browser(data):
            sent.append(data)

        stream = ByteStream(receive, noop)
        await forward_server_init(stream, send_to_browser)
        return stream.take_buffered()

    return asyncio.run(main()), sent


def test_server_init_split_across_messages_keeps_following_data():
    init = SCREEN + struct.pack(">I", len(VM_NAME_IN_VNC)) + VM_NAME_IN_VNC
    leftover, sent = run_forward([init[:7], init[7:30], init[30:] + b"NEXT"])
    assert sent == [SCREEN + struct.pack(">I", len(CONSOLE_NAME)) + CONSOLE_NAME]
    assert leftover == b"NEXT"


def test_oversized_name_is_rejected():
    with pytest.raises(RfbError):
        run_forward([SCREEN + struct.pack(">I", MAX_SERVER_NAME + 1)])


# 別の VM の取り込み
def resume_with(tmp_path, db, fake_pve, config_changes):
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.reserve_vm(db.tenant_id("tenant-a"), NEW, "requested-name", "secret-node-1", 1, 1)
    db.set_task(NEW, row_of(db)["reservation"], UPID)
    fake_pve.vms[NEW] = {"name": "requested-name", "status": "running", **config_changes}
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db)
    with TestClient(app, base_url=ORIGIN):
        assert wait_until(lambda: row_of(db) is None or row_of(db)["state"] != "creating")


@pytest.mark.parametrize("config_changes", [
    {"name": "another-vm"},
    {"tags": "vm-portal-infra"},
    {"tags": "x,VM-PORTAL-INFRA"},
])
def test_resume_does_not_adopt_replaced_vm(tmp_path, db, fake_pve, config_changes):
    resume_with(tmp_path, db, fake_pve, config_changes)
    assert row_of(db) is None
    assert NEW in fake_pve.vms
    assert db.audit_entries()[-1]["result"] == "foreign"


def test_resume_does_not_adopt_vm_older_than_task(tmp_path, db, fake_pve):
    fake_pve.created_at = 0x6A00_0000 - 1
    resume_with(tmp_path, db, fake_pve, {})
    assert row_of(db) is None


def test_resume_adopts_vm_created_by_task(tmp_path, db, fake_pve):
    resume_with(tmp_path, db, fake_pve, {})
    assert row_of(db)["state"] == "ready"


@pytest.mark.parametrize("config,upid,expected", [
    ({"meta": "creation-qemu=11,ctime=1000"}, "UPID:n:1:2:3E8:t:1:u:", True),
    ({"meta": "creation-qemu=11,ctime=999"}, "UPID:n:1:2:3E8:t:1:u:", False),
    ({}, "UPID:n:1:2:3E8:t:1:u:", False),
])
def test_created_by_task(config, upid, expected):
    assert created_by_task(config, upid) is expected


@pytest.mark.parametrize("status,definitive", [(None, False), (400, True), (403, True), (500, True), (501, False), (502, False), (595, False)])
def test_only_clear_rejections_are_definitive(status, definitive):
    assert PveError("x", status=status).definitive is definitive


def test_gateway_error_after_create_keeps_reservation(carol, db, fake_pve, monkeypatch, app):
    async def bad_gateway(_node, _params):
        fake_pve.vms[NEW] = {"name": "new-vm", "status": "stopped"}
        raise PveError("gateway", status=502)

    app.state.pve.create_vm = bad_gateway
    assert carol.post("/api/vms", json=body()).status_code == 502
    assert row_of(db)["state"] == "creating"


def test_delete_past_deadline_returns_vm_to_user(tmp_path, fake_pve, db, password_hash):
    import dataclasses

    from tests.conftest import PASSWORD

    settings = dataclasses.replace(settings_for(tmp_path), vm_task_seconds=0.2)
    app = create_app(settings, pve=fake_pve.client(), db=db)
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.reserve_vm(db.tenant_id("tenant-a"), NEW, "new-vm", "secret-node-1", 1, 1)
    row = row_of(db)
    db.set_task(NEW, row["reservation"], UPID)
    fake_pve.vms[NEW] = {"name": "new-vm", "status": "stopped"}
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        assert wait_until(lambda: row_of(db)["state"] == "ready")
        client.post("/api/login", json={"username": "carol", "password": PASSWORD})
        fake_pve.delete_times_out = True
        fake_pve.delete_task_fails = True  # VM は残る
        assert client.delete(f"/api/vms/{NEW}").status_code == 502
        assert row_of(db)["state"] == "deleting"
        assert wait_until(lambda: row_of(db)["state"] == "ready")


# 連打の上限
def test_denials_stop_growing_audit_log(login, db):
    user = login("norole")
    before = len(db.audit_entries())
    for _ in range(auth.RECORDED_DENIALS_PER_MINUTE + 20):
        assert user.get("/api/vms").status_code == 403
    assert len(db.audit_entries()) - before == auth.RECORDED_DENIALS_PER_MINUTE


def test_not_found_stops_growing_audit_log(login, db):
    alice = login("alice")
    before = len(db.audit_entries())
    for _ in range(auth.RECORDED_DENIALS_PER_MINUTE + 20):
        assert alice.get("/api/vms/9999").status_code == 404
    assert len(db.audit_entries()) - before == auth.RECORDED_DENIALS_PER_MINUTE


def test_reads_are_limited_per_user(login, app):
    alice, bob = login("alice"), login("bob")
    app.state.read_limiter = auth.ActionLimiter(3)
    assert [alice.get("/api/vms").status_code for _ in range(4)] == [200, 200, 200, 429]
    assert bob.get("/api/vms").status_code == 200


def test_successful_logins_do_not_use_up_source_limit(client):
    for _ in range(auth.ATTEMPTS_PER_IP + 5):
        response = client.post("/api/login", json={"username": "alice", "password": "correct-horse-battery"})
        assert response.status_code == 200
