#!/usr/bin/env bash
# ポータル用の VM を作り、IP アドレスを表示する。接続先は .env から読む。
# ディスクと seed ISO のストレージ、ブリッジは、.env で指定がなければ接続先のノードから決める。
# 1 つに決まらなければ、候補を表示して止まる（推測しない）。
# 作業端末では Git Bash と SSH だけを使い、判定はノードの python3 で行う。
set -euo pipefail
cd "$(dirname "$0")/.."

value() { grep -m1 "^$1=" .env | cut -d= -f2- | tr -d '\r' || true; }

KEY=$(value PVE_SSH_KEY)
KEY=${KEY/#\~/$HOME}
PVE=$(value PVE_SSH_TARGET)
VMID=$(value PORTAL_VMID)
MIN=$(value TEST_VMID_MIN)
MAX=$(value TEST_VMID_MAX)
DISK_STORAGE=$(value PORTAL_HOST_DISK_STORAGE)
ISO_STORAGE=$(value PORTAL_HOST_ISO_STORAGE)
BRIDGE=$(value PORTAL_HOST_BRIDGE)
VLAN=$(value PORTAL_HOST_VLAN)
PUB=$(cat "$KEY.pub")
CHOOSE=$(base64 -w0 scripts/choose_portal_host.py)

if ! [[ $VMID =~ ^[1-9][0-9]*$ ]] || { [ "$VMID" -ge "$MIN" ] && [ "$VMID" -le "$MAX" ]; }; then
  echo "PORTAL_VMID はテスト用の範囲の外で指定してください" >&2
  exit 1
fi
# リモートのシェルに渡すので、名前の形を先に確かめる
for name in PORTAL_HOST_DISK_STORAGE:"$DISK_STORAGE" PORTAL_HOST_ISO_STORAGE:"$ISO_STORAGE"; do
  if ! [[ ${name#*:} =~ ^([A-Za-z][A-Za-z0-9._-]*)?$ ]]; then
    echo "${name%%:*} の形式が正しくありません" >&2
    exit 1
  fi
done
if ! [[ $BRIDGE =~ ^([A-Za-z][A-Za-z0-9._-]*)?$ ]]; then
  echo "PORTAL_HOST_BRIDGE の形式が正しくありません" >&2
  exit 1
fi
if ! [[ $VLAN =~ ^([1-9][0-9]{0,3})?$ ]] || { [ -n "$VLAN" ] && [ "$VLAN" -gt 4094 ]; }; then
  echo "PORTAL_HOST_VLAN は 1 から 4094 の整数で指定してください" >&2
  exit 1
fi

ssh -i "$KEY" -o BatchMode=yes "$PVE" \
  "VMID='$VMID' PUB='$PUB' DISK_STORAGE='$DISK_STORAGE' ISO_STORAGE='$ISO_STORAGE' BRIDGE='$BRIDGE' VLAN='$VLAN' CHOOSE='$CHOOSE' bash -s" <<'REMOTE'
set -euo pipefail
if qm status "$VMID" >/dev/null 2>&1; then
  echo "VM $VMID はすでに存在します" >&2
  exit 1
fi
NODE=$(hostname)

# 置き場所とブリッジを決める規則は scripts/choose_portal_host.py にある（CHOOSE で受け取る）
choose() { python3 -c "$(printf '%s' "$CHOOSE" | base64 -d)" "$@"; }

read -r DISK_STORAGE DISK_TYPE DISK_SHARED < <(
  pvesh get "/nodes/$NODE/storage" --content images --enabled 1 --output-format json |
    choose disk "$DISK_STORAGE" "" || echo FAIL)
[ "$DISK_STORAGE" != FAIL ] || exit 1
read -r ISO_STORAGE _ _ < <(
  pvesh get "/nodes/$NODE/storage" --content iso --enabled 1 --output-format json |
    choose iso "$ISO_STORAGE" "$DISK_STORAGE" || echo FAIL)
[ "$ISO_STORAGE" != FAIL ] || exit 1
read -r BRIDGE _ _ < <(
  pvesh get "/nodes/$NODE/network" --type any_bridge --output-format json |
    choose bridge "$BRIDGE" "" || echo FAIL)
[ "$BRIDGE" != FAIL ] || exit 1
if [ "$DISK_SHARED" != 1 ]; then
  echo "警告: ディスクをローカルのストレージ $DISK_STORAGE に置きます。ポータルの VM のライブマイグレーションと HA は使えません" >&2
fi
echo "作成: VM $VMID、ディスク $DISK_STORAGE、seed ISO $ISO_STORAGE、ブリッジ $BRIDGE${VLAN:+、VLAN $VLAN}" >&2

WORK=$(mktemp -d /var/tmp/vm-portal-app.XXXXXX)
SEED_VOLUME="$ISO_STORAGE:iso/vm-portal-app-seed-$VMID.iso"
cleanup() {
  pvesm free "$SEED_VOLUME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
cd "$WORK"
BASE=https://cloud-images.ubuntu.com/releases/noble/release
IMAGE=ubuntu-24.04-server-cloudimg-amd64.img
curl -fsS -m 60 -o SHA256SUMS "$BASE/SHA256SUMS"
curl -fsS -m 500 -o "$IMAGE" "$BASE/$IMAGE"
grep " \*\?$IMAGE\$" SHA256SUMS | sha256sum -c - >/dev/null
cat > user-data <<EOF
#cloud-config
hostname: vm-portal-app
manage_etc_hosts: true
users:
  - name: ops
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: true
    ssh_authorized_keys:
      - $PUB
package_update: true
packages: [qemu-guest-agent, python3-venv, openssl, curl, nftables]
runcmd:
  - systemctl enable --now qemu-guest-agent
EOF
printf 'instance-id: vm-portal-app-1\nlocal-hostname: vm-portal-app\n' > meta-data
genisoimage -quiet -output seed.iso -volid cidata -joliet -rock user-data meta-data
# ISO を置けるストレージはファイル型なので、ボリュームのパスへ書けば足りる
SEED_PATH=$(pvesm path "$SEED_VOLUME")
mkdir -p "$(dirname "$SEED_PATH")"
cp seed.iso "$SEED_PATH"

# ファイル型のストレージは qcow2 にしてスナップショットを使えるようにする。ほかは既定の形式に任せる
case $DISK_TYPE in
  dir|nfs|cifs|glusterfs|cephfs) FORMAT=,format=qcow2 ;;
  *) FORMAT= ;;
esac
qm create "$VMID" --name vm-portal-app --description "vm-portal application. Do not delete from tests." \
  --tags vm-portal-infra --ostype l26 --cores 2 --memory 2048 --agent 1 --onboot 1 \
  --scsihw virtio-scsi-single --net0 "virtio,bridge=$BRIDGE${VLAN:+,tag=$VLAN}" \
  --ide3 "$SEED_VOLUME,media=cdrom" --serial0 socket >/dev/null
qm set "$VMID" --scsi0 "$DISK_STORAGE:0,import-from=$WORK/$IMAGE$FORMAT,iothread=1" >/dev/null
qm disk resize "$VMID" scsi0 10G >/dev/null
qm set "$VMID" --boot order=scsi0 >/dev/null
qm start "$VMID"
for _ in $(seq 1 60); do
  qm guest cmd "$VMID" ping >/dev/null 2>&1 && break
  sleep 10
done
qm guest cmd "$VMID" network-get-interfaces | python3 -c '
import json, sys
for nic in json.load(sys.stdin):
    if nic["name"] == "lo":
        continue
    for address in nic.get("ip-addresses", []):
        if address["ip-address-type"] == "ipv4":
            print("IP", address["ip-address"])
'
qm set "$VMID" --delete ide3 >/dev/null
qm reboot "$VMID"
REMOTE
