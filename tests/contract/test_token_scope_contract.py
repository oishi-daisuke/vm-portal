"""VM ごとの ACL と有効期限のトークンの動作を、実 PVE で確認する（REQ-015）。一時のロール、利用者、トークンは必ず消す。"""
import asyncio
import json
import time

import pytest

from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, ssh
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix
from vm_portal.pve import PveClient, PveError

MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")
ROLE = "VmPortalContractScope"
USER = "vm-portal-contract@pve"
TOKEN = "scoped"
TOKEN_ID = f"{USER}!{TOKEN}"
SHORT = "short"


def run(call, factory):
    async def wrapper():
        client = factory()
        try:
            return await call(client)
        finally:
            await client.aclose()
    return asyncio.run(wrapper())


@pytest.fixture(scope="module")
def scoped_factory(env, ca_file, test_vm):
    def pve_ssh(command, check=True):
        try:
            return ssh(env, env["PVE_SSH_TARGET"], command)
        except RuntimeError:
            if check:
                raise
            return ""

    def cleanup():
        for name in (TOKEN, SHORT):
            pve_ssh(f"pveum user token remove {USER} {name}", check=False)
        pve_ssh(f"pveum user delete {USER}", check=False)
        pve_ssh(f"pveum role delete {ROLE}", check=False)

    cleanup()
    expire = int(time.time()) + 3600
    privileges = ",".join(sorted(MATRIX.privileges_for_mode(1)))
    try:
        pve_ssh(f'pveum role add {ROLE} --privs "{privileges}"')
        pve_ssh(f"pveum user add {USER} --expire {expire}")
        pve_ssh(f"pveum acl modify /vms/{test_vm} --users {USER} --roles {ROLE} --propagate 0")
        created = json.loads(pve_ssh(f"pveum user token add {USER} {TOKEN} --privsep 1 --expire {expire} --output-format json"))
        pve_ssh(f"pveum acl modify /vms/{test_vm} --tokens '{TOKEN_ID}' --roles {ROLE} --propagate 0")

        def factory():
            return PveClient(env["PVE_API_URL"], TOKEN_ID, created["value"], ca_file)

        factory.short_token = lambda seconds: json.loads(pve_ssh(
            f"pveum user token add {USER} {SHORT} --privsep 1 --expire {int(time.time()) + seconds} --output-format json"
        ))["value"]
        yield factory
    finally:
        cleanup()


def other_vmid(env, pve_factory, test_vm):
    # ACL が誤っていると実際に操作するので、テスト用の範囲の VM だけを相手にする
    allowed = range(int(env["TEST_VMID_MIN"]), int(env["TEST_VMID_MAX"]) + 1)
    vmids = {vmid for vmid in run(lambda pve: pve.all_vmids(), pve_factory) if vmid in allowed} - {test_vm}
    if not vmids:
        pytest.skip("比べる VM がありません")
    return min(vmids)


def test_root_token_reports_inherited_privileges_on_vm(pve_factory, test_vm):
    held = run(lambda pve: pve.vm_token_privileges(test_vm), pve_factory)
    assert MATRIX.privileges_for_mode(1) <= held


def test_scoped_token_holds_nothing_at_root(scoped_factory):
    assert run(lambda pve: pve.token_privileges(), scoped_factory) == frozenset()


def test_scoped_token_reports_privileges_on_its_vm(scoped_factory, test_vm):
    held = run(lambda pve: pve.vm_token_privileges(test_vm), scoped_factory)
    assert held == MATRIX.privileges_for_mode(1)


def test_scoped_token_reports_nothing_on_other_vm(scoped_factory, pve_factory, env, test_vm):
    other = other_vmid(env, pve_factory, test_vm)
    assert run(lambda pve: pve.vm_token_privileges(other), scoped_factory) == frozenset()


def test_scoped_token_sees_only_its_vm(scoped_factory, test_vm):
    assert {vm["vmid"] for vm in run(lambda pve: pve.list_vms(), scoped_factory)} == {test_vm}


def test_scoped_token_reads_its_vm(scoped_factory, test_vm):
    assert "smbios1" in run(lambda pve: pve.vm_config(test_vm), scoped_factory)


@pytest.mark.parametrize("method,suffix,data", [
    ("GET", "status/current", None),
    ("GET", "config", None),
    ("POST", "vncproxy", {"websocket": 1}),
])
def test_scoped_token_cannot_touch_other_vm(scoped_factory, pve_factory, env, test_vm, method, suffix, data):
    other = other_vmid(env, pve_factory, test_vm)
    resources = run(lambda pve: pve.list_vms(), pve_factory)
    node = next(vm["node"] for vm in resources if vm["vmid"] == other)
    with pytest.raises(PveError) as error:
        run(lambda pve: pve._request(method, f"/nodes/{node}/qemu/{other}/{suffix}", data=data), scoped_factory)
    assert error.value.status == 403


@pytest.mark.parametrize("name", ["vncshell", "termproxy"])
def test_scoped_token_cannot_reach_node_shell(scoped_factory, pve_factory, test_vm, name):
    node = next(vm["node"] for vm in run(lambda pve: pve.list_vms(), pve_factory) if vm["vmid"] == test_vm)
    with pytest.raises(PveError) as error:
        run(lambda pve: pve._request("POST", f"/nodes/{node}/{name}"), scoped_factory)
    assert error.value.status == 403


def test_acl_is_removed_with_the_vm(env, scoped_factory):
    # VM ID を再利用しても権限は残らない。作り直したら ACL の再設定が必要になる
    def has_acl(vmid):
        entries = json.loads(ssh(env, env["PVE_SSH_TARGET"], "pveum acl list --output-format json"))
        return any(entry["path"] == f"/vms/{vmid}" and entry["ugid"] == USER for entry in entries)

    vmid = free_test_vmids(env)[0]
    create_test_vm(env, vmid, "vm-portal-contract-acl")
    try:
        ssh(env, env["PVE_SSH_TARGET"], f"pveum acl modify /vms/{vmid} --users {USER} --roles {ROLE} --propagate 0")
        assert has_acl(vmid)
    finally:
        destroy_test_vm(env, vmid)
    assert not has_acl(vmid)


def test_expired_token_is_refused(env, ca_file, scoped_factory):
    secret = scoped_factory.short_token(3)
    client = lambda: PveClient(env["PVE_API_URL"], f"{USER}!{SHORT}", secret, ca_file)
    time.sleep(6)
    with pytest.raises(PveError) as error:
        run(lambda pve: pve.version(), client)
    assert error.value.status == 401
