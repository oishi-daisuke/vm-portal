"""実 PVE でステップ3のトークンの権限の範囲を確認する。"""
import asyncio
import secrets
import time

import pytest

from tests.live import free_test_vmids, ssh
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix
from vm_portal.pve import PveError, has_unused_disk, task_started_at, task_succeeded, vm_identity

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


@pytest.fixture(scope="module")
def protected_vm(env, pve_factory):
    """ポータルの API で、ディスクのある小さい VM を作る。"""
    vmid = free_test_vmids(env)[0]
    node = env["PORTAL_VM_NODES"].split(",")[0]
    params = {
        "vmid": vmid, "name": "contract-step3", "memory": 256, "cores": 1, "ostype": "other",
        "scsihw": "virtio-scsi-single", "scsi0": f"{env['PORTAL_VM_STORAGE']}:1,format=qcow2",
    }
    wait_task(pve_factory, node, run(lambda pve: pve.create_vm(node, params), pve_factory))
    yield {"vmid": vmid, "node": node}
    wait_task(pve_factory, node, run(lambda pve: pve.delete_vm(vmid, node), pve_factory))


def wait_task(pve_factory, node, upid, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        task = run(lambda pve: pve.task_status(node, upid), pve_factory)
        if task.get("status") == "stopped":
            assert task_succeeded(task), task
            return
        time.sleep(1)
    pytest.fail("タスクが終わりません")


def snapshot_names(pve_factory, vmid, node):
    items = run(lambda pve: pve.list_snapshots(vmid, node), pve_factory)
    return [item["name"] for item in items if item["name"] != "current"]


def test_snapshot_lifecycle_with_portal_token(pve_factory, protected_vm):
    vmid, node = protected_vm["vmid"], protected_vm["node"]
    before = vm_identity(run(lambda pve: pve.vm_config(vmid, node=node), pve_factory))
    for name in ("vpcontractone", "vpcontracttwo"):
        wait_task(pve_factory, node, run(lambda pve: pve.create_snapshot(vmid, node, name), pve_factory))
    items = run(lambda pve: pve.list_snapshots(vmid, node), pve_factory)
    # メモリを保存しない
    assert all(not item.get("vmstate") for item in items)
    # PVE の一覧の順番は決まっていない
    assert set(snapshot_names(pve_factory, vmid, node)) == {"vpcontractone", "vpcontracttwo"}
    # 最新ではないスナップショットにも戻せる。VM の固有値は変わらない
    wait_task(pve_factory, node, run(lambda pve: pve.rollback_snapshot(vmid, node, "vpcontractone"), pve_factory))
    assert vm_identity(run(lambda pve: pve.vm_config(vmid, node=node), pve_factory)) == before
    for name in ("vpcontracttwo", "vpcontractone"):
        wait_task(pve_factory, node, run(lambda pve: pve.delete_snapshot(vmid, node, name), pve_factory))
    assert snapshot_names(pve_factory, vmid, node) == []


def backups_of(env, pve_factory, vmid, node):
    return run(lambda pve: pve.list_backups(vmid, node, env["PORTAL_VM_STORAGE"]), pve_factory)


def test_backup_restore_and_delete_with_portal_token(env, pve_factory, protected_vm):
    vmid, node = protected_vm["vmid"], protected_vm["node"]
    storage = env["PORTAL_VM_STORAGE"]
    before = vm_identity(run(lambda pve: pve.vm_config(vmid, node=node), pve_factory))
    wait_task(pve_factory, node, run(lambda pve: pve.create_snapshot(vmid, node, "vpbeforerestore"), pve_factory))
    upid = run(lambda pve: pve.run_backup(vmid, node, storage), pve_factory)
    wait_task(pve_factory, node, upid)
    content = backups_of(env, pve_factory, vmid, node)
    try:
        assert len(content) == 1
        # ポータルはタスクの開始時刻で新しいボリュームを見分ける
        assert content[0]["ctime"] >= task_started_at(upid)
        assert content[0]["size"] > 0
        volid = content[0]["volid"]
        wait_task(pve_factory, node, run(lambda pve: pve.restore_backup(vmid, node, volid), pve_factory))
        config = run(lambda pve: pve.vm_config(vmid, node=node), pve_factory)
        # 固有値は変わらず、スナップショットは消える
        assert vm_identity(config) == before
        assert snapshot_names(pve_factory, vmid, node) == []
    finally:
        for item in backups_of(env, pve_factory, vmid, node):
            wait_task(pve_factory, node, run(lambda pve: pve.delete_volume(node, item["volid"]), pve_factory))
    assert backups_of(env, pve_factory, vmid, node) == []


def test_restore_adopts_unreferenced_disk_as_unused(env, pve_factory, protected_vm):
    """VM の削除で unused を拒否する理由。PVE の動作が変わったら見直す。"""
    vmid, node = protected_vm["vmid"], protected_vm["node"]
    storage = env["PORTAL_VM_STORAGE"]
    wait_task(pve_factory, node, run(lambda pve: pve.run_backup(vmid, node, storage), pve_factory))
    # テスト用の VM ID のフォルダの中にだけ作る
    ssh(env, env["PVE_SSH_TARGET"], f"qemu-img create -f qcow2 /mnt/pve/{storage}/images/{vmid}/vm-{vmid}-disk-9.qcow2 16M >/dev/null")
    try:
        volid = backups_of(env, pve_factory, vmid, node)[0]["volid"]
        wait_task(pve_factory, node, run(lambda pve: pve.restore_backup(vmid, node, volid), pve_factory))
        assert has_unused_disk(run(lambda pve: pve.vm_config(vmid, node=node), pve_factory))
    finally:
        for item in backups_of(env, pve_factory, vmid, node):
            wait_task(pve_factory, node, run(lambda pve: pve.delete_volume(node, item["volid"]), pve_factory))


def test_vm_delete_leaves_backups_behind(env, pve_factory):
    """VM の削除だけではバックアップは消えない。先に消す理由。"""
    vmid = free_test_vmids(env)[0]
    node = env["PORTAL_VM_NODES"].split(",")[0]
    storage = env["PORTAL_VM_STORAGE"]
    params = {"vmid": vmid, "name": "contract-purge", "memory": 256, "ostype": "other", "scsi0": f"{storage}:1,format=qcow2"}
    wait_task(pve_factory, node, run(lambda pve: pve.create_vm(node, params), pve_factory))
    wait_task(pve_factory, node, run(lambda pve: pve.run_backup(vmid, node, storage), pve_factory))
    wait_task(pve_factory, node, run(lambda pve: pve.delete_vm(vmid, node), pve_factory))
    try:
        assert len(backups_of(env, pve_factory, vmid, node)) == 1
    finally:
        for item in backups_of(env, pve_factory, vmid, node):
            wait_task(pve_factory, node, run(lambda pve: pve.delete_volume(node, item["volid"]), pve_factory))


def vm_status_of(pve_factory, vmid):
    return run(lambda pve: pve.vm_status(vmid), pve_factory).get("status")


def wait_status(pve_factory, vmid, wanted, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if vm_status_of(pve_factory, vmid) == wanted:
            return
        time.sleep(2)
    pytest.fail(f"VM が {wanted} になりません")


def test_ha_and_affinity_with_separate_tokens(env, pve_factory, ha_factory):
    free = free_test_vmids(env)
    first, second = free[0], free[1]
    node = env["PORTAL_VM_NODES"].split(",")[0]
    storage = env["PORTAL_VM_STORAGE"]
    rule_id = f"vp{secrets.token_hex(8)}"

    def create(vmid):
        params = {"vmid": vmid, "name": f"contract-ha-{vmid}", "memory": 256, "ostype": "other", "scsi0": f"{storage}:1,format=qcow2"}
        wait_task(pve_factory, node, run(lambda pve: pve.create_vm(node, params), pve_factory))

    def rule_of():
        rules = run(lambda ha: ha._request("GET", "/cluster/ha/rules", params={"type": "resource-affinity"}), ha_factory)
        return next((rule for rule in rules if rule["rule"] == rule_id), None)

    create(first)
    create(second)
    try:
        # 有効にしても、停止中の VM は起動しない
        run(lambda ha: ha.enable_ha(first, "stopped"), ha_factory)
        run(lambda ha: ha.enable_ha(second, "stopped"), ha_factory)
        assert {first, second} <= run(lambda ha: ha.ha_vmids(), ha_factory)
        time.sleep(15)
        assert vm_status_of(pve_factory, first) == "stopped"

        # ルールの作成と更新
        run(lambda ha: ha.create_rule(rule_id, "negative", [first, second]), ha_factory)
        assert rule_id in run(lambda ha: ha.affinity_rule_ids(), ha_factory)
        assert rule_of()["affinity"] == "negative"
        run(lambda ha: ha.update_rule(rule_id, "positive", [first, second]), ha_factory)
        assert rule_of()["affinity"] == "positive"

        # purge=0 で HA を無効にしても、VM を含む他のルールは変わらない
        run(lambda ha: ha.disable_ha(second), ha_factory)
        assert second not in run(lambda ha: ha.ha_vmids(), ha_factory)
        assert rule_of()["resources"] == f"vm:{first},vm:{second}"
        run(lambda ha: ha.enable_ha(second, "stopped"), ha_factory)

        # HA 有効な VM の電源操作は、VM 用のトークンのままで動く
        run(lambda pve: pve.power(first, "start"), pve_factory)
        wait_status(pve_factory, first, "running")
        run(lambda pve: pve.power(first, "stop"), pve_factory)
        wait_status(pve_factory, first, "stopped")

        # purge で VM をルールから外す。残り 1 台のルールは無効のまま残るため、ポータルが消す
        second_node = run(lambda pve: pve.node_of(second), pve_factory)
        wait_task(pve_factory, second_node, run(lambda pve: pve.delete_vm(second, second_node), pve_factory))
        assert second not in run(lambda ha: ha.ha_vmids(), ha_factory)
        assert rule_of()["resources"] == f"vm:{first}"
        run(lambda ha: ha.delete_rule(rule_id), ha_factory)
        assert rule_id not in run(lambda ha: ha.affinity_rule_ids(), ha_factory)
        run(lambda ha: ha.disable_ha(first), ha_factory)
        assert first not in run(lambda ha: ha.ha_vmids(), ha_factory)
    finally:
        if rule_of():
            run(lambda ha: ha.delete_rule(rule_id), ha_factory)
        for vmid in (first, second):
            if vmid in run(lambda ha: ha.ha_vmids(), ha_factory):
                run(lambda ha: ha.disable_ha(vmid), ha_factory)
            if vmid in run(lambda pve: pve.all_vmids(), pve_factory):
                ssh(env, env["PVE_SSH_TARGET"], f"pvesh create /nodes/$(pvesh get /cluster/resources --type vm --output-format json | python3 -c \"import json,sys; print([v['node'] for v in json.load(sys.stdin) if v['vmid']=={vmid}][0])\")/qemu/{vmid}/status/stop >/dev/null 2>&1 || true")
                time.sleep(3)
                current = run(lambda pve: pve.node_of(vmid), pve_factory)
                wait_task(pve_factory, current, run(lambda pve: pve.delete_vm(vmid, current), pve_factory))
