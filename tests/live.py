"""検証環境へ接続するテストの共通処理。接続先は .env から読む。"""
import os
import re
import secrets
import subprocess

from vm_portal.config import REPO_ROOT

# 実行ごとに作るテスト用のパスワード。conftest に置くと二重に読み込まれて値がずれる
E2E_PASSWORD = secrets.token_urlsafe(18)


def load_env():
    path = REPO_ROOT / ".env"
    if not path.exists():
        return {}
    pairs = (
        line.strip().split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    return {key: value for key, value in pairs}


def ssh(env, target, command, stdin=None):
    key = os.path.expanduser(env["PVE_SSH_KEY"])
    result = subprocess.run(
        ["ssh", "-i", key, "-o", "BatchMode=yes", target, command],
        capture_output=True, text=True, encoding="utf-8", errors="replace", input=stdin,
    )
    if result.returncode != 0:
        raise RuntimeError(f"exit {result.returncode}: {result.stderr}")
    return result.stdout


def used_vmids(env):
    output = ssh(env, env["PVE_SSH_TARGET"], "pvesh get /cluster/resources --type vm --output-format json")
    return {int(vmid) for vmid in re.findall(r'"vmid":(\d+)', output)}


def free_test_vmids(env):
    used = used_vmids(env)
    return [i for i in range(int(env["TEST_VMID_MIN"]), int(env["TEST_VMID_MAX"]) + 1) if i not in used]


def create_test_vm(env, vmid, name):
    """ディスクのない VM を作って起動する。"""
    ssh(env, env["PVE_SSH_TARGET"], f"qm create {vmid} --name {name} --memory 256 --ostype other --tags vm-portal-test && qm start {vmid}")


def destroy_test_vm(env, vmid):
    """ディスクがないため、設定の削除だけで片付く。直前の電源操作のロックが残る間は再試行する。"""
    if not int(env["TEST_VMID_MIN"]) <= vmid <= int(env["TEST_VMID_MAX"]):
        raise ValueError(vmid)
    node = ssh(env, env["PVE_SSH_TARGET"], (
        "pvesh get /cluster/resources --type vm --output-format json | python3 -c "
        f"\"import json,sys; print([v['node'] for v in json.load(sys.stdin) if v['vmid']=={vmid}][0])\""
    )).strip()
    # VM は別のノードにあることがある。pvesh なら所在のノードへ転送される
    api = f"/nodes/{node}/qemu/{vmid}"
    ssh(env, env["PVE_SSH_TARGET"], (
        f"for i in 1 2 3 4 5 6; do pvesh create {api}/status/stop --skiplock 1 >/dev/null 2>&1; "
        f"pvesh delete {api} --purge 1 --destroy-unreferenced-disks 0 >/dev/null 2>&1 && exit 0; "
        "sleep 10; done; exit 1"
    ))
