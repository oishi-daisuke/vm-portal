"""デスクトップの自動再接続を実際のブラウザで確認する（REQ-017）。失敗の種類はブラウザの中で応答を差し替えて作る。"""
import time

import pytest
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import create_test_vm, destroy_test_vm, free_test_vmids, ssh

pytestmark = pytest.mark.e2e

TENANT = "e2e-reconnect"
USER = "e2e-reconnect-user"
STATUS = "#console-status"
CONSOLE = "**/api/desktop/console*"
STOPPED = "デスクトップが停止しています。"
GIVEN_UP = "接続できませんでした。"
WINDOW_MS = 300_000


@pytest.fixture(scope="module")
def desktop(env):
    portal = env["PORTAL_SSH_TARGET"]
    pve = env["PVE_SSH_TARGET"]
    vmid = free_test_vmids(env)[0]

    def admin(command, stdin=None):
        return ssh(env, portal, f"sudo vm-portal-admin {command}", stdin=stdin)

    create_test_vm(env, vmid, "e2e-reconnect-vm")
    admin(f"tenant-add {TENANT}")
    admin(f"user-add {USER} --tenant {TENANT} --role desktop-user --password-stdin", stdin=PASSWORD + "\n")
    admin(f"vm-assign {vmid} --tenant {TENANT}")
    admin(f"desktop-bind {USER} {vmid}")
    admin(f"tenant-mode 0 --tenant {TENANT}")
    node = ssh(env, pve, "hostname").strip()
    yield {"vmid": vmid, "admin": admin, "node": node, "pve": pve, "portal": portal}
    for command in (f"user-delete {USER}", f"vm-unassign {vmid}", f"tenant-delete {TENANT}"):
        try:
            admin(command)
        except RuntimeError:
            pass
    destroy_test_vm(env, vmid)


def vm_status(env, desktop):
    return ssh(env, desktop["pve"], f"qm status {desktop['vmid']}").split()[-1]


def stop_vm(env, desktop):
    # コンソールを閉じた直後は config のロックで失敗することがある
    deadline = time.time() + 60
    while vm_status(env, desktop) != "stopped":
        assert time.time() < deadline, "VM を止められませんでした"
        ssh(env, desktop["pve"], f"pvesh create /nodes/{desktop['node']}/qemu/{desktop['vmid']}/status/stop >/dev/null 2>&1 || true")
        time.sleep(3)


def log_in(page, origin):
    page.goto(origin)
    page.get_by_label("ユーザー名").fill(USER)
    page.get_by_label("パスワード").fill(PASSWORD)
    page.get_by_role("button", name="ログイン").click()
    page.wait_for_url(f"{origin}/desktop.html")


def connected(page, timeout=120_000):
    expect(page.locator(STATUS)).to_have_text("接続しました", timeout=timeout)
    expect(page.locator("#screen canvas")).to_be_visible()
    expect(page.locator("#cad")).to_be_enabled()


class Answers:
    """コンソールの接続権の要求を数え、指定があれば応答を差し替える。"""

    def __init__(self, page):
        self.urls = []
        self.status = None
        self.abort = False
        page.route(CONSOLE, self._handle)

    def _handle(self, route):
        self.urls.append(route.request.url)
        if self.abort:
            route.abort()
        elif self.status is None:
            route.continue_()
        else:
            route.fulfill(status=self.status, content_type="application/json", body="{}")


def stuck(page, answers, *, status=None, abort=False):
    """応答を差し替えた状態でデスクトップの画面を開く。"""
    answers.status, answers.abort = status, abort
    page.clock.install()
    page.goto(page.url)


def run_time(page, milliseconds, step=1_000):
    """偽の時計を進める。要求の処理を待つので、少しずつ進める。"""
    for _ in range(milliseconds // step):
        page.clock.fast_forward(step)
        page.wait_for_timeout(5)
    page.wait_for_timeout(200)


# 実際の切断
def test_reconnects_by_itself_after_portal_restart(page, origin, desktop, env):
    log_in(page, origin)
    answers = Answers(page)
    connected(page)
    ssh(env, desktop["portal"], "sudo systemctl restart vm-portal")
    # 切れてから戻るまで、ボタンを押さない
    connected(page, timeout=90_000)
    assert answers.urls, "接続権を取り直していません"
    assert all(url.endswith("?start=false") for url in answers.urls)
    assert page.locator("#reconnect").is_hidden()


def test_stopped_desktop_stays_stopped_until_asked(page, origin, desktop, env):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stop_vm(env, desktop)
    expect(page.locator(STATUS)).to_contain_text(STOPPED, timeout=90_000)
    expect(page.locator("#reconnect")).to_be_visible()
    expect(page.locator("#cad")).to_be_disabled()

    # 再試行の間、開いたままのタブが VM を起動しない
    page.wait_for_timeout(30_000)
    assert len(answers.urls) >= 2
    assert all(url.endswith("?start=false") for url in answers.urls)
    assert vm_status(env, desktop) == "stopped"

    answers.urls.clear()
    page.locator("#reconnect").click()
    connected(page)
    assert answers.urls[0].endswith("/api/desktop/console")
    assert vm_status(env, desktop) == "running"


def test_disabled_account_returns_to_login_without_retrying(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    desktop["admin"](f"user-disable {USER}")
    try:
        expect(page.locator("#login")).to_be_visible(timeout=60_000)
        count = len(answers.urls)
        page.wait_for_timeout(5_000)
        assert len(answers.urls) == count
    finally:
        desktop["admin"](f"user-enable {USER}")


def test_logout_stops_a_connected_screen_from_coming_back(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator("#login")).to_be_visible()
    page.wait_for_timeout(8_000)
    assert answers.urls == []


# 失敗の種類ごとの動作
@pytest.mark.parametrize("status", [404, 403, 400])
def test_refusals_are_not_retried(page, origin, desktop, status):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=status)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, 60_000)
    assert len(answers.urls) == 1


