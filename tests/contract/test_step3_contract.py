"""実 PVE でステップ3のトークンの権限の範囲を確認する。"""
import asyncio

import pytest

from tests.live import ssh
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix
from vm_portal.pve import PveError

pytestmark = pytest.mark.contract

MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")


def run(make_call, factory):
    async def inner():
        client = factory()
        try:
            return await make_call(client)
        finally:
            await client.aclose()
    return asyncio.run(inner())


def status_of(factory, method, path, **kwargs):
    async def call(client):
        try:
            await client._request(method, path, **kwargs)
        except PveError as error:
            return error.status
        return 200
    return run(call, factory)


def test_ha_token_holds_listed_privileges_without_inheritance(ha_factory):
    held = run(lambda ha: ha.privileges(), ha_factory)
    assert set(held) == MATRIX.ha_privileges_for_mode(3)
    assert not any(held.values())


@pytest.mark.parametrize("path", ["termproxy", "vncshell", "spiceshell"])
def test_ha_token_cannot_open_node_shell(env, ha_factory, path):
    node = env["PORTAL_VM_NODES"].split(",")[0]
    assert status_of(ha_factory, "POST", f"/nodes/{node}/{path}", data={}) == 403


def test_ha_token_cannot_operate_vms(env, ha_factory, test_vm):
    node = env["PORTAL_VM_NODES"].split(",")[0]
    assert status_of(ha_factory, "POST", f"/nodes/{node}/qemu/{test_vm}/status/stop") == 403
    assert status_of(ha_factory, "GET", f"/nodes/{node}/qemu/{test_vm}/config") == 403


def test_ha_token_cannot_read_node_details(env, ha_factory):
    node = env["PORTAL_VM_NODES"].split(",")[0]
    assert status_of(ha_factory, "GET", f"/nodes/{node}/status") == 403
    assert status_of(ha_factory, "GET", f"/nodes/{node}/syslog") == 403


def test_vm_token_cannot_touch_ha(pve_factory, test_vm):
    assert status_of(pve_factory, "GET", "/cluster/ha/resources") == 403
    assert status_of(pve_factory, "POST", "/cluster/ha/resources", data={"sid": f"vm:{test_vm}"}) == 403
    assert status_of(pve_factory, "POST", "/cluster/ha/status/disarm-ha") == 403


def test_vm_token_has_no_rollback_privilege(pve_factory):
    assert "VM.Snapshot.Rollback" not in run(lambda pve: pve.token_privileges(), pve_factory)


def test_crs_is_set_by_admin(env):
    # REQ-306: 動的配置は基盤側の設定で、ポータルのトークンには Sys.Modify がない
    output = ssh(env, env["PVE_SSH_TARGET"], "pvesh get /cluster/options --output-format json")
    assert '"ha":"dynamic"' in output.replace(" ", "")
