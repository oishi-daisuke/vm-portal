"""モードの切り替えと VM の作成、削除を、実際のブラウザと実 PVE で確認する。"""
import time

import pytest
from playwright.sync_api import expect

from tests.live import E2E_PASSWORD as PASSWORD
from tests.live import destroy_test_vm, free_test_vmids, ssh, used_vmids

pytestmark = pytest.mark.e2e

TENANT = "e2e-step2"
USER = "e2e-creator"
ISO_FILE = "vm-portal-e2e.iso"


@pytest.fixture(scope="module")
def step2(env):
    portal = env["PORTAL_SSH_TARGET"]
    pve = env["PVE_SSH_TARGET"]
    storage = env["PORTAL_VM_STORAGE"]
    free = free_test_vmids(env)
    first, last = free[0], free[3]
    other_vmid = free[-1]

    def admin(command, stdin=None):
        return ssh(env, portal, f"sudo vm-portal-admin {command}", stdin=stdin)

    ssh(env, pve, f"genisoimage -quiet -o /mnt/pve/{storage}/template/iso/{ISO_FILE} -V e2e /etc/hostname")
    admin(f"tenant-add {TENANT}")
    admin(f"user-add {USER} --tenant {TENANT} --role step3-manager --password-stdin", stdin=PASSWORD + "\n")
    admin(f"tenant-range {TENANT} {first} {last}")
    admin(f"tenant-quota {TENANT} --vms 1 --memory-mb 512 --disk-gb 2")
    admin(f"iso-add e2e-iso --name 'E2E ISO' --volid {storage}:iso/{ISO_FILE}")
    admin("network-add e2e-lan --name 'E2E LAN' --bridge vmbr0")
    admin(f"network-allow e2e-lan --tenant {TENANT}")
    yield {"first": first, "second": first + 1, "last": last, "outside": other_vmid, "admin": admin}
    # テストが途中で失敗しても、後のテストのために片付ける
    for vmid in range(first, last + 1):
        if vmid in used_vmids(env):
            destroy_test_vm(env, vmid)
        attempt(lambda: admin(f"vm-unassign {vmid}"))
    for command in (
        f"user-delete {USER}", f"network-deny e2e-lan --tenant {TENANT}", "network-delete e2e-lan",
        "iso-delete e2e-iso", f"tenant-delete {TENANT}",
    ):
        attempt(lambda: admin(command))
    ssh(env, pve, f"rm -f /mnt/pve/{storage}/template/iso/{ISO_FILE}")


def attempt(call):
    try:
        call()
    except RuntimeError:
        pass  # 登録の前に失敗した項目は、片付ける対象がない


def sign_in(page, origin):
    page.goto(origin)
    page.get_by_label("ユーザー名").fill(USER)
    page.get_by_label("パスワード").fill(PASSWORD)
    page.get_by_role("button", name="ログイン").click()
    expect(page.locator("#vms")).to_be_visible()


def fill_create(page, vmid, name="e2e-created", disks="2", memory="512"):
    page.get_by_role("button", name="仮想マシンを作成").click()
    page.locator("#vm-id").fill(str(vmid))
    page.locator("#vm-name").fill(name)
    page.locator("#vm-disks").fill(disks)
    page.locator("#vm-memory").fill(memory)
    page.locator("#create-submit").click()


def status_cell(page, vmid):
    return page.locator(f'tr[data-vmid="{vmid}"] td').nth(2)


