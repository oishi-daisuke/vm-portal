"""管理者用の画面を、デプロイ済みのポータルと実際のブラウザで確かめる（Issue #46）。

デプロイした PORTAL_ADMIN_GUI の設定で動く。same-origin と separate-listener の両方を確かめるには、
それぞれの設定でデプロイして実行する（docs/deploy.md）。off のときは飛ばす。
管理者、テナント、利用者は、このテストの間だけ作り、終わったら消す。TOTP の秘密とパスワードは表示しない。
"""
import re
import secrets
import shlex
import time

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import ssh
from vm_portal import totp

pytestmark = pytest.mark.e2e

ADMIN = "e2e-gui-admin"
ADMIN_PASSWORD = secrets.token_urlsafe(24)
TENANT = "e2e-gui"
USER = "e2e-gui-user"
NEW_PASSWORD = secrets.token_urlsafe(18)


@pytest.fixture(scope="module")
def deployed(env, origin):
    """(設定, 管理者用の画面の Origin) を返す。デプロイ先の portal.env から読む。"""
    output = ssh(env, env["PORTAL_SSH_TARGET"], "sudo grep -E '^PORTAL_ADMIN_(GUI|ORIGIN)=' /etc/vm-portal/portal.env || true")
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    mode = values.get("PORTAL_ADMIN_GUI", "off")
    if mode == "off":
        pytest.skip("PORTAL_ADMIN_GUI が off でデプロイされています")
    return mode, origin if mode == "same-origin" else values["PORTAL_ADMIN_ORIGIN"]


@pytest.fixture(scope="module")
def admin_secret(env, deployed):
    """一時的な管理者を CLI で作り、TOTP の秘密を返す。"""
    target = env["PORTAL_SSH_TARGET"]

    def cli(*args, stdin=None):
        return ssh(env, target, "sudo vm-portal-admin " + " ".join(shlex.quote(str(a)) for a in args), stdin=stdin)

    def cleanup():
        for command in (("user-delete", USER), ("tenant-delete", TENANT), ("admin-delete", ADMIN)):
            try:
                cli(*command)
            except RuntimeError:
                pass  # 作る前に失敗したか、テストの中で消した

    cleanup()
    output = cli("admin-add", ADMIN, "--password-stdin", stdin=ADMIN_PASSWORD + "\n")
    match = re.search(r"^秘密: (\S+)$", output, re.MULTILINE)
    assert match, "admin-add の出力に TOTP の秘密がありません"
    yield match.group(1)
    cleanup()


def current_code(secret):
    # サーバーは前後 1 区切りまで受け付ける。区切りの終わり際なら、次の区切りまで待って余裕を持たせる
    remaining = totp.STEP_SECONDS - time.time() % totp.STEP_SECONDS
    if remaining < 3:
        time.sleep(remaining + 0.5)
    return totp.code_at(secret, totp.current_step())


def wrong_code(secret):
    nearby = {totp.code_at(secret, totp.current_step() + offset) for offset in range(-2, 3)}
    return next(code for code in (f"{n:06d}" for n in range(1_000_000)) if code not in nearby)


def user_login(origin, password):
    client = httpx.Client(base_url=origin, verify=False, headers={"Origin": origin}, timeout=30)
    response = client.post("/api/login", json={"username": USER, "password": password})
    return client, response.status_code


def dialog(page):
    return page.locator("#form-dialog")


def submit(page, label):
    dialog(page).get_by_role("button", name=label, exact=True).click()


def open_row_action(page, kind, name, label):
    page.locator(f'tr[data-{kind}="{name}"]').get_by_role("button", name=label, exact=True).click()
    expect(dialog(page)).to_be_visible()


def test_user_port_serves_admin_pages_only_with_same_origin(deployed, origin):
    mode, _ = deployed
    response = httpx.get(f"{origin}/admin/", verify=False, timeout=30)
    if mode == "same-origin":
        assert response.status_code == 200
    else:
        # separate-listener では、利用者用のポートに管理者用の画面を置かない
        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}


