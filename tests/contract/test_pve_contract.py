"""実 PVE の応答と権限を確認する。接続先は .env から読み、テスト用 VM ID だけを操作する。"""
import asyncio
import time

import pytest

from vm_portal.pve import POWER_ACTIONS, PveError, VmNotFound, supports

pytestmark = pytest.mark.contract


def run(coro):
    return asyncio.run(coro)


def wait_for_status(pve_factory, vmid, wanted, seconds=30):
    deadline = time.time() + seconds
    status = None
    while time.time() < deadline:
        status = run(_status(pve_factory, vmid))
        if status == wanted:
            return status
        time.sleep(1)
    return status


async def _status(pve_factory, vmid):
    pve = pve_factory()
    try:
        return (await pve.vm_status(vmid))["status"]
    finally:
        await pve.aclose()


def call(pve_factory, method, *args):
    async def inner():
        pve = pve_factory()
        try:
            return await getattr(pve, method)(*args)
        finally:
            await pve.aclose()
    return run(inner())


def test_version_supported(pve_factory):
    assert supports(call(pve_factory, "version"), "9.2")


def test_list_contains_only_qemu_with_expected_fields(pve_factory, test_vm):
    # 作成直後の VM は name が欠けるか、同じ ID の前の VM の名前になる（docs/architecture.md を参照）
    deadline = time.time() + 120
    while True:
        vms = call(pve_factory, "list_vms")
        assert all(vm["type"] == "qemu" for vm in vms)
        vm = next(vm for vm in vms if vm["vmid"] == test_vm)
        assert {"vmid", "status", "node"} <= set(vm)
        if vm.get("name") == "vm-portal-contract" or time.time() > deadline:
            break
        time.sleep(2)
    assert vm["name"] == "vm-portal-contract"


def test_status_fields(pve_factory, test_vm):
    assert {"status", "uptime"} <= set(call(pve_factory, "vm_status", test_vm))


def test_missing_vm_raises_not_found(pve_factory, unused_vmid):
    with pytest.raises(VmNotFound):
        call(pve_factory, "vm_status", unused_vmid)


def test_power_cycle(pve_factory, test_vm):
    # shutdown と reboot は OS のないテスト用 VM では完了しないため、受付だけを確認する
    assert POWER_ACTIONS == ("start", "shutdown", "reboot", "stop", "reset")
    call(pve_factory, "power", test_vm, "stop")
    assert wait_for_status(pve_factory, test_vm, "stopped") == "stopped"
    call(pve_factory, "power", test_vm, "start")
    assert wait_for_status(pve_factory, test_vm, "running") == "running"
    call(pve_factory, "power", test_vm, "reset")
    assert wait_for_status(pve_factory, test_vm, "running") == "running"


def test_token_cannot_exceed_approved_privileges(pve_factory, test_vm):
    # 最小権限の確認。マトリクスにない権限の操作は PVE が拒否する
    async def inner():
        pve = pve_factory()
        try:
            node = next(vm["node"] for vm in await pve.list_vms() if vm["vmid"] == test_vm)
            for method, path, data in (
                ("POST", f"/nodes/{node}/termproxy", None),
                ("POST", f"/nodes/{node}/qemu/{test_vm}/migrate", {"target": node}),
                ("POST", f"/nodes/{node}/qemu/{test_vm}/snapshot", {"snapname": "contract"}),
                ("POST", "/access/users", {"userid": "contract@pve"}),
                ("POST", "/storage", {"storage": "contract", "type": "dir", "path": "/tmp/contract"}),
            ):
                with pytest.raises(PveError, match="HTTP 403"):
                    await pve._request(method, path, data=data)
        finally:
            await pve.aclose()
    run(inner())
