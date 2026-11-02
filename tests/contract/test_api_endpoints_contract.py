"""接続先の切り替えを実機で確かめる。止まったノードは、接続を受けないアドレスで代用する。"""
import asyncio
import json
import time
from urllib.parse import urlsplit

import certifi
import pytest

from tests.live import ssh
from vm_portal.config import parse_api_urls
from vm_portal.pve import NOT_DELIVERED, PveClient, PveError, PveHaClient, supports

pytestmark = pytest.mark.contract

DEAD = "https://127.0.0.1:1"


def run(client, make_call):
    async def call():
        try:
            return await make_call(client)
        finally:
            await client.aclose()
    return asyncio.run(call())


def reaches_status(client_for, vmid, wanted, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if run(client_for(), lambda pve: pve.vm_status(vmid))["status"] == wanted:
            return True
        time.sleep(1)
    return False


def stop_vm(client_for, vmid):
    """コンソールを閉じた直後の停止は、VM の設定のロックで失敗することがあるので繰り返す。"""
    for _ in range(4):
        run(client_for(), lambda pve: pve.power(vmid, "stop"))
        if reaches_status(client_for, vmid, "stopped", seconds=20):
            return
    raise AssertionError(f"VM {vmid} を停止できませんでした")


@pytest.fixture(scope="module")
def client_for(env, ca_file):
    return lambda *urls: PveClient(urls or parse_api_urls(env["PVE_API_URL"]), env["PVE_TOKEN_ID"], env["PVE_TOKEN_SECRET"], ca_file)


@pytest.fixture(scope="module")
def node_urls(env):
    """クラスタの全ノードの API の URL。ポータルのトークンでは読めないので SSH で調べる。"""
    status = json.loads(ssh(env, env["PVE_SSH_TARGET"], "pvesh get /cluster/status --output-format json"))
    port = urlsplit(parse_api_urls(env["PVE_API_URL"])[0]).port or 443
    urls = [
        f"https://[{node['ip']}]:{port}" if ":" in node["ip"] else f"https://{node['ip']}:{port}"
        for node in status if node.get("type") == "node" and node.get("online")
    ]
    assert len(urls) >= 2, "切り替えの確認には 2 ノード以上が必要です"
    return urls


@pytest.fixture
def running_vm(client_for, test_vm):
    """テスト用の VM を起動しておく。他のテストも起動中の VM を前提にするので、止めずに終える。"""
    run(client_for(), lambda pve: pve.power(test_vm, "start"))
    assert reaches_status(client_for, test_vm, "running")
    return test_vm


def test_every_node_serves_the_token_with_the_cluster_ca(client_for, node_urls, test_vm):
    """どのノードも同じ CA で検証でき、同じトークンで同じクラスタの情報を返す。"""
    expected = run(client_for(), lambda pve: pve.all_vmids())
    assert test_vm in expected
    for url in node_urls:
        assert parse_api_urls(url) == (url,)
        assert supports(run(client_for(url), lambda pve: pve.version()), "9.2")
        assert run(client_for(url), lambda pve: pve.all_vmids()) == expected


def test_both_tokens_can_read_every_node(env, ca_file, client_for, node_urls, test_vm):
    """ないと判断するときの読み取りは、全ノードへ送る。"""
    assert run(client_for(*node_urls), lambda pve: pve.vmids_on_every_endpoint()) == run(client_for(), lambda pve: pve.all_vmids())
    ha = PveHaClient(tuple(node_urls), env["PVE_HA_TOKEN_ID"], env["PVE_HA_TOKEN_SECRET"], ca_file)
    assert isinstance(run(ha, lambda client: client.rule_ids_on_every_endpoint()), set)


def test_certificate_failure_counts_as_not_delivered(env):
    """クラスタの CA を信頼しないと接続できず、変更の依頼を次へ送ってよい失敗になる。トークンは送られない。"""
    client = PveClient(parse_api_urls(env["PVE_API_URL"])[0], env["PVE_TOKEN_ID"], env["PVE_TOKEN_SECRET"], certifi.where())
    with pytest.raises(PveError) as error:
        run(client, lambda pve: pve.version())
    assert isinstance(error.value.__cause__, NOT_DELIVERED)


def test_read_moves_past_a_dead_endpoint(client_for, node_urls, test_vm):
    client = client_for(DEAD, *node_urls)

    async def scenario(pve):
        vms = await pve.list_vms()
        return [vm["vmid"] for vm in vms], pve.base_url
    vmids, used = run(client, scenario)
    assert test_vm in vmids
    assert used == node_urls[0]


def test_dead_endpoint_is_reported_as_unusable(client_for, node_urls):
    versions = run(client_for(DEAD, node_urls[0]), lambda pve: pve.endpoint_versions())
    assert versions[0] is None
    assert supports(versions[1], "9.2")


def test_write_moves_past_a_dead_endpoint(client_for, node_urls, test_vm):
    """届いていない変更の依頼は、次のノードで実行される。テスト用の VM は作成時に起動しているので、先に止める。"""
    stop_vm(client_for, test_vm)
    run(client_for(DEAD, *node_urls), lambda pve: pve.power(test_vm, "start"))
    assert reaches_status(client_for, test_vm, "running")


def test_console_works_through_every_node(client_for, node_urls, running_vm):
    """VM のないノードを経由しても、コンソールの WebSocket がつながる。"""
    for url in node_urls:
        async def scenario(pve):
            _ticket, connection = await pve.open_console(running_vm)
            try:
                return await asyncio.wait_for(connection.recv(), 15)
            finally:
                await connection.close()
        greeting = run(client_for(DEAD, url), scenario)
        assert bytes(greeting).startswith(b"RFB ")
