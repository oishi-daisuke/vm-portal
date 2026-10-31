"""VM の作成、削除、カタログの認可と漏えいを確認する（REQ-201 から REQ-209）。"""
import json
import threading
import time
from urllib.parse import parse_qs

import pytest

from tests.fakes import SECRET_NODE, SECRET_STORAGE, SECRET_UPID, TOKEN_SECRET, fake_uuid
from vm_portal.db import Database

NEW = 9011
ALLOWED_PARAMS = {
    "vmid", "name", "memory", "cores", "cpu", "machine", "ostype", "scsihw", "boot", "net0", "ide2", "scsi0",
}
FORBIDDEN = [
    SECRET_NODE, SECRET_STORAGE, SECRET_UPID, TOKEN_SECRET, "UPID", "vmbr-secret", "volid", "secret-iso",
    "bridge", '"tag"', '"node"', '"storage"', '"vm_uuid"', '"origin"',
]


def request_body(**overrides):
    return {
        "vmid": NEW, "name": "new-vm", "iso_id": "debian", "disks": [{"size_gb": 10}],
        "memory_mb": 1024, "network_id": "lan", **overrides,
    }


@pytest.fixture
def carol(login, db):
    tenant_a = db.tenant_id("tenant-a")
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_mode("tenant-b", 2)
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_range("tenant-b", 9020, 9029)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.set_tenant_quota("tenant-b", 5, 4096, 100)
    db.add_iso("debian", "Debian", "secret-storage:iso/secret-iso.iso")
    db.add_network("lan", "業務 LAN", "vmbr-secret", 100)
    db.add_network("other", "他社 LAN", "vmbr-secret", 200)
    db.allow_network(tenant_a, "lan")
    db.allow_network(db.tenant_id("tenant-b"), "other")
    db.set_user_roles("bob", ["step2-creator"])
    return login("carol")


def wait_ready(user, vmid=NEW, status="stopped"):
    deadline = time.time() + 5
    while time.time() < deadline:
        vms = {vm["vmid"]: vm for vm in user.get("/api/vms").json()}
        if vmid in vms and vms[vmid]["status"] == status:
            return vms[vmid]
        time.sleep(0.02)
    pytest.fail(f"{vmid} が {status} になりません")


def wait_gone(user, vmid=NEW):
    deadline = time.time() + 5
    while time.time() < deadline:
        if vmid not in {vm["vmid"] for vm in user.get("/api/vms").json()}:
            return
        time.sleep(0.02)
    pytest.fail(f"{vmid} が消えません")


def created_params(fake_pve):
    calls = [c for c in fake_pve.calls if c[0] == "POST" and c[1].endswith("/qemu")]
    return {key: values[0] for key, values in parse_qs(calls[0][3].decode()).items()} if calls else None


def assert_clean(response):
    text = response.text + json.dumps(dict(response.headers))
    for word in FORBIDDEN:
        assert word not in text, word


# 作成
def test_create_passes_only_portal_controlled_values(carol, fake_pve):
    response = carol.post("/api/vms", json=request_body())
    assert response.status_code == 202
    assert response.json() == {"accepted": True, "vmid": NEW}
    assert_clean(response)
    params = created_params(fake_pve)
    assert set(params) == ALLOWED_PARAMS
    assert params["scsi0"] == f"{SECRET_STORAGE}:10,format=qcow2,iothread=1"
    assert params["net0"] == "virtio,bridge=vmbr-secret,tag=100"
    assert params["ide2"] == "secret-storage:iso/secret-iso.iso,media=cdrom"
    assert params["memory"] == "1024"


def test_created_vm_binds_uuid_and_appears(carol, db):
    assert carol.post("/api/vms", json=request_body()).status_code == 202
    vm = wait_ready(carol)
    assert vm == {"vmid": NEW, "name": "new-vm", "status": "stopped"}
    assert db.owned_vm_uuid(db.tenant_id("tenant-a"), NEW) == fake_uuid(NEW)
    assert carol.get(f"/api/vms/{NEW}").status_code == 200


def test_create_is_audited_in_order(carol, db):
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    results = [e["result"] for e in db.audit_entries() if e["action"] == "vm.create"]
    assert results == ["requested", "accepted", "ok"]


