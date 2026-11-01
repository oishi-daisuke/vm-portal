"""VM ごとの ACL と有効期限のトークンの動作を、実 PVE で確認する（REQ-015）。一時のロール、利用者、トークンは必ず消す。"""
import asyncio
import json
import time

import pytest

from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, ssh
from vm_portal.config import REPO_ROOT, parse_api_urls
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


def pve_now(env):
    # 開発 PC の時計のずれに左右されないよう、PVE の時刻で期限を決める
    return int(ssh(env, env["PVE_SSH_TARGET"], "date +%s").strip())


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
    expire = pve_now(env) + 3600
    privileges = ",".join(sorted(MATRIX.privileges_for_mode(1)))
    try:
        pve_ssh(f'pveum role add {ROLE} --privs "{privileges}"')
        pve_ssh(f"pveum user add {USER} --expire {expire}")
        pve_ssh(f"pveum acl modify /vms/{test_vm} --users {USER} --roles {ROLE} --propagate 0")
        created = json.loads(pve_ssh(f"pveum user token add {USER} {TOKEN} --privsep 1 --expire {expire} --output-format json"))
        pve_ssh(f"pveum acl modify /vms/{test_vm} --tokens '{TOKEN_ID}' --roles {ROLE} --propagate 0")

        def factory():
            return PveClient(parse_api_urls(env["PVE_API_URL"]), TOKEN_ID, created["value"], ca_file)

        factory.short_token = lambda seconds: json.loads(pve_ssh(
            f"pveum user token add {USER} {SHORT} --privsep 1 --expire {pve_now(env) + seconds} --output-format json"
        ))["value"]
        yield factory
    finally:
        cleanup()


@pytest.fixture(scope="module")
def other_vm(env, test_vm):
    """ACL を付けない 2 台目の VM。ACL が誤っていると実際に操作するので、テスト用の範囲に作る。"""
    vmid = free_test_vmids(env)[0]
    create_test_vm(env, vmid, "vm-portal-contract-other")
    yield vmid
    destroy_test_vm(env, vmid)


def node_of(pve_factory, vmid):
    return next(vm["node"] for vm in run(lambda pve: pve.list_vms(), pve_factory) if vm["vmid"] == vmid)


def test_root_token_reports_inherited_privileges_on_vm(pve_factory, test_vm):
    held = run(lambda pve: pve.vm_token_privileges(test_vm), pve_factory)
    assert MATRIX.privileges_for_mode(1) <= set(held)


def test_scoped_token_holds_nothing_at_root(scoped_factory):
    assert run(lambda pve: pve.token_privileges(), scoped_factory) == frozenset()


def test_scoped_token_reports_privileges_on_its_vm(scoped_factory, test_vm):
    held = run(lambda pve: pve.vm_token_privileges(test_vm), scoped_factory)
    assert set(held) == MATRIX.privileges_for_mode(1)
    assert not any(held.values())


def test_scoped_token_reports_nothing_on_other_vm(scoped_factory, other_vm):
    assert run(lambda pve: pve.vm_token_privileges(other_vm), scoped_factory) == {}


def test_acl_on_vms_path_is_reported_as_inherited(env, scoped_factory, test_vm, other_vm):
    # /vms の継承があると ACL のない VM にも届く。ポータルは値が 1 のことで検出する
    target = env["PVE_SSH_TARGET"]
    grant = f"/vms --users {USER} --tokens '{TOKEN_ID}' --roles {ROLE}"
    ssh(env, target, f"pveum acl modify {grant} --propagate 1")
    try:
        assert any(run(lambda pve: pve.vm_token_privileges(other_vm), scoped_factory).values())
        assert run(lambda pve: pve.token_privileges(), scoped_factory) == frozenset()
    finally:
        ssh(env, target, f"pveum acl delete {grant}")
    assert run(lambda pve: pve.vm_token_privileges(other_vm), scoped_factory) == {}


def test_scoped_token_sees_only_its_vm(scoped_factory, test_vm, other_vm):
    assert {vm["vmid"] for vm in run(lambda pve: pve.list_vms(), scoped_factory)} == {test_vm}
    assert other_vm not in run(lambda pve: pve.all_vmids(), scoped_factory)


def test_scoped_token_reads_its_vm(scoped_factory, pve_factory, test_vm):
    node = node_of(pve_factory, test_vm)
    assert "smbios1" in run(lambda pve: pve.vm_config(test_vm, node), scoped_factory)
    assert run(lambda pve: pve.vm_status(test_vm, node), scoped_factory)["status"] == "running"


def test_scoped_token_opens_console_of_its_vm(scoped_factory, test_vm):
    async def call(pve):
        _ticket, socket = await pve.open_console(test_vm)
        try:
            return await asyncio.wait_for(socket.recv(), 10)
        finally:
            await socket.close()
    assert run(call, scoped_factory).startswith(b"RFB ")


def test_scoped_token_controls_power_of_its_vm(scoped_factory, test_vm):
    # モード 1 の電源操作の権限が VM の ACL で足りる。VM は動いたまま残る
    run(lambda pve: pve.power(test_vm, "reset"), scoped_factory)


@pytest.mark.parametrize("method,suffix,data", [
    ("GET", "status/current", None),
    ("GET", "config", None),
    ("POST", "status/start", None),
    ("POST", "vncproxy", {"websocket": 1}),
])
def test_scoped_token_cannot_touch_other_vm(scoped_factory, pve_factory, other_vm, method, suffix, data):
    node = node_of(pve_factory, other_vm)
    with pytest.raises(PveError) as error:
        run(lambda pve: pve._request(method, f"/nodes/{node}/qemu/{other_vm}/{suffix}", data=data), scoped_factory)
    assert error.value.status == 403


@pytest.mark.parametrize("name", ["vncshell", "termproxy"])
def test_scoped_token_cannot_reach_node_shell(scoped_factory, pve_factory, test_vm, name):
    node = node_of(pve_factory, test_vm)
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
    client = lambda: PveClient(parse_api_urls(env["PVE_API_URL"]), f"{USER}!{SHORT}", secret, ca_file)
    time.sleep(6)
    with pytest.raises(PveError) as error:
        run(lambda pve: pve.version(), client)
    assert error.value.status == 401
