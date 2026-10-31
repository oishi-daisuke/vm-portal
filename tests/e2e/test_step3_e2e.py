"""スナップショット、バックアップ、HA、アフィニティを、実際のブラウザと実 PVE で確認する。"""
import json
import time

import pytest
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import destroy_test_vm, free_test_vmids, ssh, used_vmids

pytestmark = pytest.mark.e2e

TENANT = "e2e-step3"
USER = "e2e-manager"
ISO_FILE = "vm-portal-e2e3.iso"
ISO_ID = "e2e3-iso"
NETWORK_ID = "e2e3-lan"
TASK_MS = 180_000


def attempt(call):
    try:
        call()
    except RuntimeError:
        pass  # 登録の前に失敗した項目は、片付ける対象がない


@pytest.fixture(scope="module")
def step3(env):
    portal = env["PORTAL_SSH_TARGET"]
    pve = env["PVE_SSH_TARGET"]
    storage = env["PORTAL_VM_STORAGE"]
    free = free_test_vmids(env)
    first, second = free[0], free[1]

    def admin(command, stdin=None):
        return ssh(env, portal, f"sudo vm-portal-admin {command}", stdin=stdin)

    ssh(env, pve, f"genisoimage -quiet -o /mnt/pve/{storage}/template/iso/{ISO_FILE} -V e2e3 /etc/hostname")
    admin(f"tenant-add {TENANT}")
    admin(f"user-add {USER} --tenant {TENANT} --role step3-manager --password-stdin", stdin=PASSWORD + "\n")
    admin(f"tenant-range {TENANT} {first} {second}")
    admin(f"tenant-quota {TENANT} --vms 2 --memory-mb 512 --disk-gb 2")
    admin(f"iso-add {ISO_ID} --name 'E2E ISO' --volid {storage}:iso/{ISO_FILE}")
    admin(f"network-add {NETWORK_ID} --name 'E2E LAN' --bridge vmbr0")
    admin(f"network-allow {NETWORK_ID} --tenant {TENANT}")
    yield {"first": first, "second": second, "admin": admin}
    # テストが途中で失敗しても、後のテストのために片付ける
    rules = json.loads(ssh(env, pve, "pvesh get /cluster/ha/rules --output-format json"))
    for rule in rules:
        if {f"vm:{first}", f"vm:{second}"} & set(rule.get("resources", "").split(",")):
            ssh(env, pve, f"pvesh delete /cluster/ha/rules/{rule['rule']}")
    for vmid in (first, second):
        attempt(lambda: admin(f"vm-rule-clear {vmid}"))
        attempt(lambda: admin(f"backup-purge {vmid}"))
        if vmid in used_vmids(env):
            destroy_test_vm(env, vmid)
        attempt(lambda: admin(f"vm-operation-clear {vmid}"))
        attempt(lambda: admin(f"vm-unassign {vmid}"))
        for line in ssh(env, pve, f"pvesm list {storage} --content backup --vmid {vmid} | tail -n +2").splitlines():
            ssh(env, pve, f"pvesm free {line.split()[0]}")
    for command in (
        f"user-delete {USER}", f"network-deny {NETWORK_ID} --tenant {TENANT}", f"network-delete {NETWORK_ID}",
        f"iso-delete {ISO_ID}", f"tenant-delete {TENANT}",
    ):
        attempt(lambda: admin(command))
    ssh(env, pve, f"rm -f /mnt/pve/{storage}/template/iso/{ISO_FILE}")


def create_vm(page, origin, vmid, name):
    response = page.request.post(f"{origin}/api/vms", headers={"Origin": origin}, data={
        "vmid": vmid, "name": name, "iso_id": ISO_ID, "disks": [{"size_gb": 1}], "memory_mb": 256, "network_id": NETWORK_ID,
    })
    assert response.status == 202, response.text()


def vm_row(page, vmid):
    return page.locator(f'tr[data-vmid="{vmid}"]')