@pytest.mark.parametrize("extra", [
    {"node": "other-node"}, {"storage": "other"}, {"bridge": "vmbr1"}, {"tag": 1}, {"cores": 64}, {"cpu": "host"},
    {"machine": "pc"}, {"ostype": "win11"}, {"scsihw": "lsi"}, {"boot": "order=net0"}, {"args": "-x"},
    {"hookscript": "local:snippets/x"}, {"hostpci0": "01:00"}, {"usb0": "host=1"}, {"serial0": "socket"},
    {"parallel0": "/dev/x"}, {"efidisk0": "x"}, {"tpmstate0": "x"}, {"cicustom": "x"}, {"archive": "x"},
    {"pool": "x"}, {"start": 1}, {"volid": "x"},
])
def test_create_rejects_every_unlisted_parameter(carol, fake_pve, extra):
    fake_pve.calls.clear()
    assert carol.post("/api/vms", json=request_body(**extra)).status_code == 400
    assert fake_pve.calls == []


@pytest.mark.parametrize("overrides", [
    {"name": "a,args=-x"}, {"name": "-bad"}, {"name": "bad-"}, {"name": "a b"}, {"name": "a" * 64}, {"name": ""},
    {"name": "名前"}, {"name": "x\nargs=1"}, {"memory_mb": 1}, {"memory_mb": 10**9}, {"memory_mb": "1024,args"},
    {"disks": []}, {"disks": [{"size_gb": 0}]}, {"disks": [{"size_gb": 1}] * 5},
    {"disks": [{"size_gb": 1, "storage": "x"}]}, {"disks": [{"size_gb": "1,args=-x"}]}, {"vmid": 1}, {"vmid": "abc"},
])
def test_create_rejects_invalid_values(carol, fake_pve, overrides):
    fake_pve.calls.clear()
    assert carol.post("/api/vms", json=request_body(**overrides)).status_code == 400
    assert fake_pve.calls == []


@pytest.mark.parametrize("overrides", [{"iso_id": "unknown"}, {"network_id": "other"}, {"network_id": "unknown"}])
def test_catalog_values_must_be_allowed_for_tenant(carol, fake_pve, overrides):
    fake_pve.calls.clear()
    response = carol.post("/api/vms", json=request_body(**overrides))
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}
    assert fake_pve.calls == []


@pytest.mark.parametrize("vmid", [9009, 9020, 9002, 200, 201])
def test_vmid_outside_range_does_not_reveal_existence(carol, fake_pve, vmid):
    fake_pve.calls.clear()
    response = carol.post("/api/vms", json=request_body(vmid=vmid))
    assert response.status_code == 403
    assert response.json() == {"error": "vmid_out_of_range"}
    assert fake_pve.calls == []


def test_vmid_in_use_on_pve_is_refused(carol, fake_pve):
    fake_pve.vms[NEW] = {"name": "unmanaged", "status": "running"}
    response = carol.post("/api/vms", json=request_body())
    assert response.status_code == 409
    assert created_params(fake_pve) is None


def test_container_vmid_is_also_refused(carol, fake_pve):
    fake_pve.containers[NEW] = {"name": "ct", "status": "running"}
    assert carol.post("/api/vms", json=request_body()).status_code == 409


def test_tenant_without_range_cannot_create(carol, db):
    db.set_tenant_range("tenant-a", None, None)
    assert carol.post("/api/vms", json=request_body()).status_code == 403


# クォータ
@pytest.mark.parametrize("overrides", [
    {"memory_mb": 4097}, {"disks": [{"size_gb": 101}]}, {"disks": [{"size_gb": 60}, {"size_gb": 41}]},
])
def test_quota_is_enforced(carol, fake_pve, overrides):
    response = carol.post("/api/vms", json=request_body(**overrides))
    assert response.status_code == 403
    assert response.json() == {"error": "quota_exceeded"}
    assert created_params(fake_pve) is None


def test_default_quota_is_zero(login, db):
    db.set_tenant_mode("tenant-b", 2)
    db.set_user_roles("bob", ["step2-creator"])
    db.set_tenant_range("tenant-b", 9020, 9029)
    db.add_iso("iso", "ISO", "s:iso/a.iso")
    db.add_network("n", "N", "vmbr0", None)
    db.allow_network(db.tenant_id("tenant-b"), "n")
    response = login("bob").post("/api/vms", json=request_body(vmid=9021, iso_id="iso", network_id="n"))
    assert response.json() == {"error": "quota_exceeded"}


