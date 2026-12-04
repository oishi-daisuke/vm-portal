# デプロイと運用

検証環境の 1 環境を対象にした手順です。本番の運用手順ではありません。

進める順番は、前提条件の確認、準備、VM の作成、デプロイ、テナントと利用者の登録です。AI のエージェントが導入するときの順番と確認は[導入の手順](install.md)にあります。モードの選び方は[モード](modes.md#選び方)にあります。

## 前提条件

### ポータルの VM

ポータルは VM で動かします（LXC は使いません）。`scripts/create_portal_vm.sh` が作る構成と、検証環境での実測は次のとおりです。**最小の要件を測った値ではありません。** 実測はデモ用の 4 テナント、接続のない状態の値です（2026-12-01）。

| 項目 | スクリプトの値 | 検証環境での実測 |
|---|---|---|
| OS | Ubuntu 24.04（クラウドイメージ） | 24.04.5 |
| CPU | 2 コア | - |
| メモリ | 2048 MB。サービスの上限は 1500 MB（`MemoryMax`） | サービスの最大 約 75 MB |
| ディスク | 10 GB | OS を含めて 2.4 GB |
| Python | OS の `python3`（3.12 以上） | 3.12.3 |
| パッケージ | `qemu-guest-agent`、`python3-venv`、`openssl`、`curl`、`nftables` | - |
| init | systemd | - |
| 管理用の利用者 | `ops`。SSH の公開鍵でログインし、パスワードなしで `sudo` できる | - |
| IP アドレス | DHCP | - |
| 時刻 | 設定しない（Ubuntu の既定の同期に任せる） | `systemd-timesyncd` で同期 |

- IP アドレスは固定します（DHCP の予約でもかまいません）。変わると証明書の作り直しが要ります。
- 時刻を同期します。管理者の TOTP が許すずれは前後 30 秒です。セッションの期限にも影響します。
- VM に `vm-portal-infra` のタグを付け、テナントへ割り当てられないようにします。スクリプトは自動で付けます。
- 監査ログは消えずに増えるので、ディスクの空きを監視します。
- 置き場所は問いません。管理する PVE クラスタの上でも、別の仮想化基盤でもかまいません。条件は、上の表と[通信](#通信)を満たすことです。
- 管理する PVE クラスタの上に置く場合:
  - ディスクを共有ストレージに置くと、ライブマイグレーションと HA を使えます。ローカルのストレージでも動きますが、ノードの保守のときはポータルも止まります。
  - スクリプトは共有の NFS にディスクを置きますが、HA には登録しません。HA とマイグレーションは管理者が PVE で設定します。ポータルの VM でのライブマイグレーションと HA による移動は、確かめていません。
  - クラスタがクォーラムを失うと、ポータルの VM も止まることがあります。ポータルは冗長化しません。
  - タグ `vm-portal-infra` は、この場合に必要です。管理するクラスタの外に置くなら、タグは意味を持ちません。

### 通信

| 向き | 相手 | ポート | 用途 | 必要な時期 |
|---|---|---|---|---|
| 受信 | 利用者のブラウザ、またはリバースプロキシ | 8443/TCP | 画面、API、コンソール（WebSocket） | 常時 |
| 受信 | 管理者のブラウザ | `PORTAL_ADMIN_LISTEN` のポート/TCP | 管理者用の GUI | `separate-listener` のときだけ |
| 受信 | 配備元の端末 | 22/TCP | デプロイと管理 CLI | デプロイと管理のとき |
| 送信 | PVE の各ノード | 8006/TCP（`PVE_API_URL` のポート） | API とコンソールの中継 | 常時 |
| 送信 | DNS、NTP のサーバー | 53、123 | 名前解決、時刻の同期 | 常時 |
| 送信 | Ubuntu のリポジトリ、PyPI | 80、443/TCP | OS と Python のパッケージの導入 | 構築、更新のとき |

- ポータルから PVE へは SSH で接続しません。コンソールも API のポートを通るので、VNC のポートは要りません。
- ポータルの nftables の規則は、8443 番と管理者用のポートだけを扱います。SSH などは制限しないので、必要なら別に制限します。
- 8443 番は IPv4 だけで待ち受けます。

### PVE

| 項目 | 条件 | 必要なモード |
|---|---|---|
| バージョン | 9.2 以降。`PVE_API_URL` のすべてのノード | すべて |
| 証明書 | クラスタの CA（`/etc/pve/pve-root-ca.pem`）で検証でき、`PVE_API_URL` のアドレスを含む | すべて |
| 利用者とトークン | [準備](#準備)のとおり | すべて |
| ストレージ | qcow2 のディスクを置け、`PORTAL_VM_NODES` の全ノードから使える。NFS で確認 | 2 以上 |
| CPU | `x86-64-v2-AES` に対応 | 2 以上 |
| クラスタ | 3 ノード以上と共有ストレージ（HA を使うため） | 3 |
| バックアップの保存先 | 共有ストレージ | 3 |

### 配備元の端末

Windows 11 を想定します。macOS と Linux の端末は想定しません。作業端末では Python を使いません。重い処理は PVE のノードとポータルの VM の上で動き、端末は SSH で中継するだけです。

| 必要なもの | 用途 |
|---|---|
| Git for Windows（Git Bash、Git、OpenSSH クライアント） | 2 つのスクリプトの実行と、PVE とポータルの VM への接続。Claude Code を入れた端末には入っている |
| `PVE_SSH_KEY` の秘密鍵と、同じ名前の `.pub`（`.pub` は VM の作成で使う） | PVE とポータルの VM への接続。パスフレーズを聞かれると失敗する |
| PVE への SSH | VM の作成と、デプロイのたびの CA 証明書の取得 |
| ポータルの VM への SSH | デプロイ |

### 作成スクリプトの前提

`create_portal_vm.sh` は `PVE_SSH_TARGET` のノードに VM を作ります。ディスクと seed ISO のストレージ、ブリッジは、`.env` で指定しなければノードの設定から次の順に決めます。1 つに決まらなければ、候補を表示して何も作らずに止まるので、`.env` に指定してから実行し直します。

| 項目 | 指定する設定 | 指定がないときの決め方 |
|---|---|---|
| ディスク | `PORTAL_HOST_DISK_STORAGE` | `images` を置けるストレージのうち、共有のものが 1 つならそれ。共有がなく、ローカルが 1 つならそれ |
| seed ISO | `PORTAL_HOST_ISO_STORAGE` | ディスクのストレージが `iso` を置けるならそれ。ほかは、ディスクと同じ順 |
| ブリッジ | `PORTAL_HOST_BRIDGE` | ブリッジ（OVS を含む）が 1 つならそれ。複数なら、ノードの既定の経路（ゲートウェイ）があるもの |
| VLAN のタグ | `PORTAL_HOST_VLAN` | 付けない |

- ディスクをローカルのストレージに置くと、警告を表示します。ポータルの VM のライブマイグレーションと HA は使えません。共有ストレージを推奨します。
- seed ISO は初回の起動の後に消します。ISO を置けるストレージ（ファイル型）なら、種類を問いません。
- IP アドレスは DHCP で受け取ります。ブリッジ（と VLAN）に DHCP がない環境では使わず、[ポータルの VM](#ポータルの-vm) の条件を満たす VM を手で作り、`PORTAL_SSH_TARGET` を設定して `deploy.sh` から始めます。手で作った VM へのデプロイは確かめていません。
- 決め方の判定（`scripts/choose_portal_host.py`）は、SSH の先のノードの `python3` で動きます。作業端末では Git Bash と SSH だけを使います。
- ノードの `genisoimage`、`curl`、`python3` と、`cloud-images.ubuntu.com` への HTTPS が要ります。

## 設定の一覧

`.env` に書きます。「必須」はデプロイに必要なもの、数字はそのモード以上を提供するときに必要なものです。

| 設定 | 必須 | 既定 | 内容 |
|---|---|---|---|
| `PVE_API_URL` | 必須 | - | PVE API の接続先。カンマ区切りで複数 |
| `PVE_SSH_TARGET` | 必須 | - | CA 証明書の取得と VM の作成に使う PVE の SSH の接続先 |
| `PVE_SSH_KEY` | 必須 | - | PVE とポータルの VM への SSH の秘密鍵 |
| `PORTAL_SSH_TARGET` | 必須 | - | `ops@IP アドレス`。ホスト名では証明書を作れない |
| `PVE_TOKEN_ID`、`PVE_TOKEN_SECRET` | 必須 | - | `portal-vm` のトークン |
| `PORTAL_VMID`、`TEST_VMID_MIN`、`TEST_VMID_MAX` | 作成時 | - | 作成スクリプトが使う。ポータルの VM ID はテスト用の範囲の外。範囲はテストでも使う |
| `PORTAL_HOST_DISK_STORAGE`、`PORTAL_HOST_ISO_STORAGE`、`PORTAL_HOST_BRIDGE` | 任意 | 自動 | 作成スクリプトが使う。ポータルの VM のディスクと seed ISO のストレージ、ブリッジ。[決め方](#作成スクリプトの前提) |
| `PORTAL_HOST_VLAN` | 任意 | 空 | 作成スクリプトが使う。ポータルの VM の NIC の VLAN のタグ（1 から 4094） |
| `PORTAL_VM_NODES`、`PORTAL_VM_STORAGE` | 2 | 空 | VM の作成先のノード（カンマ区切り）とストレージ |
| `PVE_HA_TOKEN_ID`、`PVE_HA_TOKEN_SECRET` | 3 | 空 | `portal-ha` のトークン |
| `PORTAL_BACKUP_STORAGE` | 任意 | `PORTAL_VM_STORAGE` | バックアップの保存先 |
| `PORTAL_ORIGIN` | 任意 | `https://<IP アドレス>:8443` | 利用者がブラウザで開く URL |
| `PORTAL_TRUSTED_PROXIES` | 任意 | 空 | [リバースプロキシ](#リバースプロキシの配下で動かす)の範囲 |
| `PORTAL_SESSION_HOURS`、`PORTAL_CONSOLE_HOURS` | 任意 | 12 | 上限の時間。1 から 24 |
| `PORTAL_ADMIN_GUI` | 任意 | `off` | [管理者用の GUI](#管理者用の-gui) の公開方法 |
| `PORTAL_ADMIN_LISTEN`、`PORTAL_ADMIN_ALLOWED_SOURCES` | `separate-listener` | - | 待ち受けるアドレスと、許可する送信元 |
| `PORTAL_ADMIN_ORIGIN` | 任意 | `https://<IP アドレス>:<ポート>` | 管理者がブラウザで開く URL |

`.env.example` の `PVE_CA_FILE`、`PORTAL_DB`、`PORTAL_TLS_CERT`、`PORTAL_TLS_KEY` は、`deploy.sh` では使いません。`deploy.sh` は固定のパスを `portal.env` に書きます。`PORTAL_DEPLOY_ENV` は `.env` ではなく、`deploy.sh` を実行するときの環境変数です。

## 準備

`.env.example` を `.env` にコピーし、PVE の接続先と SSH 鍵を設定します。

PVE に専用の利用者とトークンを作ります。権限は[権限マトリクス](permission-matrix.yaml)のとおりで、提供する最高モードに合わせます。トークンの値は `.env` の `PVE_TOKEN_SECRET` にだけ保存します。**トークンには有効期限を設定します。** 値は Unix 時間です。

最高モードが 1 以下なら、ACL は VM ごとに設定します。漏えいしても、ACL のない VM には届きません。VM を増やしたら、`vm-assign` の前に同じ設定をします。ACL は `--propagate 0` にします。継承があるトークンでは、モードの引き上げと `vm-assign` を拒否します。

**VM を削除すると ACL も消えます。** VM を作り直したら、ACL を設定し直してから、`desktop-unbind`、`vm-unassign`、`vm-assign`、`desktop-bind` の順に実行します。割り当ては作り直す前の VM の固有値を持っているので、登録し直します。`desktop-unbind` と `desktop-bind` は、紐付けがある VM のときだけ実行します。ACL がない間、その VM のコンソールと電源は使えません。

`tenant-range` は他の VM が見えないと確かめられないので、`/` の ACL が必要です。VM ごとの ACL では拒否します。

```sh
EXPIRE=$(date -d 'YYYY-MM-DD' +%s)
pveum role add VmPortal --privs "VM.Audit,VM.Console,VM.PowerMgmt"
pveum user add vm-portal@pve --expire "$EXPIRE"
pveum user token add vm-portal@pve portal-vm --privsep 1 --expire "$EXPIRE"
# VM ごとに実行する
pveum acl modify /vms/VMのID --users vm-portal@pve --roles VmPortal --propagate 0
pveum acl modify /vms/VMのID --tokens 'vm-portal@pve!portal-vm' --roles VmPortal --propagate 0
```

モード 2 以上を提供する場合は、VM の作成に必要なので、ACL を `/` に設定します。

```sh
pveum acl modify / --users vm-portal@pve --roles VmPortal --propagate 1
pveum acl modify / --tokens 'vm-portal@pve!portal-vm' --roles VmPortal --propagate 1
```

`/` の ACL から VM ごとの ACL へ移るときは、最高モードを 1 以下に下げ、作成中と削除中の VM を片付け、すべての VM に ACL を設定してから、`/` の ACL を削除します。ロールの権限も `token-privileges` の内容に絞ります。

```sh
pveum acl delete / --tokens 'vm-portal@pve!portal-vm' --roles VmPortal
pveum acl delete / --users vm-portal@pve --roles VmPortal
```

### トークンの期限

期限が切れると PVE が接続を拒否し（401）、ポータルは PVE の操作がすべて失敗します。起動もできません。ポータルからは期限を読めないので、期限の前に次の手順で更新します。利用者の期限が切れてもトークンは使えなくなるので、両方を更新します。

```sh
EXPIRE=$(date -d 'YYYY-MM-DD' +%s)
pveum user modify vm-portal@pve --expire "$EXPIRE"
pveum user token modify vm-portal@pve portal-vm --expire "$EXPIRE"
```

期限が切れた後でも、`tenant-mode` で特定のテナントのモードを下げる操作はできます。モードを上げる操作を含むと、権限を確かめられないので拒否します。

### API の接続先を複数にする

1 つのノードが止まっても使えるよう、`PVE_API_URL` に同じクラスタのノードをカンマ区切りで書きます。**全ノードへトークンが送られるので、他のクラスタを混ぜません。** ポータルの VM から、すべてのノードの API のポートへ通信できるようにします。

```sh
PVE_API_URL=https://ノード1のアドレス:8006,https://ノード2のアドレス:8006,https://ノード3のアドレス:8006
```

- 証明書は、書いたアドレスで検証します。アドレスがノードの証明書にないと、そのノードには接続しません。起動時のログに `使えません` と出たら、ノードの停止か証明書かをノード側で確かめます。ログだけでは区別できません。
- 起動時に全ノードのバージョンを確かめます。届いたノードに 9.2 未満があれば起動しません。すべて使えなければ起動しません。使えないノード（届かない、認証で断られる）は `PVE_API_URL の N 番目を使えません` と記録し、**サービスを再起動するまで切り替え先にしません。** バージョンを確かめていないノードへ依頼を送らないためです。止めていたノードが直ったら、サービスを再起動します。管理 CLI はこの確認をしないので、`PVE_API_URL` には 9.2 未満のノードを書きません。
- 切り替えると `PVE_API_URL の N 番目へ切り替えました` と記録します。元のノードが直っても戻りません。戻すときはサービスを再起動します。HA 用のトークンは別に切り替えるので、記録は 2 行になることがあります。
- 切り替わるまでの間、接続できないノードで 5 秒、応答しないノードで 15 秒待ちます。止まったノードが複数あると、この待ちは足し合わされます。接続先が 1 つのときの接続の待ちは 15 秒です。VM があるノードが止まると、その VM の読み取りは全接続先を順に試すので、PVE が答えるまでの待ちが接続先の数だけ重なります。
- 応答が切れた変更の依頼は、実行された可能性があるので送り直しません。利用者には失敗と表示します。結果の確認は、[結果が不明な作成と削除](#結果が不明な作成と削除)と[結果が不明なスナップショットとバックアップ](#結果が不明なスナップショットとバックアップ)の手順に従います。
- **PVE にないことを理由に記録を消す処理は、全ノードが答えるまで確定しません。** 孤立したノードの古い内容で記録を消さないためです。起動時に使えなかったノードがあるときも同じです。止まったノードを `PVE_API_URL` に残したままだと、次のことが起きます。ノードを長く止めるときは `PVE_API_URL` から外して再起動します。
  - タスクの結果が分からない VM の削除は期限切れになり、管理者の確認が必要になります。
  - 管理者が PVE で消したルールの記録が残ります。利用者には `in_rule` や `already_in_rule` が返り、ログに `ルールの記録を残します` と出ます。このルールを確かめる間は、止まったノードの分だけ HA の操作が待たされます。
- **接続中のコンソールは切れます。** コンソールは使用中のノードを経由するので、VM が別のノードで動いていても切れます。検証環境では、通信を落としてから 47 秒で「切断されました」と表示し、画面を再読み込みすると次のノードを経由してつながりました（55 秒）。

次のときは切り替わらないか、切り替わっても使えません。

- ノードが 500 以下で答える場合。起動後に認証で断られるようになった場合（401）と、クォーラムを失ったノードが変更の依頼を拒否する場合が該当します（クォーラムの場合は検証環境で確かめていません）。そのノードを `PVE_API_URL` から外して再起動するか、ノードを止めます。
- 使用中のノードだけが他のノードへ届かない場合。読み取りは 595 を受けて次へ切り替わります。切り替わるまでの変更の依頼は、失敗として扱います。
- VM があるノードが止まった場合。PVE が他のノードで VM を起動するまで（HA のとき）、その VM は使えません。他の VM は使えます。

モード 2 以上を提供する場合は、`.env` に `PORTAL_VM_NODES` と `PORTAL_VM_STORAGE` も設定します。

モード 3 を提供する場合は、HA 専用のユーザーとトークンを作り、値を `.env` の `PVE_HA_TOKEN_ID` と `PVE_HA_TOKEN_SECRET` に保存します。`Sys.Console` を持つため、**ACL は必ず `--propagate 0` にします。** 継承があると、ノードのシェルの API まで呼べます。継承があるトークンでは、モード 3 に上げられません。

```sh
pveum role add VmPortalHA --privs "Sys.Audit,Sys.Console"
pveum user add vm-portal-ha@pve
pveum acl modify / --users vm-portal-ha@pve --roles VmPortalHA --propagate 0
pveum user token add vm-portal-ha@pve portal-ha --privsep 1 --expire 0
pveum acl modify / --tokens 'vm-portal-ha@pve!portal-ha' --roles VmPortalHA --propagate 0
```

権限マトリクスが有効期限を必須にしているのは `portal-vm` だけで、上の例の `portal-ha` は無期限です。期限を付けるときは `--expire` に Unix 時間を指定し、[トークンの期限](#トークンの期限)と同じように期限の前に更新します。

動的配置は基盤側で設定します（REQ-306）。既存の設定を消さないよう、`pvesh get /cluster/options` で確認してから、他の項目も含めて指定します。

```sh
pvesh set /cluster/options --crs "ha=dynamic,ha-auto-rebalance=1"
```

## VM の作成

`.env` の `PORTAL_VMID` にテスト用の範囲の外の ID を指定して実行します。表示された IP アドレスを、`.env` の `PORTAL_SSH_TARGET` に `ops@<IP アドレス>` の形で設定します。ストレージとブリッジの決め方と、候補を示して止まったときの指定は[作成スクリプトの前提](#作成スクリプトの前提)を見てください。

```sh
bash scripts/create_portal_vm.sh
```

## デプロイ

コミット済みの内容だけをデプロイします。ポータルは `https://<IP アドレス>:8443` で動きます。証明書は自己署名です。IP アドレスが変わったら、VM の `/etc/vm-portal/tls.*` を削除してデプロイし直します。

```sh
bash scripts/deploy.sh
```

### 配置

| パス | 内容 | 作り直し |
|---|---|---|
| `/opt/vm-portal/releases/`、`/opt/vm-portal/current` | デプロイした版と、使用中の版へのリンク | デプロイで作り直せる |
| `/opt/vm-portal/venv` | Python の依存関係 | デプロイで作り直せる |
| `/etc/vm-portal/portal.env` | 設定とトークン | `.env` から作り直せる |
| `/etc/vm-portal/tls.crt`、`tls.key` | 自己署名の証明書 | 作り直せる。プロキシへ渡した証明書の差し替えが要る |
| `/etc/vm-portal/pve-root-ca.pem` | PVE の CA 証明書 | デプロイで取り直す |
| `/var/lib/vm-portal/portal.sqlite3` | テナント、利用者、所有権、監査ログ | **作り直せない。** [バックアップ](#ポータルの-db-のバックアップと復元)が要る |

サービスは systemd の `vm-portal` で、専用の利用者 `vm-portal` で動きます。

## テナントと利用者の登録

ポータルの VM で、CLI を実行します。一部の操作は、[管理者用の GUI](#管理者用の-gui)（既定では出しません）でも行えます。

```sh
sudo vm-portal-admin tenant-add テナント名
sudo vm-portal-admin user-add 利用者名 --tenant テナント名 --role step1-operator
sudo vm-portal-admin vm-assign VMのID --tenant テナント名
```

- `vm-assign` は PVE から VM の UUID を読み、一緒に登録します。VM を作り直したら、`vm-unassign` してから登録し直します。デスクトップに紐付いた VM は、先に `desktop-unbind` します。
- タグ `vm-portal-infra` の付いた VM は割り当てられません。
- 対象がないコマンドは、エラーで終了します。
- 利用者のパスワードは `user-password 利用者名` で再設定します。その利用者のセッションはすべて切れます。

## 管理者用の GUI

管理者のアカウントでログインし、テナント、利用者、VM の割り当てをブラウザで変えられます。既定では出しません。出すときは、`.env` の `PORTAL_ADMIN_GUI` で公開方法を選び、デプロイし直します。

| 値 | 動き | 危険 |
|---|---|---|
| `off`（既定） | 管理者用の経路を作らない。CLI だけを使う | なし |
| `same-origin` | 利用者と同じ URL の `/admin` で出す | 利用者用の URL を外部に公開していると、管理者のログインも外部から試せる。閉じたネットワークの中だけで使う場合に選ぶ |
| `separate-listener` | 別のポートの `/admin` で出す。利用者用のポートには管理者用の経路を置かない | 待ち受けるアドレスと送信元を広くすると、`same-origin` と同じ危険になる。利用者用の URL を外部に公開し、管理は管理用のネットワークから行う場合に選ぶ |

迷ったら `off` のままにします。GUI が要るときは、利用者用の URL を外部に公開しているなら `separate-listener`、閉じたネットワークの中だけで使うなら `same-origin` を選びます。

### separate-listener の設定

| 設定 | 内容 |
|---|---|
| `PORTAL_ADMIN_LISTEN` | 待ち受ける IP アドレスとポート。例: `127.0.0.1:9443`、管理用 NIC のアドレス、`[2001:db8::10]:9443`。ホスト名は使えません。ポートは 1024 から 65535 で、8443 以外にします |
| `PORTAL_ADMIN_ALLOWED_SOURCES` | 接続を許す送信元。IP アドレスか CIDR をカンマで区切ります。空にはできません |
| `PORTAL_ADMIN_ORIGIN` | ブラウザで開く管理者用の URL。空なら `https://<PORTAL_SSH_TARGET の IP アドレス>:<ポート>` になります。`PORTAL_ORIGIN` と同じ値にはできません |

- どれかが欠けているか形が違うと、`deploy.sh` は `portal.env` を書く前に止まり、ポータルも起動しません。
- 送信元は、ポータル（接続元のアドレス）と nftables の両方で絞ります。nftables では、許可した送信元からの接続だけを通し、送信元ごとの同時接続を 16 までにします。ほかの送信元からの接続は落とします。
- 管理者用のポートでは、転送ヘッダー（`X-Forwarded-For` など）を信頼しません。リバースプロキシを挟まず、管理用のネットワークから直接つないでください。`PORTAL_TRUSTED_PROXIES` は利用者用のポートにだけ効きます。
- `127.0.0.1` で待ち受けると、ポータルの VM の外からは SSH のポート転送でだけ開けます。この場合、`PORTAL_ADMIN_ALLOWED_SOURCES` に `127.0.0.1` を入れ、`PORTAL_ADMIN_ORIGIN` をブラウザで開く URL（例: `https://localhost:9443`）にします。
- `0.0.0.0` や `::` で待ち受けると、すべての NIC で待ち受けます。送信元の制限だけが頼りになるので、管理用 NIC のアドレスを指定してください。
- TLS の証明書は利用者用と同じものを使います。`deploy.sh` が作る自己署名の証明書は、`PORTAL_SSH_TARGET` の IP アドレスに対して発行されています。
- Cookie はポートで分かれません。管理者用と利用者用の Cookie は名前とセッションの表で分けているので、同じホストで両方にログインしても混ざりません。

管理者は、テナントの利用者とは別に CLI で登録します。パスワードは 16 文字以上にします。

```sh
sudo vm-portal-admin admin-add 管理者名
```

- 登録すると、TOTP の秘密と `otpauth://` の URI を一度だけ表示します。認証アプリに登録してください。表示は監査ログに残りません。
- ログインには、パスワードと認証アプリの 6 桁のコードの両方が要ります。
- 端末をなくしたら `admin-totp-reset` で作り直します。パスワードは `admin-password` で変えます。どちらも、その管理者のセッションをすべて切ります。
- `admin-list`、`admin-disable`、`admin-enable`、`admin-delete` もあります。
- TOTP の秘密は DB に平文で保存します。DB のフォルダ `/var/lib/vm-portal` は、`deploy.sh` の既定で `vm-portal` の利用者とグループだけが開けます。この権限を広げないでください。
- セッションはログインから 1 時間、操作がなければ 15 分で切れます。

### 画面で行う操作

`same-origin` では `https://<利用者用のホスト>:8443/admin/`、`separate-listener` では `PORTAL_ADMIN_ORIGIN` の `/admin/` を開きます。

| 区分 | 操作 | CLI のコマンド |
|---|---|---|
| テナント | 一覧、追加、モード、VM ID の範囲、上限、削除 | `tenant-list`、`tenant-add`、`tenant-mode`、`tenant-range`、`tenant-quota`、`tenant-delete` |
| 利用者 | 一覧、追加、ロール、有効と無効、パスワードの再設定、削除 | `user-add`、`user-roles`、`user-enable`、`user-disable`、`user-password`、`user-delete` |
| VM の割り当て | 一覧、割り当て、解除 | `vm-assign`、`vm-unassign` |

- 検証は CLI と同じです。拒否したときは、CLI と同じ理由を表示します。
- モードは 1 テナントずつ変えます。全テナントの一括変更（`tenant-mode --all`）は CLI で行います。
- テナントと利用者の削除では、確認のため名前を入力し直します。
- ネットワーク、ISO、復旧用の操作、デスクトップの紐付け、管理者の管理は CLI で行います。
- 画面からの変更は、監査ログに `admin:<管理者名>` と送信元の IP アドレスで残ります。

## モードの切り替え

モードはテナントごとの提供形態です（[要件](requirements.md#モード)）。新しいテナントはモード 1 です。

```sh
sudo vm-portal-admin tenant-mode 2 --tenant テナント名
sudo vm-portal-admin tenant-mode 1 --all
sudo vm-portal-admin tenant-list
```

モードを上げるときに PVE トークンの権限が足りなければ、変更を拒否します。必要な権限を確認して、PVE のロールへ設定してから実行し直します。モード 1 以下は、`/` に権限がなければ対象のテナントの VM をそれぞれ確かめます。ACL のない VM があれば拒否します。

```sh
sudo vm-portal-admin token-privileges 2
pveum role modify VmPortal --privs 上の出力
```

モードを下げると、ポータルの動作は次の要求から変わります。PVE トークンに余分な権限が残る場合は CLI が知らせるので、最高モードに合わせて絞ります。

モード 3 に上げる前に確認してください。最初の VM の HA を有効にすると、各ノードの watchdog が動き始め、クォーラムを失ったノードは自動で再起動します。1 テナントの操作がクラスタ全体に影響します。

## デスクトップ（モード 0）

Ubuntu Desktop などの VM を PVE に用意し、テナントへ割り当てて、アカウントに紐付けます。VM と利用者は 1 対 1 です。VM がログイン画面やスクリーンロックで止まらないよう、VM 側の設定は管理者が決めます。

```sh
sudo vm-portal-admin tenant-mode 0 --tenant テナント名
sudo vm-portal-admin user-add 利用者名 --tenant テナント名 --role desktop-user
sudo vm-portal-admin vm-assign VMのID --tenant テナント名
sudo vm-portal-admin desktop-bind 利用者名 VMのID
```

- 接続できるのは VM の画面（VGA コンソール）です。音声は扱いません。
- 利用者が OS をシャットダウンしても、次にログインすると起動します。強制停止とリセットの手段はありません。OS が固まったときは管理者が対応します。`Ctrl+Alt+Del` は OS へ届くため、OS の設定によっては再起動できます。
- **管理者が PVE で止めた VM も、利用者のログインで起動します。** 開いたままの画面は自動では起動しませんが、ページの再読み込みと「再接続」のボタンで起動します。保守などで止め続けるときは、先に `desktop-unbind` します。
- 切断されると、画面は 5 分まで自動で接続し直します。5 分を過ぎたら「再接続」を押します。動作は[設計](architecture.md#デスクトップの再接続と時間の上限)に書きました。
- セッションとコンソールの上限は、`.env` の `PORTAL_SESSION_HOURS` と `PORTAL_CONSOLE_HOURS` で変えられます。1 から 24 の整数で、空なら 12 時間です。どちらの上限も全モードに効きます。セッションを長くすると、盗まれた Cookie を使える時間も延びます。
- 紐付けを解除するには `desktop-unbind` を使います。接続中の画面は 5 秒以内に切れます。別の利用者へ紐付け直すときは、5 秒以上あけてください。VM はログインしたままの画面なので、必要なら OS 側でロックしてください。
- Ubuntu のサーバー用イメージにデスクトップを入れた場合は、`systemd-networkd-wait-online.service` を無効にします。有効なままだと、デスクトップの表示が約 2 分遅れます。

## VM の作成の準備（モード 2 以上）

```sh
sudo vm-portal-admin tenant-range テナント名 10000 10099
sudo vm-portal-admin tenant-quota テナント名 --vms 5 --memory-mb 16384 --disk-gb 200
sudo vm-portal-admin iso-add debian-13 --name "Debian 13" --volid ストレージ:iso/ファイル名.iso
sudo vm-portal-admin network-add vlan100 --name "業務 LAN" --bridge vmbr0 --tag 100
sudo vm-portal-admin network-allow vlan100 --tenant テナント名
```

クォータの既定は 0 で、設定するまで VM を作成できません。割り当てた VM も VM 数、メモリ、ディスクの使用量に数えます。v0.1.0 から移行した VM はメモリとディスクが 0 のままなので、`vm-unassign` と `vm-assign` で登録し直します。

## 更新と切り戻し

更新の前に [DB のバックアップ](#ポータルの-db-のバックアップと復元)を取り、`deploy.sh` を実行します。サービスが再起動するので、接続中のコンソールは切れます。DB に足りない表と列は、起動時に追加されます。OS のパッケージは更新しないので、別に更新します。

`deploy.sh` は前の版を `/opt/vm-portal/releases/` に残します。前の版へ戻すには、ポータルの VM で次を実行します。

```sh
RELEASE=/opt/vm-portal/releases/戻す版
sudo systemctl stop vm-portal
sudo /opt/vm-portal/venv/bin/pip install --require-hashes -r "$RELEASE/requirements.lock"
sudo ln -sfn "$RELEASE" /opt/vm-portal/current
sudo install -m 644 "$RELEASE/deploy/vm-portal.service" /etc/systemd/system/vm-portal.service
sudo install -m 755 "$RELEASE/deploy/vm-portal-admin" /usr/local/bin/vm-portal-admin
sudo systemctl daemon-reload
sudo systemctl start vm-portal
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:8443/api/me
```

起動には数秒かかります。401 が返れば、ポータルは起動しています。

- 検証環境で、`88c6aa2` から管理者用の GUI を加える前の `b75a964` へ、DB をそのままにして戻せることを確かめました（起動、応答、CLI の一覧）。画面の操作と、ほかの版の組み合わせは確かめていません。
- 戻した版にない機能（管理者用の GUI など）は使えません。その後に直した不具合も元に戻ります。
- 古い版は自動では消えません。`current` が指す版と、戻す可能性のある版を残して削除します。

## ポータルの DB のバックアップと復元

自動のバックアップはないので、管理者が取ります。**DB は WAL で動くので、サービスの動作中にファイルをコピーしません。** SQLite のバックアップ API を使います。ポータルの VM で実行します。

```sh
sudo install -d -m 700 -o root -g root /var/backups/vm-portal
sudo python3 -c 'import os, sqlite3, sys
os.umask(0o077)
source = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
target = sqlite3.connect(sys.argv[2])
source.backup(target)
print(target.execute("PRAGMA integrity_check").fetchone()[0])
' /var/lib/vm-portal/portal.sqlite3 "/var/backups/vm-portal/portal-$(date +%Y%m%d-%H%M%S).sqlite3"
```

`ok` と表示されれば完了です。サービスは止めません。バックアップには **TOTP の秘密（平文）とパスワードのハッシュ**が含まれるので、暗号化した別の場所へ移し、読める人を限ります。

復元では、今の DB を退避してから置き換えます。

```sh
KEEP=/var/lib/vm-portal-before-restore-$(date +%Y%m%d-%H%M%S)
sudo systemctl stop vm-portal
sudo install -d -m 700 "$KEEP"
sudo sh -c "mv /var/lib/vm-portal/portal.sqlite3* '$KEEP/'"
sudo install -m 600 -o vm-portal -g vm-portal バックアップのパス /var/lib/vm-portal/portal.sqlite3
sudo -u vm-portal python3 -c 'import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("DELETE FROM sessions")
db.execute("DELETE FROM admin_sessions")
db.commit()' /var/lib/vm-portal/portal.sqlite3
sudo systemctl start vm-portal
```

**バックアップの後の変更はすべて元に戻ります。** PVE の VM は戻らないので、食い違いを管理者が直します。利用者からの接続を止めておき、次を確認してから開放します。

| 項目 | 起きること | 対応 |
|---|---|---|
| 無効化や削除をした利用者と管理者、変えたパスワードと TOTP | **元の状態に戻り、ログインできることがある** | 退避した DB の監査ログを見て、操作し直す |
| モード、ロール、割り当て、紐付け、上限 | 元に戻る | 同上 |
| バックアップの後に作った VM | 所有者の記録がなく、利用者に見えない | `vm-assign` で割り当てる。割り当てた VM として扱うので、利用者による削除とステップ 3 の操作はできない |
| バックアップの後に削除した VM | 記録が残り、使用量に数える | `vm-unassign` で解除する |
| バックアップの時点で途中だった処理 | 「作成中」「実行中」などに戻る | [結果が不明な作成と削除](#結果が不明な作成と削除)などの手順に従う |
| 利用者のスナップショット、バックアップ、ルール | 後から作ったものの記録がなくなる | PVE に残ったものを確認して片付ける |
| 監査ログ | バックアップの後の記録が、使用中の DB からなくなる | **退避した DB を保管する** |

検証環境で、動作中のバックアップ、復元、復元後の起動と応答、バックアップの後の変更が消えること、セッションが消えることを確かめました。VM を失ったときは、VM を作ってデプロイしてから復元します。この手順と、上の表の食い違いの解消は確かめていません。

## テスト

開発 PC から検証環境へ実行します。E2E は開発 PC の Edge を使い、テスト用の VM ID の範囲に VM を作って片付けます。

Windows の開発 PC では、`requirements-dev-windows.lock` から導入します。`requirements-dev.lock` は Linux で生成するため、Windows だけで必要な `colorama` が入っていません。

```sh
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.lock
.venv\Scripts\python -m pip install --require-hashes -r requirements-dev-windows.lock
```

```sh
python -m pytest
python -m pytest tests/contract
python -m pytest tests/e2e
```

管理者用の画面の E2E（`test_admin_gui_e2e.py`）は、デプロイした `PORTAL_ADMIN_GUI` の設定で動き、`off` なら飛ばします。`same-origin` と `separate-listener` のそれぞれでデプロイして実行します。`separate-listener` では、開発 PC のアドレスを `PORTAL_ADMIN_ALLOWED_SOURCES` に入れます。設定を変えた `.env` の写しは、`PORTAL_DEPLOY_ENV` で `deploy.sh` に渡せます。終わったら、既定の `.env` でデプロイし直します。テストは一時的な管理者、テナント、利用者を作り、終わったら消します。

## 接続数の制限

未認証のアイドル接続で全体を止められないよう、ポータル全体の接続数には上限を設けません。代わりに、サービスの起動時に nftables で送信元ごとの同時接続を 64 本に制限します（`deploy/vm-portal.nft`）。ポートは規則に合わせて 8443 に固定しています。NAT の配下から多数の利用者が接続する場合は、規則の上限を見直してください。

`PORTAL_TRUSTED_PROXIES` の範囲の送信元は、1 つのアドレスにつき 1024 本までです。利用者ごとの制限はプロキシで行います。

## リバースプロキシの配下で動かす

`.env` に次の 2 つを設定してデプロイします。別の配備先の設定は、リポジトリの外のファイルに書き、`PORTAL_DEPLOY_ENV` で指定できます。

```sh
PORTAL_ORIGIN=https://公開するホスト名
PORTAL_TRUSTED_PROXIES=プロキシの IP アドレスか CIDR（カンマ区切り）
```

```sh
PORTAL_DEPLOY_ENV=設定ファイルのパス bash scripts/deploy.sh
```

- `PORTAL_ORIGIN` はブラウザのアドレス欄と同じ値にします。違うとログインが 403 になります。省略すると `https://<IP アドレス>:8443` です。
- `PORTAL_TRUSTED_PROXIES` は、ポータルへ接続してくるプロキシの範囲だけにします。範囲の中の相手は接続元を偽れます。IPv4 で /16、IPv6 で /48 より広い範囲と、空白を含む値は、起動時に拒否します。
- `PORTAL_TRUSTED_PROXIES` を設定すると、範囲の外から 8443 番への接続を落とします。ポータルの VM の中からの接続と SSH は影響を受けません。
- ポータルは IPv4 だけで待ち受けます。プロキシからは IPv4 で接続します。利用者とプロキシの間は IPv6 でもかまいません。IPv6 の利用者は /64 を 1 つの送信元として制限します。
- 設定を変えるときは、デプロイし直すか、`/etc/vm-portal/portal.env` を変えてサービスを再起動します。規則も同時に変わります。
- **設定を忘れると、全員がプロキシの IP アドレスになります。** 1 人の 5 回の失敗で、同じ利用者名がプロキシ全体からロックされます。ログインの失敗が全体で 1 分に 30 回を超えると、全員が 429 になります。

### プロキシの設定

ポータルが必要とする動作は次のとおりです。nginx の例を続けて示します。

- **`X-Forwarded-For` を必ず上書きするか追記する。** nginx は指定がなければ利用者のヘッダーをそのまま転送します。その場合は誰でも接続元を偽れ、ロックと制限を回避でき、監査ログの送信元も誤ります。
- `Origin` を変更しない。
- WebSocket を中継する。接続を切るまでの時間は、コンソールの上限（既定 12 時間）より長くする。短いと、その時間ごとに画面が切れて接続し直します。
- 利用者ごとの回数と同時接続数を制限する。ポータルからは、プロキシの先の接続数を制限できません。
- 8443 番への経路をプロキシの範囲に限る。ポータルの規則に加えた多層の防御です。

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    # listen、server_name、証明書の設定は環境に合わせる
    location / {
        proxy_pass https://ポータルの IP アドレス:8443;
        proxy_ssl_verify on;
        proxy_ssl_trusted_certificate ポータルの tls.crt のパス;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_read_timeout 13h;
        proxy_send_timeout 13h;
    }
}
```

プロキシが複数段のときは `$proxy_add_x_forwarded_for` を使い、すべての段の範囲を `PORTAL_TRUSTED_PROXIES` に入れます。

ポータルの証明書は自己署名で、サブジェクト代替名は `PORTAL_SSH_TARGET` の IP アドレスです。nginx は `proxy_ssl_verify` がなければ証明書を検証しないので、VM の `/etc/vm-portal/tls.crt` をプロキシへ渡して検証します。検証しないと、プロキシとポータルの間でパスワードとセッションを盗聴、改ざんされるおそれがあります。

コンソールの URL（`/ws/console/`）にはトークンが含まれ、プロキシのアクセスログに残ります。トークンは 1 回限りで、30 秒で失効し、発行したセッションでしか使えません。

### 切り替えの後の確認

偽の `X-Forwarded-For` を付けて、誤ったパスワードでログインします。

```sh
curl -si https://公開するホスト名/api/login -H 'Origin: https://公開するホスト名' -H 'Content-Type: application/json' -H 'X-Forwarded-For: 203.0.113.99' -d '{"username":"存在しない利用者名","password":"wrong-password"}'
```

応答が 401 であること、監査ログの最後の行の `source_ip` が、実行した端末の公開アドレスであることを確かめます。`203.0.113.99` やプロキシの IP アドレスなら、プロキシの設定を直します。

## 結果が不明な作成と削除

PVE への依頼が途中で切れると、VM ができたか分かりません。誤って別の VM を取り込まないよう、作成の予約は「作成中」のまま残し、ログに警告を出します。VM の有無を確認し、`vm-unassign` で解除します。VM ができていて利用者に渡す場合は、続けて `vm-assign` します。

削除は、トークンにその VM の `VM.Audit` があるときだけ、VM の有無で完了を判断します。権限がなければ、VM が見えないだけかもしれないので「削除中」のまま残し、ログに警告と監査ログの `timeout` を残します。VM が残っているなら、権限を戻してサービスを再起動すると、使える状態に戻ります。VM が消えているなら、`vm-unassign` で解除します。

## HA とアフィニティの運用（モード 3）

- 利用者に見えるのは、ポータルで作ったルールだけです。管理者が PVE で作ったルールは見えず、変更もできません。
- 1 台の VM が入れるルールは 1 つまでです。ルールに含まれる VM の HA は無効にできません。
- VM を削除すると、PVE がルールから外します。残りが 1 台になったルールは、ポータルが削除します。
- 利用者のモードを下げても、HA とルールは PVE に残ります。
- `vm-unassign` はルールに含まれる VM を拒否します。`vm-rule-clear VMのID` でポータルの記録を消してから解除します。PVE のルールは残るので、`pvesh delete /cluster/ha/rules/ルールID` で消します。

## バックアップの運用（モード 3）

保存先は `PORTAL_BACKUP_STORAGE` で、省略すると `PORTAL_VM_STORAGE` を使います。**共有ストレージを指定します。** ノードのローカルの保存先では、VM が別のノードへ移るとバックアップが見つからなくなります。ポータルからは検査しません。ディスク上限と別の合計容量にするには、`tenant-quota` に `--backup-gb` を付けます。省略すると値は変わりません。既定に戻すには `--backup-default` を付けます。

- 利用者に見えるのは、ポータルから取得したバックアップだけです。管理者の定期バックアップは見えず、削除もできません。
- リストアで同じ VM ID の参照されていないディスクが `unused` として取り込まれると、その VM は削除できなくなります。VM のディスクかどうかを確かめて、設定から外します。
- 実行中のバックアップは、VM のディスク容量を予約して合計容量に数えます。圧縮後のサイズが大きくても、超えるのは 1 回分までです。
- 利用者の一覧で「見つかりません」と表示されたバックアップは、PVE の一覧にないものです。記録と使用量は残ります。実体がないと確かめたら `backup-purge --record-only` で記録を消します。実体がない記録があると、VM の削除は止まります。
- 定期バックアップと重なって完成したボリュームを特定できないと、監査ログに `ambiguous` を残し、ボリュームは PVE に残ります。合計容量に数えません。管理者が片付けます。
- 管理者が VM のネットワーク、メモリ、CPU、ディスク容量を変更すると、それより前のスナップショットとバックアップには戻せなくなります。隔離などの変更を利用者の操作で元に戻させないためです。
- `vm-unassign` はバックアップが残る VM を拒否します。不要なら `backup-purge` で削除します。元に戻せません。

```sh
sudo vm-portal-admin backup-purge VMのID
```

### リストアに失敗した VM

失敗で VM の固有値が消えていると、利用者の一覧に「復旧待ち」と表示され、操作できなくなります。監査ログの `vm.backup.restore` の `failed` を確認します。

1. PVE のタスクログで原因を確かめます。
2. バックアップから戻せるときは、PVE で `qmrestore` を実行し、VM の固有値（`smbios1` の `uuid`）が元のままか確かめます。元に戻ったら `vm-restore-clear` で解除します。
3. 戻さないときは `backup-purge` と `vm-unassign` で片付け、VM を PVE から削除します。

```sh
sudo vm-portal-admin vm-restore-clear VMのID
```

## 結果が不明なスナップショットとバックアップ

PVE への依頼が途中で切れると、VM の処理が「実行中」のまま残り、その VM のステップ3の操作と削除が止まります。電源とコンソールは使えます。PVE のタスクを確認し、不要なスナップショットやバックアップを片付けてから解除します。解除すると、依頼は失敗として扱います。

```sh
sudo vm-portal-admin vm-operation-clear VMのID
```

## 監査ログ

ポータルの VM の `/var/lib/vm-portal/portal.sqlite3` にある `audit_log` テーブルです。更新と削除はトリガーで拒否します。
