"""ステップ3のテストの共通処理。"""
import time

import pytest

from tests.fakes import fake_uuid

OWN, ASSIGNED, OTHER, MISSING = 9011, 9001, 9012, 9999


@pytest.fixture
def step3(db, fake_pve):
    """carol（tenant-a、モード 3）が作成した VM と、他テナントの作成した VM を用意する。"""
    db.set_tenant_mode("tenant-a", 3)
    db.set_tenant_mode("tenant-b", 3)
    db.set_tenant_quota("tenant-a", 10, 8192, 100)
    db.set_tenant_quota("tenant-b", 10, 8192, 100)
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


def settled(db, vmid=OWN):
    return wait_for(lambda: db.operation(vmid) is None)
