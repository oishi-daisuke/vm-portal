"""choose_portal_host.py: ポータルの VM の置き場所とブリッジを決める規則。実際の作成は検証環境で確かめる。"""
import json
import subprocess
import sys

import pytest

from vm_portal.config import REPO_ROOT

SCRIPT = (REPO_ROOT / "scripts" / "create_portal_vm.sh").read_text(encoding="utf-8")
CHOOSE = REPO_ROOT / "scripts" / "choose_portal_host.py"


def choose(kind, items, wanted="", disk=""):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(CHOOSE), kind, wanted, disk],
        input=json.dumps(items), capture_output=True, text=True, encoding="utf-8",
    )
    picked = result.stdout.split()[0] if result.returncode == 0 else None
    return picked, result.stderr


def storage(name, shared, active=1, kind="dir"):
    return {"storage": name, "shared": shared, "active": active, "type": kind}


def bridge(name, gateway=None):
    item = {"iface": name, "type": "bridge", "active": 1}
    if gateway:
        item["gateway"] = gateway
    return item


@pytest.mark.parametrize("items,expected", [
    # 共有が 1 つならローカルより優先する
    ([storage("local-lvm", 0), storage("shared-a", 1)], "shared-a"),
    # ローカルしかなく 1 つなら使う
    ([storage("local-lvm", 0)], "local-lvm"),
    # 止まっているストレージは数えない
    ([storage("local-lvm", 0), storage("shared-a", 1, active=0)], "local-lvm"),
])
def test_disk_storage_is_chosen(items, expected):
    assert choose("disk", items)[0] == expected


@pytest.mark.parametrize("items", [
    [storage("shared-a", 1), storage("shared-b", 1), storage("local-lvm", 0)],
    [storage("local-lvm", 0), storage("local-zfs", 0)],
    [],
])
def test_disk_storage_is_not_guessed(items):
    picked, message = choose("disk", items)
    assert picked is None
    assert "PORTAL_HOST_DISK_STORAGE" in message
    for item in items:
        if item["shared"] or not any(i["shared"] for i in items):
            assert item["storage"] in message


def test_specified_storage_must_exist_on_node():
    items = [storage("local-lvm", 0), storage("shared-a", 1)]
    assert choose("disk", items, wanted="local-lvm")[0] == "local-lvm"
    picked, message = choose("disk", items, wanted="missing")
    assert picked is None
    assert "local-lvm" in message and "shared-a" in message


def test_iso_storage_follows_disk_storage():
    items = [storage("local", 0), storage("shared-a", 1)]
    assert choose("iso", items, disk="shared-a")[0] == "shared-a"
    assert choose("iso", items, disk="local-lvm")[0] == "shared-a"
    assert choose("iso", [storage("local", 0)], disk="local-lvm")[0] == "local"


def test_bridge_prefers_default_route_and_stops_otherwise():
    assert choose("bridge", [bridge("vmbr0")])[0] == "vmbr0"
    assert choose("bridge", [bridge("vmbr0"), bridge("vmbr1", "gw")])[0] == "vmbr1"
    picked, message = choose("bridge", [bridge("vmbr0"), bridge("vmbr1")])
    assert picked is None
    assert "PORTAL_HOST_BRIDGE" in message


def test_env_example_leaves_portal_host_settings_empty():
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    for key in ("PORTAL_HOST_DISK_STORAGE", "PORTAL_HOST_ISO_STORAGE", "PORTAL_HOST_BRIDGE", "PORTAL_HOST_VLAN"):
        assert f"{key}=" in example


def test_create_script_sends_the_rules_to_the_node():
    assert "base64 -w0 scripts/choose_portal_host.py" in SCRIPT


def test_no_fixed_storage_or_bridge():
    assert "/mnt/pve" not in SCRIPT
    assert "bridge=vmbr0" not in SCRIPT
    assert "nfs:" not in SCRIPT
