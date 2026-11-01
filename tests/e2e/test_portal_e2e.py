"""デプロイ済みのポータルを実際のブラウザと実 PVE で確認する。"""
import socket
import time

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, ssh

pytestmark = pytest.mark.e2e


def sign_in(page, origin, username="e2e-alice", password=PASSWORD):
    page.goto(origin)
    page.get_by_label("ユーザー名").fill(username)
    page.get_by_label("パスワード").fill(password)
    page.get_by_role("button", name="ログイン").click()


def row_of(page, vmid):
    return page.locator(f'tr[data-vmid="{vmid}"]')


def wait_status(page, vmid, label):
    deadline = time.time() + 60
    while time.time() < deadline:
        page.get_by_role("button", name="更新").click()
        page.wait_for_timeout(1000)
        # 「停止」は「強制停止」ボタンにも含まれるため、状態の列だけを見る
        if row_of(page, vmid).locator("td").nth(2).inner_text() == label:
            return
    pytest.fail(f"{vmid} が {label} になりませんでした")


def test_wrong_password_shows_generic_error(page, origin, tenants):
    sign_in(page, origin, password="wrong-password-123")
    expect(page.locator("#login-error")).to_contain_text("ログインできませんでした")
    expect(page.locator("#vms")).to_be_hidden()


def test_full_flow_without_leaks(page, origin, tenants, internal_words):
    own, other = tenants["own"], tenants["other"]
    captured = []
    frames = []
    errors = []

    def on_response(response):
        if response.url.startswith(origin) and "/novnc/" not in response.url:
            try:
                captured.append(f"{response.url}\n{response.all_headers()}\n{response.text()}")
            except PlaywrightError:
                pass  # ポップアップを閉じた後に届いた応答は本文を読めない

    def watch(target):
        target.on("response", on_response)
        target.on("console", lambda m: errors.append(f"{m.text} {m.location.get('url')}") if m.type == "error" else None)
        target.on("pageerror", lambda e: errors.append(str(e)))
        target.on("websocket", lambda ws: (
            frames.append(ws.url),
            ws.on("framereceived", lambda p: frames.append(p if isinstance(p, str) else p.decode("latin-1"))),
        ))

    watch(page)
    sign_in(page, origin)

    # 自テナントの VM だけが見える
    expect(row_of(page, own)).to_be_visible()
    expect(row_of(page, other)).to_have_count(0)
    expect(page.locator("#who")).to_contain_text("e2e-alice")

    # 強制停止と起動（確認ダイアログを含む）
    wait_status(page, own, "稼働中")
    page.once("dialog", lambda dialog: dialog.accept())
    row_of(page, own).get_by_role("button", name="強制停止").click()
    expect(page.locator("#message")).to_contain_text("強制停止を受け付けました")
    wait_status(page, own, "停止")
    expect(row_of(page, own).get_by_role("button", name="コンソール")).to_have_count(0)
    row_of(page, own).get_by_role("button", name="起動", exact=True).click()
    wait_status(page, own, "稼働中")

    # コンソールを開き、画面が描画されることを確認する
    with page.context.expect_page() as popup_info:
        row_of(page, own).get_by_role("button", name="コンソール").click()
    console = popup_info.value
    watch(console)
    console.wait_for_load_state()
    expect(console.locator("#console-status")).to_have_text("接続しました", timeout=30_000)
    canvas = console.locator("#screen canvas")
    expect(canvas).to_be_visible()

    deadline = time.time() + 30
    drawn = False
    while time.time() < deadline and not drawn:
        drawn = canvas.evaluate(
            """c => {
              const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
              for (let i = 0; i < d.length; i += 4) { if (d[i] || d[i + 1] || d[i + 2]) return true; }
              return false;
            }"""
        )
        console.wait_for_timeout(500)
    assert drawn, "コンソールの画面が描画されませんでした"
    console.close()

    # 取得した応答、画面、WebSocket に内部情報がない
    content = page.content()
    texts = [*captured, content, *frames]
    for word in internal_words:
        for text in texts:
            assert word not in text, word
    # ログイン前の /api/me の 401 だけは、ブラウザが記録する想定内のエラー
    # favicon はブラウザが自動で要求する
    unexpected = [error for error in errors if "status of 401" not in error and "/favicon.ico" not in error]
    assert unexpected == [], unexpected

    # ログアウトすると一覧へ戻れない
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator("#login")).to_be_visible()
    page.reload()
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#vms")).to_be_hidden()