def test_admin_gui_flow(browser, deployed, admin_secret, origin, internal_words):
    mode, admin_origin = deployed
    captured, errors = [], []
    context = browser.new_context(ignore_https_errors=True, viewport={"width": 1280, "height": 800})
    page = context.new_page()

    def on_response(response):
        if response.url.startswith(admin_origin):
            try:
                captured.append(f"{response.url}\n{response.all_headers()}\n{response.text()}")
            except PlaywrightError:
                pass

    page.on("response", on_response)
    # わざと起こす 401 と 400 は、ブラウザが「Failed to load resource」として記録する。それ以外のエラーを拾う
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" and not m.text.startswith(
        "Failed to load resource: the server responded with a status of 4") else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    user_clients = []
    try:
        page.goto(f"{admin_origin}/admin/")
        expect(page.locator("#login")).to_be_visible()

        # 確認コードが違えば、どれが違うかを示さずに拒否する
        page.locator("#username").fill(ADMIN)
        page.locator("#password").fill(ADMIN_PASSWORD)
        page.locator("#code").fill(wrong_code(admin_secret))
        page.get_by_role("button", name="ログイン").click()
        expect(page.locator("#login-error")).to_contain_text("いずれかが違います")
        expect(page.locator("#tenants")).to_be_hidden()

        # TOTP を含めてログインする
        page.locator("#password").fill(ADMIN_PASSWORD)
        page.locator("#code").fill(current_code(admin_secret))
        page.get_by_role("button", name="ログイン").click()
        expect(page.locator("#tenants")).to_be_visible()
        expect(page.locator("#who")).to_have_text(ADMIN)

        # テナントを追加し（新しいテナントはモード 1）、モードを 2 に上げる。PVE のトークンの権限の確認を通る
        page.get_by_role("button", name="テナントを追加").click()
        dialog(page).get_by_label("テナント名").fill(TENANT)
        submit(page, "追加")
        row = page.locator(f'tr[data-tenant="{TENANT}"]')
        expect(row).to_be_visible()
        expect(row.locator("td").nth(1)).to_have_text("1")

        open_row_action(page, "tenant", TENANT, "モード")
        dialog(page).get_by_label("モード").select_option("2")
        submit(page, "変更")
        expect(dialog(page)).to_be_hidden()
        expect(row.locator("td").nth(1)).to_have_text("2")
        expect(page.locator("#message")).to_contain_text("完了しました")

        # 承認されていないモードは、CLI と同じ理由で拒否する
        open_row_action(page, "tenant", TENANT, "モード")
        page.evaluate("""() => {
            const select = document.querySelector('#form-dialog select[name="mode"]');
            const option = document.createElement("option");
            option.value = "9";
            option.textContent = "9";
            select.append(option);
            select.value = "9";
        }""")
        submit(page, "変更")
        expect(page.locator("#form-error")).to_contain_text("承認されていません")
        dialog(page).get_by_role("button", name="キャンセル").click()
        expect(row.locator("td").nth(1)).to_have_text("2")

        # 利用者を追加し、その利用者が利用者用の画面でログインできる
        page.get_by_role("button", name="利用者を追加").click()
        dialog(page).get_by_label("利用者名").fill(USER)
        dialog(page).get_by_label("テナント").select_option(TENANT)
        dialog(page).get_by_label("パスワード（12 文字以上）").fill(PASSWORD)
        submit(page, "追加")
        user_row = page.locator(f'tr[data-user="{USER}"]')
        expect(user_row).to_be_visible()
        expect(user_row.locator("td").nth(1)).to_have_text(TENANT)
        expect(user_row.locator("td").nth(2)).to_have_text("step1-operator")
        old_session, status = user_login(origin, PASSWORD)
        user_clients.append(old_session)
        assert status == 200
        assert old_session.get("/api/vms").status_code == 200

        # 短いパスワードは、CLI と同じ検証で拒否する
        open_row_action(page, "user", USER, "パスワード")
        field = dialog(page).get_by_label("パスワード（12 文字以上）")
        field.fill("short")
        field.evaluate("element => element.removeAttribute('minlength')")
        submit(page, "再設定")
        expect(page.locator("#form-error")).to_contain_text("12")
        dialog(page).get_by_role("button", name="キャンセル").click()

        # パスワードを再設定すると、古いパスワードとセッションは使えなくなる
        open_row_action(page, "user", USER, "パスワード")
        dialog(page).get_by_label("パスワード（12 文字以上）").fill(NEW_PASSWORD)
        submit(page, "再設定")
        expect(dialog(page)).to_be_hidden()
        expect(page.locator("#message")).to_contain_text("完了しました")
        assert old_session.get("/api/vms").status_code == 401
        client, status = user_login(origin, PASSWORD)
        user_clients.append(client)
        assert status == 401
        client, status = user_login(origin, NEW_PASSWORD)
        user_clients.append(client)
        assert status == 200

        # 削除は、名前の入力し直しが一致したときだけ行う
        open_row_action(page, "user", USER, "削除")
        dialog(page).get_by_label("利用者名").fill(USER + "x")
        submit(page, "削除")
        expect(page.locator("#form-error")).to_contain_text("一致しません")
        expect(user_row).to_be_visible()
        dialog(page).get_by_label("利用者名").fill(USER)
        submit(page, "削除")
        expect(user_row).to_be_hidden()

        open_row_action(page, "tenant", TENANT, "削除")
        dialog(page).get_by_label("テナント名").fill(TENANT)
        submit(page, "削除")
        expect(row).to_be_hidden()

        # ログアウトすると、開き直してもログインの画面になる
        page.get_by_role("button", name="ログアウト").click()
        expect(page.locator("#login")).to_be_visible()
        page.reload()
        expect(page.locator("#login")).to_be_visible()
        expect(page.locator("#tenants")).to_be_hidden()
    finally:
        context.close()
        for client in user_clients:
            client.close()

    assert not errors, errors
    text = "\n".join(captured)
    assert text
    for word in internal_words:
        assert word not in text, "内部の値が応答に含まれています"
    for value in (admin_secret, ADMIN_PASSWORD, PASSWORD, NEW_PASSWORD, "password_hash", "totp_secret"):
        assert value not in text, "秘密の値が応答に含まれています"
