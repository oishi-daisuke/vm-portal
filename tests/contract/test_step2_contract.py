"""実 PVE で VM の作成、削除、トークンの権限を確認する。テスト用 VM ID だけを操作する。"""
import asyncio
import dataclasses
import time

import pytest

from tests.live import free_test_vmids, ssh
from vm_portal.matrix import load_matrix
from vm_portal.config import REPO_ROOT
from vm_portal.profile import create_params
from vm_portal.pve import PveError, task_succeeded, vm_disk_gb, vm_identity

pytestmark = pytest.mark.contract

ISO_FILE = "vm-portal-contract.iso"
MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")


@dataclasses.dataclass
class Profile:
    vm_cores: int = 1
    vm_storage: str = ""


@pytest.fixture(scope="module")
def iso_volid(env):
    storage = env["PORTAL_VM_STORAGE"]
    target = env["PVE_SSH_TARGET"]
    ssh(env, target, f"genisoimage -quiet -o /mnt/pve/{storage}/template/iso/{ISO_FILE} -V contract /etc/hostname")
    yield f"{storage}:iso/{ISO_FILE}"
    ssh(env, target, f"rm -f /mnt/pve/{storage}/template/iso/{ISO_FILE}")


def run(make_call, pve_factory):
    async def inner():
        pve = pve_factory()
        try:
            return await make_call(pve)
        finally:
            await pve.aclose()
    return asyncio.run(inner())


def wait_task(pve_factory, node, upid):
    deadline = time.time() + 120
    while time.time() < deadline:
        task = run(lambda pve: pve.task_status(node, upid), pve_factory)
        if task.get("status") == "stopped":
            assert task_succeeded(task), task
            return
        time.sleep(1)
    pytest.fail("タスクが終わりません")


def test_failed_task_is_reported_and_leaves_no_vm(env, pve_factory):
    vmid = free_test_vmids(env)[0]
    node = env["PORTAL_VM_NODES"].split(",")[0]
    params = {"vmid": vmid, "name": "contract-fail", "memory": 256, "scsi0": "no-such-storage:1"}
    try:
        upid = run(lambda pve: pve.create_vm(node, params), pve_factory)
    except PveError as error:
        assert error.definitive  # PVE が依頼の時点で拒否した
        return
    deadline = time.time() + 120
    while time.time() < deadline:
        task = run(lambda pve: pve.task_status(node, upid), pve_factory)
        if task.get("status") == "stopped":
            assert not task_succeeded(task)
            assert vmid not in run(lambda pve: pve.all_vmids(), pve_factory)
            return
        time.sleep(1)
    pytest.fail("タスクが終わりません")


def test_token_reads_own_privileges(pve_factory):
    held = run(lambda pve: pve.token_privileges(), pve_factory)
    assert MATRIX.privileges_for_mode(1) <= held


def test_token_holds_only_listed_privileges(pve_factory):
    held = run(lambda pve: pve.token_privileges(), pve_factory)
    assert held <= MATRIX.privileges_for_mode(2)


def test_create_and_delete_with_portal_profile(env, pve_factory, iso_volid):
    vmid = free_test_vmids(env)[0]
    node = env["PORTAL_VM_NODES"].split(",")[0]
    params = create_params(
        Profile(vm_storage=env["PORTAL_VM_STORAGE"]), vmid, "contract-create", 256, [1, 2], iso_volid, "vmbr0", 100,
    )
    upid = run(lambda pve: pve.create_vm(node, params), pve_factory)
    try:
        # 自分が始めたタスクの結果を、追加の権限なしで読める
        wait_task(pve_factory, node, upid)
        config = run(lambda pve: pve.vm_config(vmid, node=node), pve_factory)
        assert not config.get("lock") and config.get("name") == "contract-create"
        assert vm_identity(config)
        assert vm_disk_gb(config) == 3
        assert config["memory"] in (256, "256")
        assert "tag=100" in config["net0"]
        assert "media=cdrom" in config["ide2"]
        assert run(lambda pve: pve.iso_exists(node, iso_volid), pve_factory) is True
    finally:
        wait_task(pve_factory, node, run(lambda pve: pve.delete_vm(vmid, node), pve_factory))
    assert vmid not in run(lambda pve: pve.all_vmids(), pve_factory)
    # 設定で参照されたディスクも消える
    storage = env["PORTAL_VM_STORAGE"]
    left = ssh(env, env["PVE_SSH_TARGET"], f"ls /mnt/pve/{storage}/images/{vmid} 2>/dev/null | wc -l").strip()
    assert left == "0"