def test_authorization_against_real_pve(api, tenants, origin):
    own, other = tenants["own"], tenants["other"]
    alice, bob, norole = api("e2e-alice"), api("e2e-bob"), api("e2e-norole")

    assert [vm["vmid"] for vm in alice.get("/api/vms").json()] == [own]
    assert [vm["vmid"] for vm in bob.get("/api/vms").json()] == [other]
    assert norole.get("/api/vms").status_code == 403

    # 前のテストの状態によらず、リセットできるように起動しておく
    alice.post(f"/api/vms/{own}/power", json={"action": "start"})
    deadline = time.time() + 60
    while alice.get(f"/api/vms/{own}").json()["status"] != "running" and time.time() < deadline:
        time.sleep(1)

    for path, body, ok in (
        (f"/api/vms/{{}}", None, 200),
        (f"/api/vms/{{}}/power", {"action": "reset"}, 202),
    ):
        method = "POST" if body else "GET"
        assert alice.request(method, path.format(own), json=body).status_code == ok
        theirs = alice.request(method, path.format(other), json=body)
        missing = alice.request(method, path.format(9099), json=body)
        assert theirs.status_code == missing.status_code == 404
        assert theirs.content == missing.content
        assert norole.request(method, path.format(own), json=body).status_code == 403
    assert alice.post(f"/api/vms/{other}/console").status_code == 404
    assert alice.post(f"/api/vms/{own}/power", json={"action": "start", "node": "x"}).status_code == 400
    evil = alice.post(f"/api/vms/{own}/power", json={"action": "start"}, headers={"Origin": "https://evil.invalid"})
    assert evil.status_code == 403


def test_reused_vmid_is_hidden_from_previous_tenant(api, env, tenants):
    vmid = free_test_vmids(env)[0]
    admin = f"sudo vm-portal-admin vm-assign {vmid} --tenant e2e-a"
    create_test_vm(env, vmid, "e2e-first-vm")
    try:
        ssh(env, env["PORTAL_SSH_TARGET"], admin)
        alice = api("e2e-alice")
        assert alice.get(f"/api/vms/{vmid}").status_code == 200
        destroy_test_vm(env, vmid)
        create_test_vm(env, vmid, "e2e-second-vm")
        assert alice.get(f"/api/vms/{vmid}").status_code == 404
        assert alice.post(f"/api/vms/{vmid}/power", json={"action": "stop"}).status_code == 404
        assert alice.post(f"/api/vms/{vmid}/console").status_code == 404
        assert vmid not in [vm["vmid"] for vm in alice.get("/api/vms").json()]
    finally:
        ssh(env, env["PORTAL_SSH_TARGET"], f"sudo vm-portal-admin vm-unassign {vmid}")
        destroy_test_vm(env, vmid)


def test_infrastructure_vm_cannot_be_assigned(env, tenants):
    with pytest.raises(RuntimeError):
        ssh(env, env["PORTAL_SSH_TARGET"], f"sudo vm-portal-admin vm-assign {env['PORTAL_VMID']} --tenant e2e-a")


def test_idle_connections_do_not_stop_the_portal(env, origin):
    # 同じ送信元からの多数のアイドル接続で、他の送信元の利用が止まらない
    host, port = origin.removeprefix("https://").split(":")
    sockets = []
    try:
        for _ in range(300):
            try:
                sockets.append(socket.create_connection((host, int(port)), timeout=0.2))
            except OSError:
                pass  # 送信元ごとの上限で破棄される
        assert 0 < len(sockets) <= 64 + 1
        code = ssh(env, env["PORTAL_SSH_TARGET"], "curl -sk -o /dev/null -w '%{http_code}' https://127.0.0.1:8443/api/me")
        assert code == "401"
    finally:
        for connection in sockets:
            connection.close()


def test_portal_vm_holds_no_ssh_private_key(env):
    found = ssh(
        env, env["PORTAL_SSH_TARGET"],
        "sudo find /home /root /opt/vm-portal/current /etc/vm-portal /var/lib/vm-portal -type f "
        r"\( -name 'id_*' -o -name '*.pem' -o -name '*.key' \) ! -name '*.pub' "
        "-exec grep -l 'OPENSSH PRIVATE KEY' {} +; true",
    )
    assert found.strip() == ""


def test_service_runs_unprivileged(env):
    output = ssh(env, env["PORTAL_SSH_TARGET"], "systemctl show vm-portal -p User -p NoNewPrivileges -p ActiveState; sudo stat -c '%a %U %G' /etc/vm-portal/portal.env")
    assert "User=vm-portal" in output
    assert "NoNewPrivileges=yes" in output
    assert "ActiveState=active" in output
    assert "640 root vm-portal" in output
