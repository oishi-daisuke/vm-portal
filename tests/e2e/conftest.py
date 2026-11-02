"""デプロイ済みのポータルと実 PVE を使うテストの準備。"""
import shlex

import httpx
import pytest
from playwright.sync_api import sync_playwright

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, load_env, ssh

ENV = load_env()


@pytest.fixture(scope="session")
def env():
    if not ENV.get("PORTAL_SSH_TARGET"):
        pytest.skip(".env にポータルの接続先がありません")
    return ENV


@pytest.fixture(scope="session")
def origin(env):
    return f"https://{env['PORTAL_SSH_TARGET'].split('@')[1]}:8443"


@pytest.fixture(scope="session")
def tenants(env):
    """2 つのテナントと VM を登録し、終わったら片付ける。"""
    own, other = free_test_vmids(env)[:2]
    target = env["PORTAL_SSH_TARGET"]

    def admin(*args, stdin=None):
        return ssh(env, target, "sudo vm-portal-admin " + " ".join(shlex.quote(str(a)) for a in args), stdin=stdin)

    def cleanup():
        for command in (
            ("user-delete", "e2e-alice"), ("user-delete", "e2e-bob"), ("user-delete", "e2e-norole"),
            ("vm-unassign", own), ("vm-unassign", other),
            ("tenant-delete", "e2e-a"), ("tenant-delete", "e2e-b"),
        ):
            admin(*command)

    create_test_vm(env, own, "e2e-own-vm")
    create_test_vm(env, other, "e2e-other-vm")
    admin("tenant-add", "e2e-a")
    admin("tenant-add", "e2e-b")
    admin("user-add", "e2e-alice", "--tenant", "e2e-a", "--role", "step1-operator", "--password-stdin", stdin=PASSWORD + "\n")
    admin("user-add", "e2e-bob", "--tenant", "e2e-b", "--role", "step1-operator", "--password-stdin", stdin=PASSWORD + "\n")
    admin("user-add", "e2e-norole", "--tenant", "e2e-a", "--password-stdin", stdin=PASSWORD + "\n")
    admin("vm-assign", own, "--tenant", "e2e-a")
    admin("vm-assign", other, "--tenant", "e2e-b")
    yield {"own": own, "other": other}
    cleanup()
    destroy_test_vm(env, own)
    destroy_test_vm(env, other)


@pytest.fixture
def api(origin):
    """実際のポータルへ HTTP で接続するクライアントを作る。"""
    clients = []

    def login(username):
        client = httpx.Client(base_url=origin, verify=False, headers={"Origin": origin}, timeout=30)
        clients.append(client)
        response = client.post("/api/login", json={"username": username, "password": PASSWORD})
        assert response.status_code == 200
        return client

    yield login
    for client in clients:
        client.close()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        # 開発 PC の Edge を使う。ブラウザをダウンロードしない
        instance = playwright.chromium.launch(channel="msedge")
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 1100, "height": 750})
    page = context.new_page()
    yield page
    context.close()


@pytest.fixture(scope="session")
def internal_words(env):
    """画面と応答に現れてはならない値。実環境から集める。"""
    target = env["PVE_SSH_TARGET"]
    nodes = ssh(env, target, "pvesh get /nodes --output-format json | python3 -c \"import json,sys; print('\\n'.join(n['node'] for n in json.load(sys.stdin)))\"").split()
    storages = ssh(env, target, "pvesm status | tail -n +2 | cut -d' ' -f1").split()
    return [*nodes, *storages, "vmbr0", "UPID", "vncticket", "PVEVNC", env["PVE_TOKEN_ID"], env["PVE_TOKEN_SECRET"], *env["PVE_API_URL"].split(","), env["PVE_HA_TOKEN_ID"], env["PVE_HA_TOKEN_SECRET"], "vzdump", "volid"]