def test_mode_switch_and_vm_lifecycle(page, origin, step2, internal_words, env):
    first, second = step2["first"], step2["second"]
    admin = step2["admin"]
    captured = []
    errors = []
    page.on("console", lambda m: errors.append(f"{m.text} {m.location.get('url')}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("response", lambda r: captured.append(f"{r.url}\n{r.text()}") if "/api/" in r.url else None)

    # モード 1: 作成の入口がなく、API も拒否する
    sign_in(page, origin)
    expect(page.get_by_role("button", name="仮想マシンを作成")).to_be_hidden()
    expect(page.locator("#limits")).to_be_hidden()

    # モード 2 に切り替えると、再ログインなしで使えるようになる
    admin(f"tenant-mode 2 --tenant {TENANT}")
    page.reload()
    expect(page.get_by_role("button", name="仮想マシンを作成")).to_be_visible()

    # 自テナントの範囲と上限が一覧に表示される
    limits = page.locator("#limits")
    expect(limits).to_contain_text(f"{first}〜{step2['last']}")
    expect(limits).to_contain_text("0 / 1 台")
    expect(limits).to_contain_text("0 / 512 MB")
    expect(limits).to_contain_text("0 / 2 GB")

    # 範囲外の VM ID は拒否される
    fill_create(page, step2["outside"])
    expect(page.locator("#create-error")).to_contain_text(f"利用できる範囲は {first}〜{step2['last']} です")
    page.locator("#create-cancel").click()

    # クォータを超えると、どの上限かを示して拒否される
    fill_create(page, first, memory="768")
    expect(page.locator("#create-error")).to_have_text("メモリの上限を超えます（上限 512 MB、使用中 0 MB、今回の指定 768 MB）。")
    page.locator("#create-cancel").click()
    fill_create(page, first, disks="3")
    expect(page.locator("#create-error")).to_have_text("ディスクの上限を超えます（上限 2 GB、使用中 0 GB、今回の指定 3 GB）。")
    page.locator("#create-cancel").click()

    # 作成
    fill_create(page, first)
    expect(page.locator("#message")).to_contain_text("作成を受け付けました")
    expect(status_cell(page, first)).to_have_text("停止", timeout=120_000)
    expect(page.locator(f'tr[data-vmid="{first}"] td').nth(1)).to_have_text("e2e-created")
    expect(limits).to_contain_text("1 / 1 台")
    expect(limits).to_contain_text("512 / 512 MB")
    expect(limits).to_contain_text("2 / 2 GB")

    # PVE に固定値で作られている
    config = ssh(env, env["PVE_SSH_TARGET"], f"pvesh get /cluster/resources --type vm --output-format json | python3 -c \"import json,sys; print([v['node'] for v in json.load(sys.stdin) if v['vmid']=={first}][0])\"").strip()
    assert config in env["PORTAL_VM_NODES"].split(",")

    # 台数のクォータで 2 台目を拒否する
    fill_create(page, second, name="e2e-second", disks="1", memory="256")
    expect(page.locator("#create-error")).to_contain_text("VM 数の上限に達しています（上限 1 台、使用中 1 台）。")
    page.locator("#create-cancel").click()

    # 起動してコンソールを開ける。稼働中は削除できない
    row = page.locator(f'tr[data-vmid="{first}"]')
    row.get_by_role("button", name="起動", exact=True).click()
    assert _refresh_until(page, first, "稼働中")
    expect(row.get_by_role("button", name="削除")).to_be_disabled()
    with page.context.expect_page() as popup_info:
        row.get_by_role("button", name="コンソール").click()
    console = popup_info.value
    console.wait_for_load_state()
    expect(console.locator("#console-status")).to_have_text("接続しました", timeout=30_000)
    console.close()

    # モード 1 に下げると、作成と削除だけが消え、VM はコンソールと電源で使い続けられる
    admin(f"tenant-mode 1 --tenant {TENANT}")
    page.reload()
    expect(page.get_by_role("button", name="仮想マシンを作成")).to_be_hidden()
    row = page.locator(f'tr[data-vmid="{first}"]')
    expect(row).to_be_visible()
    expect(row.get_by_role("button", name="削除")).to_have_count(0)
    expect(row.get_by_role("button", name="コンソール")).to_be_visible()
    denied = page.request.delete(f"{origin}/api/vms/{first}", headers={"Origin": origin})
    assert denied.status == 403

    # モード 2 に戻して停止し、削除する
    admin(f"tenant-mode 2 --tenant {TENANT}")
    page.reload()
    row = page.locator(f'tr[data-vmid="{first}"]')
    page.once("dialog", lambda dialog: dialog.accept())
    row.get_by_role("button", name="強制停止").click()
    assert _refresh_until(page, first, "停止")
    page.once("dialog", lambda dialog: dialog.accept())
    row.get_by_role("button", name="削除").click()
    expect(page.locator("#message")).to_contain_text("削除を受け付けました")
    expect(page.locator(f'tr[data-vmid="{first}"]')).to_have_count(0, timeout=120_000)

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

    # 片付けたあとも PVE にディスクが残らない
    storage = env["PORTAL_VM_STORAGE"]
    assert ssh(env, env["PVE_SSH_TARGET"], f"ls /mnt/pve/{storage}/images/{first} 2>/dev/null | wc -l").strip() == "0"
    admin(f"tenant-mode 1 --tenant {TENANT}")


def _refresh_until(page, vmid, label, seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        page.get_by_role("button", name="更新").click()
        page.wait_for_timeout(1000)
        if status_cell(page, vmid).inner_text() == label:
            return True
    return False