def test_quota_counts_existing_vms(carol, db):
    db.set_tenant_quota("tenant-a", 2, 4096, 100)  # 割り当て済みの VM 3 と作成分で超える
    assert carol.post("/api/vms", json=request_body()).status_code == 403


def test_concurrent_reservations_cannot_exceed_quota(tmp_path, db):
    db.set_tenant_range("tenant-b", 9020, 9099)
    db.set_tenant_quota("tenant-b", 5, 10**6, 10**6)
    tenant = db.tenant_id("tenant-b")
    results = []

    def reserve(vmid):
        results.append(Database(db.path).reserve_vm(tenant, vmid, "vm", "node", 1, 1))

    # 所有済みの VM 9002 を含めて上限は 5 台
    threads = [threading.Thread(target=reserve, args=(9020 + i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 4
    assert results.count("quota_exceeded") == 16


def test_same_vmid_is_reserved_once(db):
    db.set_tenant_range("tenant-b", 9020, 9029)
    db.set_tenant_quota("tenant-b", 9, 100, 100)
    tenant = db.tenant_id("tenant-b")
    assert db.reserve_vm(tenant, 9020, "a", "node", 1, 1) is None
    assert db.reserve_vm(tenant, 9020, "b", "node", 1, 1) == "vmid_in_use"


# 失敗
def test_pve_failure_releases_reservation_and_hides_detail(carol, fake_pve, db):
    fake_pve.create_fail = True
    response = carol.post("/api/vms", json=request_body())
    assert response.status_code == 502
    assert response.json() == {"error": "upstream_unavailable"}
    assert_clean(response)
    assert db.owned_vm(db.tenant_id("tenant-a"), NEW) is None
    results = [e["result"] for e in db.audit_entries() if e["action"] == "vm.create"]
    assert results == ["requested", "failed"]


def test_vm_never_appearing_releases_reservation(carol, fake_pve, db):
    fake_pve.create_silently_fails = True
    assert carol.post("/api/vms", json=request_body()).status_code == 202
    wait_gone(carol)
    assert db.owned_vm(db.tenant_id("tenant-a"), NEW) is None
    assert [e["result"] for e in db.audit_entries() if e["action"] == "vm.create"][-1] == "failed"


def test_vm_being_created_cannot_be_operated(carol, fake_pve, db):
    fake_pve.create_stays_locked = True
    assert carol.post("/api/vms", json=request_body()).status_code == 202
    assert carol.get("/api/vms").json()[0]["status"] in ("creating", "stopped")
    assert carol.get(f"/api/vms/{NEW}").status_code == 404
    assert carol.post(f"/api/vms/{NEW}/power", json={"action": "start"}).status_code == 404
    assert carol.post(f"/api/vms/{NEW}/console").status_code == 404
    assert carol.delete(f"/api/vms/{NEW}").status_code == 404
    assert fake_pve.power_calls() == []


def test_audit_failure_stops_create(carol, fake_pve, db, monkeypatch):
    fake_pve.calls.clear()

    def fail(*_args, **_kwargs):
        import sqlite3
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "audit", fail)
    assert carol.post("/api/vms", json=request_body()).status_code == 503
    assert fake_pve.calls == []


# 他テナントとの分離
def test_other_tenant_cannot_see_or_delete_created_vm(carol, login, db):
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    bob = login("bob")
    assert NEW not in [vm["vmid"] for vm in bob.get("/api/vms").json()]
    other = bob.delete(f"/api/vms/{NEW}")
    missing = bob.delete("/api/vms/9099")
    assert other.status_code == missing.status_code == 404
    assert other.content == missing.content
    assert bob.post(f"/api/vms/{NEW}/power", json={"action": "start"}).status_code == 404


def test_other_tenant_cannot_create_in_range(carol, login):
    bob = login("bob")
    response = bob.post("/api/vms", json=request_body(network_id="other"))
    assert response.status_code == 403


def test_tenant_cannot_use_another_tenants_vmid_after_it_is_reserved(carol, db):
    db.set_tenant_range("tenant-b", 9011, 9011)  # 管理者の誤設定でも同じ VM ID は二重に使えない
    carol.post("/api/vms", json=request_body())
    assert db.reserve_vm(db.tenant_id("tenant-b"), NEW, "x", "n", 1, 1) == "vmid_in_use"


# 削除
def test_delete_created_vm_removes_it_and_releases_quota(carol, fake_pve, db):
    db.set_tenant_quota("tenant-a", 4, 4096, 100)
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    assert carol.post("/api/vms", json=request_body(vmid=9012)).status_code == 403
    fake_pve.calls.clear()
    assert carol.delete(f"/api/vms/{NEW}").status_code == 202
    wait_gone(carol)
    deletes = [c for c in fake_pve.calls if c[0] == "DELETE"]
    assert [(c[1], parse_qs(c[2])) for c in deletes] == [
        (f"/nodes/{SECRET_NODE}/qemu/{NEW}", {"purge": ["1"], "destroy-unreferenced-disks": ["0"]}),
    ]
    assert db.owned_vm(db.tenant_id("tenant-a"), NEW) is None
    assert carol.post("/api/vms", json=request_body(vmid=9012)).status_code == 202
    results = [e["result"] for e in db.audit_entries() if e["action"] == "vm.delete"]
    assert results == ["requested", "accepted", "ok"]


def test_assigned_vm_cannot_be_deleted(carol, fake_pve):
    fake_pve.calls.clear()
    response = carol.delete("/api/vms/9001")
    assert response.status_code == 403
    assert response.json() == {"error": "not_deletable"}
    assert [c for c in fake_pve.calls if c[0] == "DELETE"] == []


def test_running_vm_cannot_be_deleted(carol, fake_pve, db):
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    fake_pve.vms[NEW]["status"] = "running"
    assert carol.delete(f"/api/vms/{NEW}").status_code == 409
    assert [c for c in fake_pve.calls if c[0] == "DELETE"] == []
    assert db.owned_vm(db.tenant_id("tenant-a"), NEW)["state"] == "ready"


def test_reused_vmid_cannot_be_deleted(carol, fake_pve):
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    fake_pve.uuids[NEW] = "11111111-1111-4111-8111-111111111111"
    assert carol.delete(f"/api/vms/{NEW}").status_code == 404
    assert [c for c in fake_pve.calls if c[0] == "DELETE"] == []


def test_delete_ignores_query_parameters(carol, fake_pve):
    carol.post("/api/vms", json=request_body())
    wait_ready(carol)
    fake_pve.calls.clear()
    carol.delete(f"/api/vms/{NEW}?skiplock=1&node=evil&destroy-unreferenced-disks=1")
    deletes = [c for c in fake_pve.calls if c[0] == "DELETE"]
    assert parse_qs(deletes[0][2]) == {"purge": ["1"], "destroy-unreferenced-disks": ["0"]}
    assert SECRET_NODE in deletes[0][1]


# カタログ
def test_catalogs_show_only_allowed_fields(carol):
    isos = carol.get("/api/catalog/isos")
    networks = carol.get("/api/catalog/networks")
    assert isos.json() == [{"id": "debian", "name": "Debian"}]
    assert networks.json() == [{"id": "lan", "name": "業務 LAN"}]
    assert_clean(isos)
    assert_clean(networks)


def test_pending_vm_in_list_exposes_only_public_fields(carol, fake_pve):
    fake_pve.create_stays_locked = True
    carol.post("/api/vms", json=request_body())
    response = carol.get("/api/vms")
    assert set(response.json()[0]) == {"vmid", "name", "status"}
    assert_clean(response)


def test_interrupted_create_resumes_after_restart(tmp_path, fake_pve, db):
    from fastapi.testclient import TestClient

    from tests.fakes import ORIGIN, settings_for
    from vm_portal.app import create_app

    db.set_tenant_range("tenant-b", 9020, 9029)
    db.set_tenant_quota("tenant-b", 5, 4096, 100)
    db.reserve_vm(db.tenant_id("tenant-b"), 9020, "resumed", SECRET_NODE, 1, 1)
    reservation = db.owned_vm(db.tenant_id("tenant-b"), 9020)["reservation"]
    db.set_task(9020, reservation, "UPID:resumed:")
    fake_pve.vms[9020] = {"name": "resumed", "status": "stopped"}
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db)
    with TestClient(app, base_url=ORIGIN):
        deadline = time.time() + 5
        while time.time() < deadline and db.owned_vm(db.tenant_id("tenant-b"), 9020)["state"] != "ready":
            time.sleep(0.02)
    assert db.owned_vm_uuid(db.tenant_id("tenant-b"), 9020) == fake_uuid(9020)
