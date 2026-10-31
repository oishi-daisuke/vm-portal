"""契約テストの準備。.env がなければテストを飛ばす。VM の作成は SSH で行う。"""
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from vm_portal.config import REPO_ROOT
from vm_portal.pve import PveClient

TEST_VM_NAME = "vm-portal-contract"


def load_env():
    path = REPO_ROOT / ".env"
    if not path.exists():
        return {}
    pairs = (line.strip().split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line and not line.startswith("#"))
    return {key: value for key, value in pairs}


ENV = load_env()


@pytest.fixture(scope="session")
def env():
    if not ENV.get("PVE_TOKEN_SECRET"):
        pytest.skip(".env に接続情報がありません")
    return ENV


def ssh(env, command):
    key = os.path.expanduser(env["PVE_SSH_KEY"])
    result = subprocess.run(
        ["ssh", "-i", key, "-o", "BatchMode=yes", env["PVE_SSH_TARGET"], command],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{command}: exit {result.returncode}: {result.stderr}")
    return result.stdout


@pytest.fixture(scope="session")
def ca_file(env, tmp_path_factory):
    path = Path(tmp_path_factory.mktemp("ca")) / "pve-root-ca.pem"
    path.write_text(ssh(env, "cat /etc/pve/pve-root-ca.pem"), encoding="utf-8")
    return str(path)


@pytest.fixture(scope="session")
def pve_factory(env, ca_file):
    return lambda: PveClient(env["PVE_API_URL"], env["PVE_TOKEN_ID"], env["PVE_TOKEN_SECRET"], ca_file)


def _test_vmids(env):
    return range(int(env["TEST_VMID_MIN"]), int(env["TEST_VMID_MAX"]) + 1)


@pytest.fixture(scope="session")
def test_vm(env):
    """テスト用範囲の空き ID に、ディスクのない VM を作って起動する。"""
    used = set(ssh(env, "pvesh get /cluster/resources --type vm --output-format json | grep -o '\"vmid\":[0-9]*' | cut -d: -f2").split())
    vmid = next(i for i in _test_vmids(env) if str(i) not in used)
    ssh(env, f"qm create {vmid} --name {shlex.quote(TEST_VM_NAME)} --memory 256 --ostype other --tags vm-portal-test && qm start {vmid}")
    yield vmid
    # ディスクがないため、設定の削除だけで片付く。直前の電源操作のロックが残る間は再試行する
    ssh(env, (
        f"for i in 1 2 3 4 5 6; do qm stop {vmid} --skiplock 1 "
        f"&& qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 0 && exit 0; sleep 10; done; exit 1"
    ))


@pytest.fixture(scope="session")
def unused_vmid(env, test_vm):
    used = set(ssh(env, "pvesh get /cluster/resources --type vm --output-format json | grep -o '\"vmid\":[0-9]*' | cut -d: -f2").split())
    return next(i for i in _test_vmids(env) if str(i) not in used)
