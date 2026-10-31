"""利用者に見せる範囲、上限、使用量を確認する（REQ-208）。"""
import json

import pytest

from tests.fakes import SECRET_NODE, SECRET_STORAGE


@pytest.fixture
def configured(db):
    db.set_tenant_mode("tenant-a", 2)
    db.set_tenant_range("tenant-a", 9010, 9019)
    db.set_tenant_quota("tenant-a", 5, 4096, 100)
    db.set_tenant_range("tenant-b", 9020, 9029)
    db.set_tenant_quota("tenant-b", 7, 8192, 300)
    db.add_iso("debian", "Debian", "secret-storage:iso/secret-iso.iso")
    db.add_network("lan", "LAN", "vmbr-secret", 100)
    db.allow_network(db.tenant_id("tenant-a"), "lan")


def test_creator_sees_own_range_limits_and_usage(login, configured):
    limits = login("carol").get("/api/me").json()["limits"]
    # 割り当て済みの VM 3 台を数える。メモリとディスクは登録時の値（テストでは 0）
    assert limits == {
        "vmid_min": 9010, "vmid_max": 9019,
        "vms": {"limit": 5, "used": 3},
        "memory_mb": {"limit": 4096, "used": 0},
        "disk_gb": {"limit": 100, "used": 0},
    }


def test_usage_includes_vm_being_created(login, configured, fake_pve):
    carol = login("carol")
    fake_pve.create_stays_locked = True
    response = carol.post("/api/vms", json={
        "vmid": 9011, "name": "new-vm", "iso_id": "debian", "disks": [{"size_gb": 10}, {"size_gb": 5}],
        "memory_mb": 1024, "network_id": "lan",
    })
    assert response.status_code == 202
    limits = carol.get("/api/me").json()["limits"]
    assert limits["vms"]["used"] == 4
    assert limits["memory_mb"]["used"] == 1024
    assert limits["disk_gb"]["used"] == 15


@pytest.mark.parametrize("username,mode", [("carol", 1), ("alice", 2), ("norole", 2)])
def test_limits_are_hidden_without_create_capability(login, db, configured, username, mode):
    db.set_tenant_mode("tenant-a", mode)
    assert "limits" not in login(username).get("/api/me").json()


def test_limits_do_not_show_other_tenant_or_internals(login, db, configured):
    db.set_tenant_quota("tenant-b", 7, 8192, 300)
    response = login("carol").get("/api/me")
    text = response.text
    for word in ("8192", "9020", "9029", SECRET_NODE, SECRET_STORAGE, "vmbr-secret", "secret-iso", "vm_uuid"):
        assert word not in text, word
    assert set(json.loads(text)["limits"]) == {"vmid_min", "vmid_max", "vms", "memory_mb", "disk_gb"}