def wait_status(page, vmid, label, seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        page.locator("#refresh").click()
        page.wait_for_timeout(1500)
        cell = vm_row(page, vmid).locator("td").nth(2)
        if cell.count() and cell.inner_text() == label:
            return
    pytest.fail(f"{vmid} が {label} になりません")


def open_protection(page, vmid):
    vm_row(page, vmid).get_by_role("button", name="保護").click()
    expect(page.locator("#protect-dialog")).to_be_visible()


def close_protection(page):
    page.locator("#protect-close").click()
    expect(page.locator("#protect-dialog")).to_be_hidden()


def test_step3_lifecycle(page, origin, step3, internal_words, env):
    first, second = step3["first"], step3["second"]
    admin = step3["admin"]
    storage = env["PORTAL_VM_STORAGE"]
    pve = env["PVE_SSH_TARGET"]
    captured = []
    errors = []
    page.on("console", lambda m: errors.append(f"{m.text} {m.location.get('url')}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("response", lambda r: captured.append(f"{r.url}\n{r.text()}") if "/api/" in r.url else None)
    # 危険な操作の確認は、すべて同意する
    page.on("dialog", lambda dialog: dialog.accept())

    page.goto(origin)
    page.get_by_label("ユーザー名").fill(USER)
    page.get_by_label("パスワード").fill(PASSWORD)
    page.get_by_role("button", name="ログイン").click()
    expect(page.locator("#vms")).to_be_visible()

    # モード 2 まではステップ3の入口がなく、API も拒否する
    admin(f"tenant-mode 2 --tenant {TENANT}")
    create_vm(page, origin, first, "e2e-first")
    create_vm(page, origin, second, "e2e-second")
    wait_status(page, first, "停止")
    wait_status(page, second, "停止")
    expect(vm_row(page, first).get_by_role("button", name="保護")).to_have_count(0)
    expect(page.locator("#affinity")).to_be_hidden()
    assert page.request.get(f"{origin}/api/vms/{first}/snapshots").status == 403

    # モード 3 に切り替えると、再ログインなしで使えるようになる
    admin(f"tenant-mode 3 --tenant {TENANT}")
    page.reload()
    expect(page.locator("#affinity")).to_be_visible()

    # スナップショット
    open_protection(page, first)
    page.locator("#snapshot-name").fill("更新の前")
    page.get_by_role("button", name="スナップショットを作成").click()
    snapshot = page.locator("#snapshot-rows tr").first
    expect(snapshot).to_contain_text("更新の前")
    expect(snapshot).to_contain_text("完了", timeout=TASK_MS)
    expect(page.locator("#snapshot-usage")).to_have_text("1 / 5 個")
    snapshot.get_by_role("button", name="ロールバック").click()
    expect(page.locator("#protect-notice")).to_contain_text("ロールバックを受け付けました")
    expect(page.locator("#protect-busy")).to_be_hidden(timeout=TASK_MS)
    expect(snapshot.get_by_role("button", name="ロールバック")).to_be_enabled()

    # バックアップとリストア。リストアでスナップショットが消える
    page.get_by_role("button", name="バックアップを取得").click()
    backup = page.locator("#backup-rows tr").first
    expect(backup).to_contain_text("完了", timeout=TASK_MS)
    expect(page.locator("#backup-usage")).to_contain_text("1 / 3 個")
    expect(page.locator("#backup-usage")).to_contain_text("/ 2.0 GB")
    backup.get_by_role("button", name="リストア").click()
    expect(page.locator("#protect-notice")).to_contain_text("リストアを受け付けました")
    # リストアの間も、VM は一覧から消えない
    assert page.request.get(f"{origin}/api/vms/{first}/backups").json()["busy"] is True
    assert [vm["status"] for vm in page.request.get(f"{origin}/api/vms").json() if vm["vmid"] == first] == ["restoring"]
    expect(page.locator("#protect-busy")).to_be_hidden(timeout=TASK_MS)
    expect(page.locator("#protect-error")).to_be_hidden()
    expect(page.locator("#snapshot-rows tr")).to_have_count(0)

    # HA。有効にしても停止中の VM は起動しない
    expect(page.locator("#ha-state")).to_have_text("HA: 無効")
    page.get_by_role("button", name="HA を有効にする").click()
    expect(page.locator("#ha-state")).to_have_text("HA: 有効")
    close_protection(page)
    page.wait_for_timeout(10_000)
    page.locator("#refresh").click()
    expect(vm_row(page, first).locator("td").nth(2)).to_have_text("停止")
    open_protection(page, second)
    page.get_by_role("button", name="HA を有効にする").click()
    expect(page.locator("#ha-state")).to_have_text("HA: 有効")
    close_protection(page)

    # ルールの作成。PVE に resource-affinity で作られる
    page.get_by_role("button", name="ルールを作成").click()
    page.locator("#rule-vms input").nth(0).check()
    page.locator("#rule-vms input").nth(1).check()
    page.locator("#rule-submit").click()
    rule = page.locator("#rule-rows tr").first
    expect(rule).to_contain_text("別の場所に分ける")
    expect(rule).to_contain_text("e2e-first")
    rules = json.loads(ssh(env, pve, "pvesh get /cluster/ha/rules --output-format json"))
    mine = [r for r in rules if set(r["resources"].split(",")) == {f"vm:{first}", f"vm:{second}"}]
    assert len(mine) == 1
    assert (mine[0]["type"], mine[0]["affinity"]) == ("resource-affinity", "negative")

    # ルールに含まれる VM の HA は無効にできない
    open_protection(page, first)
    page.get_by_role("button", name="HA を無効にする").click()
    expect(page.locator("#protect-error")).to_contain_text("先にルールから外してください")
    close_protection(page)

    # HA 有効な VM の電源操作
    vm_row(page, first).get_by_role("button", name="起動", exact=True).click()
    wait_status(page, first, "稼働中")
    vm_row(page, first).get_by_role("button", name="強制停止").click()
    wait_status(page, first, "停止")

    # バックアップのある VM の削除は、2 回の確認のあとでバックアップも消す。残り 1 台のルールも消える
    vm_row(page, first).get_by_role("button", name="削除").click()
    expect(page.locator("#message")).to_contain_text("削除を受け付けました")
    expect(vm_row(page, first)).to_have_count(0, timeout=TASK_MS)
    assert ssh(env, pve, f"pvesm list {storage} --content backup --vmid {first} | tail -n +2") == ""
    assert first not in used_vmids(env)
    page.locator("#refresh").click()
    expect(page.locator("#rule-rows tr")).to_have_count(0)
    rules = json.loads(ssh(env, pve, "pvesh get /cluster/ha/rules --output-format json"))
    assert not [r for r in rules if f"vm:{second}" in r["resources"].split(",")]

    # HA を無効にして、残りの VM も削除する
    open_protection(page, second)
    page.get_by_role("button", name="HA を無効にする").click()
    expect(page.locator("#ha-state")).to_have_text("HA: 無効")
    close_protection(page)
    vm_row(page, second).get_by_role("button", name="削除").click()
    expect(vm_row(page, second)).to_have_count(0, timeout=TASK_MS)
    assert not [
        item for item in json.loads(ssh(env, pve, "pvesh get /cluster/ha/resources --output-format json"))
        if item["sid"] in (f"vm:{first}", f"vm:{second}")
    ]

    # 応答に内部情報がない
    for word in internal_words:
        for text in captured:
            assert word not in text, word
    unexpected = [
        error for error in errors
        # favicon はブラウザが自動で要求する
        if "/favicon.ico" not in error and not any(f"status of {code}" in error for code in (401, 403, 409))
    ]
    assert unexpected == [], unexpected
    admin(f"tenant-mode 1 --tenant {TENANT}")
