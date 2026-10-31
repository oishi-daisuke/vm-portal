# デプロイと運用

ステップ1の時点で対象にしているのは検証環境の1環境だけです。本番の運用手順ではありません。

## 準備

`.env.example` を `.env` にコピーし、PVE の接続先と SSH 鍵を設定します。

PVE に専用の利用者とトークンを作ります。権限は[権限マトリクス](permission-matrix.yaml)のステップ1と同じです。トークンの値は `.env` の `PVE_TOKEN_SECRET` にだけ保存します。

```sh
pveum role add VmPortalStep1 --privs "VM.Audit,VM.Console,VM.PowerMgmt"
pveum user add vm-portal@pve
pveum acl modify / --users vm-portal@pve --roles VmPortalStep1 --propagate 1
pveum user token add vm-portal@pve portal-vm --privsep 1 --expire 0
pveum acl modify / --tokens 'vm-portal@pve!portal-vm' --roles VmPortalStep1 --propagate 1
```

## VM の作成

`.env` の `PORTAL_VMID` にテスト用の範囲の外の ID を指定して実行します。表示された IP アドレスを、`PORTAL_SSH_TARGET=ops@<IP アドレス>` として `.env` に追加します。

```sh
bash scripts/create_portal_vm.sh
```

## デプロイ

コミット済みの内容だけをデプロイします。ポータルは `https://<IP アドレス>:8443` で動きます。証明書は自己署名です。IP アドレスが変わったら、VM の `/etc/vm-portal/tls.*` を削除してデプロイし直します。

```sh
bash scripts/deploy.sh
```

## テナントと利用者の登録

ポータルの VM で実行します。ステップ1では、管理操作に画面を用意せず、この CLI だけで行います。

```sh
sudo vm-portal-admin tenant-add テナント名
sudo vm-portal-admin user-add 利用者名 --tenant テナント名 --role step1-operator
sudo vm-portal-admin vm-assign VMのID --tenant テナント名
```

- `vm-assign` は PVE から VM の UUID を読み、一緒に登録します。VM を作り直したら、`vm-unassign` してから登録し直します。
- タグ `vm-portal-infra` の付いた VM は割り当てられません。
- 対象がないコマンドは、エラーで終了します。

## テスト

開発 PC から検証環境へ実行します。E2E は開発 PC の Edge を使い、テスト用の VM ID の範囲に VM を作って片付けます。

```sh
python -m pytest
python -m pytest tests/contract
python -m pytest tests/e2e
```

## 監査ログ

ポータルの VM の `/var/lib/vm-portal/portal.sqlite3` にある `audit_log` テーブルです。更新と削除はトリガーで拒否します。
