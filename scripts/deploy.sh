#!/usr/bin/env bash
# コミット済みの内容をポータルの VM へデプロイする。接続先は .env から読む。
# トークンなどの秘密情報は標準入力で渡し、コマンドの引数や出力に載せない。
set -euo pipefail
cd "$(dirname "$0")/.."

# 検証環境と別の配備先には、リポジトリの外の設定ファイルを PORTAL_DEPLOY_ENV で指定する
ENV_FILE=${PORTAL_DEPLOY_ENV:-.env}
value() { grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2- | tr -d '\r'; }

# portal.env は vm-portal-admin がシェルで読むので、空白を残さず、ポータルの検証の前に記号を落とす。
# ここで見るのは形だけで、ポートの範囲やアドレスの正しさは config.py の API_URL が見る
API_URLS=$(value PVE_API_URL | tr -d '[:space:]')
API_URL='https://([A-Za-z0-9][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?/?'
if ! grep -Eq "^$API_URL(,$API_URL)*\$" <<<"$API_URLS"; then
  echo "PVE_API_URL の形式が正しくありません" >&2
  exit 1
fi

# 時間の上限。空なら既定の値になる
limit_hours() {
  local hours
  hours=$(value "$1" || true)
  if ! [[ $hours =~ ^([1-9]|1[0-9]|2[0-4])?$ ]]; then
    echo "$1 は 1 から 24 の整数で指定してください" >&2
    exit 1
  fi
  printf '%s' "$hours"
}
SESSION_HOURS=$(limit_hours PORTAL_SESSION_HOURS)
CONSOLE_HOURS=$(limit_hours PORTAL_CONSOLE_HOURS)

# 管理者用の GUI の公開方法。空なら off（出さない）
ADMIN_GUI=$(value PORTAL_ADMIN_GUI || true)
ADMIN_GUI=${ADMIN_GUI:-off}
if ! [[ $ADMIN_GUI =~ ^(off|same-origin|separate-listener)$ ]]; then
  echo "PORTAL_ADMIN_GUI は off、same-origin、separate-listener のどれかにしてください" >&2
  exit 1
