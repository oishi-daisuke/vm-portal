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
STOPPED = "デスクトップが動いていません。"
GIVEN_UP = "接続できませんでした。"
RECONNECTING = "接続し直しています…"
STARTING = "デスクトップを起動しています…"
LOGOUT_FAILED = "ログアウトできませんでした。もう一度お試しください。"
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


def only_first_asks_to_start(urls):
    assert urls[0].endswith("/api/desktop/console")
    assert all(url.endswith("?start=false") for url in urls[1:])


class Answers:
    """コンソールの接続権の要求を数え、指定があれば応答を差し替える。"""

    def __init__(self, page):
        self.urls = []
        self.status = None
        self.abort = False
        self.hold = False
        page.route(CONSOLE, self._handle)

    def _handle(self, route):
        self.urls.append(route.request.url)
        if self.hold:
            return
        if self.abort:
            route.abort()
        elif self.status is None:
            route.continue_()
        else:
            route.fulfill(status=self.status, content_type="application/json", body="{}")


class HeldLogout:
    """ログアウトの応答を止めておく。ページが移動すると再試行の有無を確かめられないため。"""

    def __init__(self, page):
        self.routes = []
        page.route("**/api/logout", lambda route: self.routes.append(route))

    def release(self):
        self.routes[0].continue_()

    def fail(self):
        self.routes[0].abort()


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


def click_logout(page):
    page.get_by_role("button", name="ログアウト").click()
    page.wait_for_timeout(200)


# 実際の切断
def test_reconnects_by_itself_after_portal_restart(page, origin, desktop, env):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    ssh(env, desktop["portal"], "sudo systemctl restart vm-portal")
    # 切れてから戻るまで、ボタンを押さない
    deadline = time.time() + 60
    while not answers.urls:
        assert time.time() < deadline, "接続権を取り直していません"
        page.wait_for_timeout(200)
    connected(page, timeout=90_000)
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
    only_first_asks_to_start(answers.urls)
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


def test_refused_socket_does_not_ask_to_start_again(page, origin, desktop):
    # 同時接続の上限などで拒否され続けるタブが、止められた VM を起動しないようにする
    page.add_init_script("""
      window.WebSocket = new Proxy(window.WebSocket, {
        construct(target, args) {
          return new target(args[0].split("/ws/console/")[0] + "/ws/console/refused", args[1]);
        },
      });
    """)
    answers = Answers(page)
    log_in(page, origin)
    expect(page.locator(STATUS)).to_contain_text("切断されました", timeout=120_000)
    page.wait_for_timeout(4_000)
    assert len(answers.urls) >= 2
    only_first_asks_to_start(answers.urls)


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


def test_only_the_first_request_may_start(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, 4_000)
    assert len(answers.urls) >= 3
    only_first_asks_to_start(answers.urls)


def test_start_wait_does_not_ask_again_and_gives_up(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=202)
    expect(page.locator(STATUS)).to_have_text(STARTING, timeout=10_000)
    # 起動の依頼の後は 409 でも待つ
    answers.status = 409
    run_time(page, 150_000)
    expect(page.locator(STATUS)).to_have_text(STARTING)
    assert len(answers.urls) >= 3
    only_first_asks_to_start(answers.urls)
    run_time(page, 40_000)
    expect(page.locator(STATUS)).to_have_text("起動に時間がかかっています。もう一度お試しください。")
    expect(page.locator("#reconnect")).to_be_visible()
    count = len(answers.urls)
    run_time(page, 60_000)
    assert len(answers.urls) == count


def test_button_starts_the_start_wait_again(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=202)
    expect(page.locator(STATUS)).to_have_text(STARTING, timeout=10_000)
    answers.status, answers.abort = None, True
    run_time(page, 200_000)
    answers.status, answers.abort = 202, False
    page.locator("#reconnect").click()
    expect(page.locator(STATUS)).to_have_text(STARTING)


