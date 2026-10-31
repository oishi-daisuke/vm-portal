"""デスクトップ（モード 0）を実際のブラウザと実 PVE で確認する。"""
import time

import pytest
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, ssh

pytestmark = pytest.mark.e2e

TENANT = "e2e-desktop"
USER = "e2e-desktop-user"
VM_NAME = "e2e-secret-desktop-name"


@pytest.fixture(scope="module")
def desktop(env):
    portal = env["PORTAL_SSH_TARGET"]
    pve = env["PVE_SSH_TARGET"]
    vmid = free_test_vmids(env)[0]

    def admin(command, stdin=None):
        return ssh(env, portal, f"sudo vm-portal-admin {command}", stdin=stdin)

    create_test_vm(env, vmid, VM_NAME)
    node = ssh(env, pve, "hostname").strip()
    ssh(env, pve, f"pvesh create /nodes/{node}/qemu/{vmid}/status/stop >/dev/null 2>&1")
    admin(f"tenant-add {TENANT}")
    admin(f"user-add {USER} --tenant {TENANT} --role desktop-user --password-stdin", stdin=PASSWORD + "\n")
    admin(f"vm-assign {vmid} --tenant {TENANT}")
    admin(f"desktop-bind {USER} {vmid}")
    admin(f"tenant-mode 0 --tenant {TENANT}")
    yield {"vmid": vmid, "admin": admin}
    for command in (f"user-delete {USER}", f"vm-unassign {vmid}", f"tenant-delete {TENANT}"):
        try:
            admin(command)
        except RuntimeError:
            pass
    destroy_test_vm(env, vmid)


def test_login_goes_straight_to_desktop_and_starts_vm(page, origin, desktop, env, internal_words):
    vmid = desktop["vmid"]
    captured = []
    frames = []
    page.on("response", lambda r: captured.append(f"{r.url}\n{r.text()}") if "/api/" in r.url else None)
    def watch_socket(ws):
        frames.append(ws.url)
        ws.on("framereceived", lambda data: frames.append(data if isinstance(data, str) else data.decode("latin-1")))

    page.on("websocket", watch_socket)

    page.goto(origin)
    page.get_by_label("ユーザー名").fill(USER)
    page.get_by_label("パスワード").fill(PASSWORD)
    page.get_by_role("button", name="ログイン").click()

    # 一覧を経由せず、停止中の VM を起動して接続する
    page.wait_for_url(f"{origin}/desktop.html")
    expect(page.locator("#console-status")).to_have_text("接続しました", timeout=120_000)
    canvas = page.locator("#screen canvas")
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
        page.wait_for_timeout(500)
    assert drawn, "画面が描画されませんでした"

    # VM ID、名前、電源の操作を見せない
    body = page.locator("body").inner_text()
    assert str(vmid) not in body
    assert VM_NAME not in body
    for name in ("起動", "シャットダウン", "再起動", "強制停止", "リセット", "削除", "コンソール"):
        expect(page.get_by_role("button", name=name, exact=True)).to_have_count(0)
    texts = [*captured, page.content(), *frames]
    for word in [*internal_words, VM_NAME, f"qemu/{vmid}"]:
        for text in texts:
            assert word not in text, word

    # 他の API は拒否される
    assert page.request.get(f"{origin}/api/vms").status == 403
    assert page.request.post(f"{origin}/api/vms/{vmid}/power", headers={"Origin": origin}, data={"action": "stop"}).status == 403

    # 一覧の画面を開いても、デスクトップへ戻る
    page.goto(origin)
    page.wait_for_url(f"{origin}/desktop.html")
    expect(page.locator("#console-status")).to_have_text("接続しました", timeout=30_000)

    # ログアウトするとログイン画面へ戻る
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator("#login")).to_be_visible()
    page.goto(f"{origin}/desktop.html")
    expect(page.locator("#login")).to_be_visible()