fi
# separate-listener のときだけ、待ち受けるアドレス、送信元、Origin を書く。
# ここで見るのは形だけで、アドレスとポートの正しさは config.py の parse_admin_gui が見る
ADMIN_LISTEN=
ADMIN_SOURCES=
ADMIN_ORIGIN=
if [ "$ADMIN_GUI" = separate-listener ]; then
  ADMIN_LISTEN=$(value PORTAL_ADMIN_LISTEN || true)
  ADMIN_SOURCES=$(value PORTAL_ADMIN_ALLOWED_SOURCES | tr -d '[:space:]' || true)
  ADMIN_ORIGIN=$(value PORTAL_ADMIN_ORIGIN || true)
  if ! [[ $ADMIN_LISTEN =~ ^([0-9.]+|\[[0-9A-Fa-f:.]+\]):[0-9]{4,5}$ ]]; then
    echo "PORTAL_ADMIN_GUI が separate-listener のときは、PORTAL_ADMIN_LISTEN を IP アドレス:ポートで指定してください" >&2
    exit 1
  fi
  if ! [[ $ADMIN_SOURCES =~ ^[0-9A-Fa-f:./]+(,[0-9A-Fa-f:./]+)*$ ]]; then
    echo "PORTAL_ADMIN_GUI が separate-listener のときは、PORTAL_ADMIN_ALLOWED_SOURCES を CIDR のカンマ区切りで指定してください" >&2
    exit 1
  fi
  if [ -n "$ADMIN_ORIGIN" ] && ! [[ $ADMIN_ORIGIN =~ ^https://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?/?$ ]]; then
    echo "PORTAL_ADMIN_ORIGIN は https://ホスト[:ポート] の形式にしてください" >&2
    exit 1
  fi
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "コミットしていない変更があります" >&2
  exit 1
fi

KEY=$(value PVE_SSH_KEY)
KEY=${KEY/#\~/$HOME}
PVE=$(value PVE_SSH_TARGET)
TARGET=$(value PORTAL_SSH_TARGET)
HOST=${TARGET#*@}
ORIGIN=$(value PORTAL_ORIGIN || true)
ORIGIN=${ORIGIN:-https://$HOST:8443}
if [ "$ADMIN_GUI" = separate-listener ]; then
  ADMIN_ORIGIN=${ADMIN_ORIGIN:-https://$HOST:${ADMIN_LISTEN##*:}}
fi
REVISION=$(git rev-parse --short HEAD)
SSH=(ssh -i "$KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new)

"${SSH[@]}" "$TARGET" "HOST='$HOST' bash -s" <<'REMOTE'
set -euo pipefail
timeout 400 cloud-init status --wait >/dev/null || true
command -v nft >/dev/null || sudo apt-get install -y -qq nftables >/dev/null
id vm-portal >/dev/null 2>&1 || sudo useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin vm-portal
sudo install -d -m 755 /opt/vm-portal /opt/vm-portal/releases
sudo install -d -m 750 -o root -g vm-portal /etc/vm-portal
sudo install -d -m 750 -o vm-portal -g vm-portal /var/lib/vm-portal
if ! sudo test -f /etc/vm-portal/tls.key; then
  sudo openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/CN=$HOST" -addext "subjectAltName=IP:$HOST" \
    -keyout /etc/vm-portal/tls.key -out /etc/vm-portal/tls.crt 2>/dev/null
  sudo chown root:vm-portal /etc/vm-portal/tls.key /etc/vm-portal/tls.crt
  sudo chmod 640 /etc/vm-portal/tls.key
fi
REMOTE

"${SSH[@]}" "$PVE" cat /etc/pve/pve-root-ca.pem \
  | "${SSH[@]}" "$TARGET" sudo install -m 644 /dev/stdin /etc/vm-portal/pve-root-ca.pem

{
  echo "PVE_API_URL=$API_URLS"
  echo "PVE_TOKEN_ID=$(value PVE_TOKEN_ID)"
  echo "PVE_TOKEN_SECRET=$(value PVE_TOKEN_SECRET)"
  echo "PVE_CA_FILE=/etc/vm-portal/pve-root-ca.pem"
  echo "PORTAL_VM_NODES=$(value PORTAL_VM_NODES)"
  echo "PORTAL_VM_STORAGE=$(value PORTAL_VM_STORAGE)"
  echo "PORTAL_BACKUP_STORAGE=$(value PORTAL_BACKUP_STORAGE)"
  echo "PVE_HA_TOKEN_ID=$(value PVE_HA_TOKEN_ID)"
  echo "PVE_HA_TOKEN_SECRET=$(value PVE_HA_TOKEN_SECRET)"
  echo "PORTAL_ORIGIN=$ORIGIN"
  # portal.env は vm-portal-admin がシェルで読むので、空白を残さない
  echo "PORTAL_TRUSTED_PROXIES=$(value PORTAL_TRUSTED_PROXIES | tr -d '[:space:]')"
  echo "PORTAL_SESSION_HOURS=$SESSION_HOURS"
  echo "PORTAL_CONSOLE_HOURS=$CONSOLE_HOURS"
  echo "PORTAL_ADMIN_GUI=$ADMIN_GUI"
  echo "PORTAL_ADMIN_LISTEN=$ADMIN_LISTEN"
  echo "PORTAL_ADMIN_ALLOWED_SOURCES=$ADMIN_SOURCES"
  echo "PORTAL_ADMIN_ORIGIN=$ADMIN_ORIGIN"
  echo "PORTAL_DB=/var/lib/vm-portal/portal.sqlite3"
  echo "PORTAL_TLS_CERT=/etc/vm-portal/tls.crt"
  echo "PORTAL_TLS_KEY=/etc/vm-portal/tls.key"
} | "${SSH[@]}" "$TARGET" sudo install -m 640 -o root -g vm-portal /dev/stdin /etc/vm-portal/portal.env

# Windows の改行変換が入らないよう、リポジトリの内容をそのまま送る
git -c core.autocrlf=false archive --format=tar HEAD src docs/permission-matrix.yaml requirements.lock deploy \
  | "${SSH[@]}" "$TARGET" "sudo rm -rf /opt/vm-portal/releases/$REVISION && sudo install -d /opt/vm-portal/releases/$REVISION && sudo tar -x -C /opt/vm-portal/releases/$REVISION"

"${SSH[@]}" "$TARGET" "REVISION='$REVISION' ADMIN_PORT='${ADMIN_LISTEN##*:}' bash -s" <<'REMOTE'
set -euo pipefail
RELEASE="/opt/vm-portal/releases/$REVISION"
sudo test -x /opt/vm-portal/venv/bin/python || sudo python3 -m venv /opt/vm-portal/venv
sudo /opt/vm-portal/venv/bin/pip install -q --disable-pip-version-check --require-hashes -r "$RELEASE/requirements.lock"
sudo ln -sfn "$RELEASE" /opt/vm-portal/current
sudo install -m 644 "$RELEASE/deploy/vm-portal.service" /etc/systemd/system/vm-portal.service
sudo install -m 755 "$RELEASE/deploy/vm-portal-admin" /usr/local/bin/vm-portal-admin
sudo systemctl daemon-reload
sudo systemctl enable -q vm-portal
sudo systemctl restart vm-portal
for _ in $(seq 1 30); do
  code=$(curl -sk -o /dev/null -w '%{http_code}' https://127.0.0.1:8443/api/me || true)
  # separate-listener のときは、管理者用のポートで待ち受けていることも確かめる
  if [ "$code" = 401 ] && { [ -z "$ADMIN_PORT" ] || ss -Hltn "sport = :$ADMIN_PORT" | grep -q .; }; then
    echo "デプロイしました: $REVISION"
    exit 0
  fi
  sleep 2
done
sudo journalctl -u vm-portal -n 30 --no-pager >&2
exit 1
REMOTE