def test_stopped_message_stays_after_giving_up(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    answers.status = 409
    run_time(page, WINDOW_MS + 40_000)
    expect(page.locator(STATUS)).to_contain_text(STOPPED)
    expect(page.locator("#reconnect")).to_be_visible()
    count = len(answers.urls)
    run_time(page, 120_000, step=10_000)
    assert len(answers.urls) == count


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
    # 間隔は最初に戻る
    run_time(page, 1_000)
    assert len(answers.urls) == count + 2


def test_button_cancels_the_pending_retry(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    run_time(page, 15_000)
    count = len(answers.urls)
    # 応答を待つ間に、待っていた再試行が重ならない
    answers.hold = True
    page.locator("#reconnect").click()
    run_time(page, 40_000)
    assert len(answers.urls) == count + 1


def test_stop_after_start_wait_shows_stopped(page, origin, desktop):
    # 起動を待って接続した後に止められたら、起動中とは表示しない
    sockets = Sockets(page)
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    answers.status = 202
    page.goto(page.url)
    expect(page.locator(STATUS)).to_have_text(STARTING, timeout=10_000)
    answers.status = None
    connected(page, timeout=30_000)
    answers.status = 409
    sockets.drop()
    expect(page.locator(STATUS)).to_contain_text(STOPPED, timeout=15_000)


# 時間切れは AbortSignal の実際の時間で測る
def test_unanswered_request_is_given_up_and_retried(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    answers.hold = True
    page.goto(page.url)
    page.wait_for_timeout(55_000)
    assert len(answers.urls) == 1
    expect(page.locator(STATUS)).not_to_contain_text(RECONNECTING)
    expect(page.locator(STATUS)).to_contain_text(RECONNECTING, timeout=10_000)
    expect(page.locator("#reconnect")).to_be_visible()


def test_unanswered_socket_is_given_up_and_retried(page, origin, desktop):
    # 応答しない WebSocket の代わりを渡す。noVNC は直接のプロトタイプに次の名前があるかを見る
    page.add_init_script("""
      class Unanswered {
        send() {}
        close() {
          this.readyState = 3;
          if (this.onclose) { this.onclose({ code: 1006, reason: "" }); }
        }
      }
      for (const name of ["binaryType", "onerror", "onmessage", "onopen", "onclose", "protocol"]) {
        Unanswered.prototype[name] = null;
      }
      Unanswered.prototype.readyState = 0;
      window.WebSocket = new Proxy(window.WebSocket, { construct() { return new Unanswered(); } });
    """)
    answers = Answers(page)
    log_in(page, origin)
    expect(page.locator(STATUS)).to_have_text("接続中…", timeout=120_000)
    count = len(answers.urls)
    page.wait_for_timeout(55_000)
    assert len(answers.urls) == count
    expect(page.locator(STATUS)).to_contain_text("切断されました", timeout=15_000)
    expect(page.locator("#reconnect")).to_be_visible()


# ログアウト
def test_disconnect_during_logout_is_not_retried(page, origin, desktop):
    sockets = Sockets(page)
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    logout = HeldLogout(page)
    click_logout(page)
    # 要求の間は重ねて押せない
    expect(page.get_by_role("button", name="ログアウト")).to_be_disabled()
    sockets.drop()
    page.wait_for_timeout(5_000)
    assert answers.urls == []
    expect(page.locator("#reconnect")).to_be_hidden()
    logout.release()
    expect(page.locator("#login")).to_be_visible()


def test_logout_cancels_the_pending_retry(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    logout = HeldLogout(page)
    click_logout(page)
    count = len(answers.urls)
    # ログアウトの要求の時間切れ（60 秒）より短く進める
    run_time(page, 40_000)
    assert len(answers.urls) == count
    logout.release()
    expect(page.locator("#login")).to_be_visible()


def test_answer_arriving_during_logout_is_not_used(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    held = []
    page.route(CONSOLE, lambda route: held.append(route))
    page.goto(page.url)
    page.wait_for_timeout(500)
    assert held
    logout = HeldLogout(page)
    click_logout(page)
    # 接続権を受け取っても、接続を開かない
    sockets = []
    page.on("websocket", lambda socket: sockets.append(socket))
    held[0].continue_()
    page.wait_for_timeout(2_000)
    assert sockets == []
    logout.release()
    expect(page.locator("#login")).to_be_visible()


@pytest.mark.parametrize("status,abort", [(None, True), (503, False), (502, False)])
def test_failed_logout_says_so_and_stays(page, origin, desktop, status, abort):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    page.route(
        "**/api/logout",
        lambda route: route.abort() if abort else route.fulfill(status=status, content_type="application/json", body="{}"),
    )
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator(STATUS)).to_have_text(LOGOUT_FAILED)
    assert page.url.endswith("/desktop.html")
    # 接続したままなので、取り直さない
    page.wait_for_timeout(3_000)
    assert answers.urls == []
    expect(page.locator(STATUS)).to_have_text(LOGOUT_FAILED)
    expect(page.locator("#cad")).to_be_enabled()
    expect(page.locator("#reconnect")).to_be_hidden()
    expect(page.get_by_role("button", name="ログアウト")).to_be_enabled()


def test_logout_answered_with_401_goes_to_login(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    # すでにセッションがない応答を作る
    page.route("**/api/logout", lambda route: route.fulfill(status=401, content_type="application/json", body="{}"))
    page.route("**/api/me", lambda route: route.fulfill(status=401, content_type="application/json", body="{}"))
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator("#login")).to_be_visible()


def test_button_during_logout_sends_nothing(page, origin, desktop):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    stuck(page, answers, status=503)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    logout = HeldLogout(page)
    click_logout(page)
    count = len(answers.urls)
    page.locator("#reconnect").click()
    run_time(page, 5_000)
    assert len(answers.urls) == count
    logout.release()
    expect(page.locator("#login")).to_be_visible()


@pytest.mark.parametrize("ended", ["refused", "given_up", "start_wait"])
def test_failed_logout_does_not_resume_what_had_ended(page, origin, desktop, ended):
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    if ended == "refused":
        stuck(page, answers, status=404)
    elif ended == "given_up":
        stuck(page, answers, status=503)
        expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
        run_time(page, WINDOW_MS + 40_000)
    else:
        stuck(page, answers, status=202)
        expect(page.locator(STATUS)).to_have_text(STARTING, timeout=10_000)
        run_time(page, 190_000)
    expect(page.locator("#reconnect")).to_be_visible(timeout=10_000)
    count = len(answers.urls)
    page.route("**/api/logout", lambda route: route.abort())
    page.get_by_role("button", name="ログアウト").click()
    expect(page.locator(STATUS)).to_have_text(LOGOUT_FAILED)
    run_time(page, 30_000)
    assert len(answers.urls) == count
    expect(page.locator("#reconnect")).to_be_visible()


def test_failed_logout_resumes_a_dropped_screen(page, origin, desktop):
    sockets = Sockets(page)
    log_in(page, origin)
    connected(page)
    answers = Answers(page)
    logout = HeldLogout(page)
    click_logout(page)
    sockets.drop()
    page.wait_for_timeout(1_000)
    logout.fail()
    expect(page.locator(STATUS)).to_have_text(LOGOUT_FAILED)
    expect(page.locator("#reconnect")).to_be_visible()
    connected(page, timeout=30_000)
    assert all(url.endswith("?start=false") for url in answers.urls)
    assert len(answers.urls) == 1
    expect(page.locator("#screen canvas")).to_have_count(1)


# すぐに切れる接続。実際の接続を使うので、実際の時間で測る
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
