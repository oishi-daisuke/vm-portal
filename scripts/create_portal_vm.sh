#!/usr/bin/env bash
# ポータル用の VM を検証環境に作り、IP アドレスを表示する。接続先は .env から読む。
set -euo pipefail
cd "$(dirname "$0")/.."

value() { grep -m1 "^$1=" .env | cut -d= -f2- | tr -d '\r'; }

KEY=$(value PVE_SSH_KEY)
KEY=${KEY/#\~/$HOME}
PVE=$(value PVE_SSH_TARGET)
VMID=$(value PORTAL_VMID)
MIN=$(value TEST_VMID_MIN)
MAX=$(value TEST_VMID_MAX)
PUB=$(cat "$KEY.pub")

if [ -z "$VMID" ] || { [ "$VMID" -ge "$MIN" ] && [ "$VMID" -le "$MAX" ]; }; then
  echo "PORTAL_VMID はテスト用の範囲の外で指定してください" >&2
  exit 1
fi

ssh -i "$KEY" -o BatchMode=yes "$PVE" "VMID='$VMID' PUB='$PUB' bash -s" <<'REMOTE'
set -euo pipefail
if qm status "$VMID" >/dev/null 2>&1; then
  echo "VM $VMID はすでに存在します" >&2
  exit 1
fi
WORK=$(mktemp -d /var/tmp/vm-portal-app.XXXXXX)
trap 'rm -rf "$WORK"' EXIT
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
SEED="vm-portal-app-seed-$VMID.iso"
cp seed.iso "/mnt/pve/nfs/template/iso/$SEED"
qm create "$VMID" --name vm-portal-app --description "vm-portal application. Do not delete from tests." \
  --tags vm-portal-infra --ostype l26 --cores 2 --memory 2048 --agent 1 --onboot 1 \
  --scsihw virtio-scsi-single --net0 virtio,bridge=vmbr0 --ide3 "nfs:iso/$SEED,media=cdrom" --serial0 socket >/dev/null
qm set "$VMID" --scsi0 "nfs:0,import-from=$WORK/$IMAGE,format=qcow2,iothread=1" >/dev/null 2>&1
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
rm -f "/mnt/pve/nfs/template/iso/$SEED"
REMOTE