@pytest.mark.parametrize("status,abort", [(503, False), (500, False), (429, False), (None, True)])
def test_passing_failures_are_retried_and_then_given_up(page, origin, desktop, status, abort):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=status, abort=abort)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, WINDOW_MS - 40_000)
    assert len(answers.urls) >= 5
    expect(page.locator(STATUS)).not_to_contain_text(GIVEN_UP)

    run_time(page, 80_000)
    expect(page.locator(STATUS)).to_have_text(GIVEN_UP)
    expect(page.locator("#reconnect")).to_be_visible()
    # 間隔を広げているので、5 分で多くても 15 回
    assert len(answers.urls) <= 15
    count = len(answers.urls)
    run_time(page, 600_000, step=10_000)
    assert len(answers.urls) == count


def test_retry_spacing_grows(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    assert len(answers.urls) == 1
    run_time(page, 1_000)
    assert len(answers.urls) == 2
    run_time(page, 2_000)
    assert len(answers.urls) == 3
    run_time(page, 3_000)
    assert len(answers.urls) == 3
    run_time(page, 1_000)
    assert len(answers.urls) == 4


def test_page_load_may_still_start_while_retrying(page, origin, desktop):
    # 接続に成功するまでは、利用者が開いたときの依頼が続く
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, 4_000)
    assert len(answers.urls) >= 2
    assert all(url.endswith("/api/desktop/console") for url in answers.urls)


def test_button_retries_at_once_and_starts_counting_again(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, 15_000)
    count = len(answers.urls)
    page.locator("#reconnect").click()
    page.wait_for_timeout(200)
    assert len(answers.urls) == count + 1
    # 待っていた再試行は取り消され、間隔は最初に戻る
    run_time(page, 1_000)
    assert len(answers.urls) == count + 2


def test_logout_cancels_the_pending_retry(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator("#login")).to_be_visible()
    count = len(answers.urls)
    page.wait_for_timeout(3_000)
    assert len(answers.urls) == count


def test_failed_logout_says_so(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    page.route("**/api/logout", lambda route: route.abort())
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator(STATUS)).to_have_text("ログアウトできませんでした。もう一度お試しください。")
    assert "desktop.html" in page.url


# すぐに切れる接続
class Sockets:
    """開いた WebSocket をページの中で覚えて、テストから閉じられるようにする。"""

    def __init__(self, page):
        self.page = page
        page.add_init_script("""
          window.openedSockets = [];
          // noVNC は本物のプロトタイプと定数を見るので、作るところだけを横取りする
          window.WebSocket = new Proxy(window.WebSocket, {
            construct(target, args) {
              const socket = new target(...args);
              window.openedSockets.push(socket);
              return socket;
            },
          });
        """)

    def drop(self):
        self.page.evaluate("window.openedSockets.at(-1).close()")


# 実際の接続を使うので、ここからは実際の時間で測る
def test_short_connections_count_as_one_failure(page, origin, desktop):
    sockets = Sockets(page)
    answers = Answers(page)
    log_in(page, origin)
    connected(page)
    # 接続してすぐ切れると、間隔を引き継いで広げ続ける
    for delay in (1_000, 2_000, 4_000):
        answers.urls.clear()
        sockets.drop()
        expect(page.locator(STATUS)).to_contain_text("切断されました", timeout=10_000)
        page.wait_for_timeout(delay - 500)
        assert answers.urls == [], delay
        page.wait_for_timeout(1_500)
        assert len(answers.urls) == 1, delay
        connected(page, timeout=30_000)


def test_long_connection_starts_counting_again(page, origin, desktop):
    sockets = Sockets(page)
    answers = Answers(page)
    log_in(page, origin)
    connected(page)
    for _ in range(3):
        sockets.drop()
        expect(page.locator(STATUS)).to_contain_text("切断されました", timeout=10_000)
        connected(page, timeout=30_000)
    # 60 秒つながっていれば、次の切断は最初の間隔に戻る。引き継ぐと 8 秒待つ
    page.wait_for_timeout(61_000)
    answers.urls.clear()
    sockets.drop()
    expect(page.locator(STATUS)).to_contain_text("切断されました", timeout=10_000)
    page.wait_for_timeout(2_000)
    assert len(answers.urls) == 1
    connected(page, timeout=30_000)


def test_flapping_connection_gives_up(page, origin, desktop):
    sockets = Sockets(page)
    answers = Answers(page)
    log_in(page, origin)
    connected(page)
    # 接続に成功してもすぐ切れるなら、5 分で諦める。監査ログを増やし続けない
    status = page.locator(STATUS)
    deadline = time.time() + 400
    while status.text_content().strip() != "切断されました":
        assert time.time() < deadline, "諦めませんでした"
        if status.text_content().strip() == "接続しました":
            sockets.drop()
        page.wait_for_timeout(200)
    expect(page.locator("#reconnect")).to_be_visible()
    count = len(answers.urls)
    assert count <= 15
    page.wait_for_timeout(45_000)
    assert len(answers.urls) == count
