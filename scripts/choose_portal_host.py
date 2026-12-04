"""ポータルの VM のディスクと seed ISO のストレージ、ブリッジを、ノードの設定から 1 つに決める。

create_portal_vm.sh が PVE のノードへ送って動かす。標準ライブラリだけを使う。
使い方: pvesh get ... --output-format json | python3 choose_portal_host.py 種類 指定 ディスク
  種類: disk、iso、bridge。指定: .env の値（空なら自動）。ディスク: iso のときに決まったディスクのストレージ
決まれば「名前 型 共有(0/1)」を 1 行出して 0 で終わる。決まらなければ、理由と候補を標準エラーに出して 1 で終わる。
推測はしない。
"""
import json
import sys

kind, wanted, disk = sys.argv[1], sys.argv[2], sys.argv[3]
items = json.load(sys.stdin)
if kind == "bridge":
    names = {i["iface"]: i for i in items if i.get("active")}
    label, key = "ブリッジ", "PORTAL_HOST_BRIDGE"
else:
    names = {i["storage"]: i for i in items if i.get("active")}
    label = "ディスクのストレージ" if kind == "disk" else "seed ISO のストレージ"
    key = "PORTAL_HOST_DISK_STORAGE" if kind == "disk" else "PORTAL_HOST_ISO_STORAGE"


def describe(name):
    item = names[name]
    if kind == "bridge":
        note = "、既定の経路" if item.get("gateway") else ""
    else:
        note = "、共有" if item.get("shared") else "、ローカル"
    return name + "（" + item.get("type", "") + note + "）"


def pick(name, reason=""):
    item = names[name]
    if reason:
        print(f"{label}: {name}（{reason}）", file=sys.stderr)
    print(name, item.get("type", ""), item.get("shared", 0))
    sys.exit(0)


def stop(message, candidates):
    print(f"{label}を決められません: {message}", file=sys.stderr)
    for name in sorted(candidates):
        print(f"  候補: {describe(name)}", file=sys.stderr)
    print(f".env の {key} に指定してください", file=sys.stderr)
    sys.exit(1)


if wanted:
    if wanted in names:
        pick(wanted)
    stop(f"{wanted} はこのノードで使えません", names)
if not names:
    stop("候補がありません", names)
if kind == "bridge":
    if len(names) == 1:
        pick(next(iter(names)), "ただ 1 つのブリッジ")
    routed = [n for n in names if names[n].get("gateway")]
    if len(routed) == 1:
        pick(routed[0], "ノードの既定の経路があるブリッジ")
    stop("複数あります", names)
if kind == "iso" and disk in names:
    pick(disk, "ディスクと同じ")
shared = [n for n in names if names[n].get("shared")]
if len(shared) == 1:
    pick(shared[0], "ただ 1 つの共有ストレージ")
if shared:
    stop("共有ストレージが複数あります", shared)
if len(names) == 1:
    pick(next(iter(names)), "ただ 1 つのストレージ")
stop("複数あります", names)
