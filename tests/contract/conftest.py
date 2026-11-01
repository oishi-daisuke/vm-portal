"""契約テストの準備。.env がなければテストを飛ばす。VM の作成は SSH で行う。"""
from pathlib import Path

import pytest

from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, load_env, ssh
from vm_portal.config import parse_api_urls
from vm_portal.pve import PveClient, PveHaClient

TEST_VM_NAME = "vm-portal-contract"
ENV = load_env()


@pytest.fixture(scope="session")
def env():
    if not ENV.get("PVE_TOKEN_SECRET"):
        pytest.skip(".env に接続情報がありません")
    return ENV


@pytest.fixture(scope="session")
def ca_file(env, tmp_path_factory):
    path = Path(tmp_path_factory.mktemp("ca")) / "pve-root-ca.pem"
    path.write_text(ssh(env, env["PVE_SSH_TARGET"], "cat /etc/pve/pve-root-ca.pem"), encoding="utf-8")
    return str(path)


@pytest.fixture(scope="session")
def pve_factory(env, ca_file):
    return lambda: PveClient(parse_api_urls(env["PVE_API_URL"]), env["PVE_TOKEN_ID"], env["PVE_TOKEN_SECRET"], ca_file)


@pytest.fixture(scope="session")
def ha_factory(env, ca_file):
    return lambda: PveHaClient(parse_api_urls(env["PVE_API_URL"]), env["PVE_HA_TOKEN_ID"], env["PVE_HA_TOKEN_SECRET"], ca_file)


@pytest.fixture(scope="session")
def test_vm(env):
    vmid = free_test_vmids(env)[0]
    create_test_vm(env, vmid, TEST_VM_NAME)
    yield vmid
    destroy_test_vm(env, vmid)


@pytest.fixture(scope="session")
def unused_vmid(env, test_vm):
    return free_test_vmids(env)[0]
