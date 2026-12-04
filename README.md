# vm-portal

Proxmox VE の API を中継し、利用者に見せる機能と情報を抽象化するセルフサービスポータルです。

**状態: ステップ3までを検証環境で確認済み。** 本番環境での利用は想定していません。

## 段階

| ステップ | 利用者ができること | 状態 |
|---|---|---|
| 0 | ログインすると、アカウントに紐付いたデスクトップ VM の noVNC へ接続する | 検証環境で確認済み（v0.3.0） |
| 1 | 構築済み VM の noVNC コンソールと電源操作 | 検証環境で確認済み（v0.1.0） |
| 2 | 1 に加えて VM の作成と削除 | 検証環境で確認済み（v0.2.0） |
| 3 | 2 に加えてスナップショット、バックアップ、HA、アフィニティ | 検証環境で確認済み（v0.4.0）。ノード障害時のフェイルオーバーと、動的配置による VM の移動は未確認 |

ネットワーク、ストレージ、ホストの管理権限は渡しません。そこまで必要な利用者には、Proxmox VE 自体を IaaS 上で貸し出す方が適切と考え、対象外にしています。

提供する段階は、管理者がテナントごとにモードで切り替えられます。各モードの違いと選び方は[モード](docs/modes.md)にあります。

管理者の操作は CLI で行います。管理者用の GUI もありますが、既定では出しません。公開方法の選び方は[デプロイの手順](docs/deploy.md#管理者用の-gui)にあります。

## 対応バージョン

Proxmox VE 9.2 以降のみ。

## 文書

| 目的 | 読む順番 |
|---|---|
| 何ができるかを知る | [要件](docs/requirements.md) → [モード](docs/modes.md) |
| 導入する | [脅威モデル](docs/architecture.md#脅威モデル) → [モードの選び方](docs/modes.md#選び方) → [前提条件](docs/deploy.md#前提条件) → [デプロイと運用](docs/deploy.md) |
| 設計を理解する | [モード](docs/modes.md) → [構成](docs/architecture.md) → [権限マトリクス](docs/permission-matrix.yaml) |
| 品質を評価する | [トレーサビリティ表](docs/traceability.md) → [非機能要求グレードとの対応](docs/nfr-grade-mapping.md) → [評価の種類](docs/loop.md#評価) → [攻撃者視点のレビュー](prompts/evaluate.md) |

| 文書 | 内容 |
|---|---|
| [docs/requirements.md](docs/requirements.md) | 要件と各ステップの境界 |
| [docs/modes.md](docs/modes.md) | モードの設計思想、比較、動作、選び方 |
| [docs/architecture.md](docs/architecture.md) | 構成、処理の流れ、データの保存、脅威モデル、検証環境 |
| [docs/deploy.md](docs/deploy.md) | 前提条件、設定の一覧、デプロイ、管理者の操作、運用、更新と復元、テストの実行 |
| [docs/permission-matrix.yaml](docs/permission-matrix.yaml) | ロール、操作、PVE API、PVE 権限の対応（ステップ0〜3と、管理者用の GUI の操作を承認済み） |
| [docs/traceability.md](docs/traceability.md) | 要件、設計、実装、テストのトレーサビリティ表 |
| [docs/nfr-grade-mapping.md](docs/nfr-grade-mapping.md) | IPA 非機能要求グレードとの対応表 |
| [docs/loop.md](docs/loop.md) | 開発ループの手順と実行制限 |
| [docs/references.md](docs/references.md) | 参考にする類似プロジェクト |
| [docs/dependencies.md](docs/dependencies.md) | 依存関係の一覧と SBOM の方針 |

## ライセンスと免責

このリポジトリのコードは [MIT No Attribution（MIT-0）](LICENSE) で公開します。著作権表示を残す必要もなく、自由に利用、改変、再配布できますが、**無保証であり、作者は利用によって生じた問題に責任を負いません。**

同梱している第三者のコード（noVNC など）は MIT-0 の対象外で、それぞれのライセンスに従います。一覧と著作権表示は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) にあります。

### MIT-0 を選んだ理由

- 依存関係はすべて許容型（MIT、BSD、Apache-2.0 など）か、ファイル単位の MPL-2.0 です。このプロジェクトのコードのライセンスを縛るものはありません（[docs/dependencies.md](docs/dependencies.md)）。
- そのうえで、利用者に課す条件が最も少ないものを選びました。MIT-0 は MIT から著作権表示の義務を除いたもので、免責条項は残ります。
- ライセンスなしは全権利留保となり、利用できません。パブリックドメインの宣言は、著作者人格権を放棄できない日本の法律では扱いが不安定です。

このポータルは PVE に対して強い権限を持ちます。導入前に [脅威モデル](docs/architecture.md#脅威モデル) を確認してください。
