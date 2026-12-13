# 依存関係と SBOM

ライブラリ、パッケージ、同梱ファイルを追加するときは、この文書を同じ PR で更新します。

## 依存関係の一覧

| 名前 | バージョン | 用途 | 種別 | ライセンス | 採用理由 | 導入 PR |
|---|---|---|---|---|---|---|
| noVNC | 1.7.0 | ブラウザのコンソール画面 | 同梱 | MPL-2.0 AND BSD-2-Clause AND BSD-3-Clause | VNC の標準的なブラウザ実装。改変せずに同梱する | #10 |
| pako | noVNC 1.7.0 に同梱 | noVNC の zlib 展開 | 同梱 | MIT | noVNC に含まれる | #10 |
| actions/checkout | v7.0.1（コミット固定） | CI でのソース取得 | 開発時 | MIT | GitHub Actions の標準的な取得手段 | #4 |
| actions/upload-artifact | v7.0.2（コミット固定） | SBOM の保存 | 開発時 | MIT | GitHub Actions の標準的な保存手段 | #8 |
| annotated-doc | 0.0.5 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| annotated-types | 0.8.0 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| anyio | 4.15.1 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| certifi | 2026.10.23 | 推移的依存 | 実行時 | MPL-2.0 | 直接の依存が必要とする | #8 |
| cffi | 2.1.1 | 推移的依存 | 実行時 | MIT-0 | 直接の依存が必要とする | #8 |
| click | 8.5.0 | 推移的依存 | 実行時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| cryptography | 50.0.2 | VNC 認証の DES | 実行時 | Apache-2.0 OR BSD-3-Clause | PVE の VNC 認証を代行するために使う。暗号処理を自作しない | #8 |
| fastapi | 0.162.0 | HTTP API | 実行時 | MIT | 入力検証と経路の宣言が標準で揃う | #8 |
| h11 | 0.16.0 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| httpcore | 1.0.9 | 推移的依存 | 実行時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| httpx | 0.28.1 | PVE API の呼び出し | 実行時 | BSD-3-Clause | 非同期に対応し、テストで通信を差し替えられる | #8 |
| idna | 3.20 | 推移的依存 | 実行時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| opentelemetry-api | 1.45.2 | 推移的依存 | 実行時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| pycparser | 3.12 | 推移的依存 | 実行時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| pydantic | 2.14.2 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| pydantic_core | 2.50.2 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| PyYAML | 6.0.3 | 権限マトリクスの読み込み | 実行時 | MIT | マトリクスを YAML で管理するため | #8 |
| starlette | 1.10.0 | 推移的依存 | 実行時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| typing_extensions | 4.16.0 | 推移的依存 | 実行時 | PSF-2.0 | 直接の依存が必要とする | #8 |
| typing-inspection | 0.4.4 | 推移的依存 | 実行時 | MIT | 直接の依存が必要とする | #8 |
| uvicorn | 0.54.0 | ASGI サーバー | 実行時 | BSD-3-Clause | FastAPI の標準的な実行環境 | #8 |
| websockets | 17.4 | PVE への WebSocket 接続とサーバー側の WebSocket | 実行時 | BSD-3-Clause | コンソールの中継に必要 | #8 |
| arrow | 1.4.0 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| attrs | 26.1.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| boolean.py | 5.0 | 推移的依存 | 開発時 | BSD-2-Clause | 直接の依存が必要とする | #8 |
| CacheControl | 0.14.4 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| chardet | 7.7.0 | 推移的依存 | 開発時 | 0BSD | 直接の依存が必要とする | #8 |
| colorama | 0.4.6 | 推移的依存 | 開発時（Windows） | BSD-3-Clause | pytest が Windows で必要とする | #45 |
| charset-normalizer | 3.5.2 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| cyclonedx-bom | 7.6.0 | SBOM の生成 | 開発時 | Apache-2.0 | CycloneDX 形式を生成する | #8 |
| cyclonedx-python-lib | 11.12.0 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| defusedxml | 0.7.1 | 推移的依存 | 開発時 | Python-2.0 | 直接の依存が必要とする | #8 |
| filelock | 4.3.3 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| fqdn | 1.6.0 | 推移的依存 | 開発時 | MPL-2.0 | 直接の依存が必要とする | #8 |
| iniconfig | 2.3.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| isoduration | 20.11.0 | 推移的依存 | 開発時 | ISC | 直接の依存が必要とする | #8 |
| jsonpointer | 3.6 | 推移的依存 | 開発時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| jsonschema | 4.26.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| jsonschema-specifications | 2025.9.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| lark | 1.3.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| license-expression | 30.4.4 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| lxml | 6.1.3 | 推移的依存 | 開発時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| markdown-it-py | 4.2.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| mdurl | 0.1.2 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| msgpack | 1.2.4 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| packageurl-python | 0.17.6 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| packaging | 26.3 | 推移的依存 | 開発時 | Apache-2.0 OR BSD-2-Clause | 直接の依存が必要とする | #8 |
| pip_api | 0.0.35 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| pip_audit | 2.10.1 | 脆弱性検査 | 開発時 | Apache-2.0 | Python の依存関係の既知の脆弱性を検査する | #8 |
| pip-requirements-parser | 32.0.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| platformdirs | 4.14.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| pluggy | 1.7.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| py-serializable | 2.1.0 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| Pygments | 2.21.0 | 推移的依存 | 開発時 | BSD-2-Clause | 直接の依存が必要とする | #8 |
| pyparsing | 3.3.3 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| pytest | 9.2.0 | テスト | 開発時 | MIT | 標準的なテストツール | #8 |
| python-dateutil | 3.0.0 | 推移的依存 | 開発時 | Apache-2.0 / BSD-3-Clause | 直接の依存が必要とする | #8 |
| referencing | 0.37.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| requests | 2.34.2 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| rfc3339-validator | 0.1.4 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| rfc3986-validator | 0.1.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| rfc3987-syntax | 1.1.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| rich | 15.0.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| rpds-py | 2026.9.1 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| six | 1.17.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| sortedcontainers | 2.4.0 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| tomli | 2.5.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| tomli_w | 1.2.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| tzdata | 2026.6 | 推移的依存 | 開発時 | Apache-2.0 | 直接の依存が必要とする | #8 |
| uri-template | 1.3.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| urllib3 | 2.8.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #8 |
| webcolors | 25.10.0 | 推移的依存 | 開発時 | BSD-3-Clause | 直接の依存が必要とする | #8 |
| greenlet | 3.5.6 | 推移的依存 | 開発時 | MIT AND PSF-2.0 | 直接の依存が必要とする | #11 |
| playwright | 1.64.1 | ブラウザでの E2E | 開発時 | Apache-2.0 | 開発 PC の Edge を操作でき、ブラウザの追加導入が不要 | #11 |
| pyee | 14.0.0 | 推移的依存 | 開発時 | MIT | 直接の依存が必要とする | #11 |

種別は、実行時、開発時、開発時（Windows）、同梱のいずれかです。開発時（Windows）は Windows の開発 PC でだけ入る依存で、Linux の CI の SBOM には現れません。一覧の照合は `scripts/check_dependencies.py` が CI で行います。

ロックファイルは本番と同じ Python で次のように生成します。`requirements.lock` を先に生成します。

```sh
pip-compile --generate-hashes --allow-unsafe --strip-extras --no-header -o requirements.lock requirements.in
pip-compile --generate-hashes --allow-unsafe --strip-extras --no-header -o requirements-dev.lock requirements-dev.in
```

pip-compile は実行中の OS の依存しか出力しません。Windows だけで必要な依存は `requirements-dev-windows.lock` に手で固定し、ハッシュは PyPI の値を記録します。`requirements-dev.lock` を生成し直したら、そこに含まれる依存が求めるバージョンの範囲に、`requirements-dev-windows.lock` の固定が収まっているかを確かめます。

## 追加の基準

1. 標準ライブラリや既存の依存で足りないことを確認する。
2. ライセンスを確認する。
   - **利用可:** MIT、MIT-0、BSD、0BSD、Apache-2.0、ISC、PSF-2.0、Python-2.0
   - **条件付き:** MPL-2.0（対象ファイルを改変せず、そのまま同梱する）
   - **採用しない:** GPL、AGPL、LGPL、独自ライセンス、ライセンスなし
3. 保守が続いていること、既知の脆弱性がないことを確認する。
4. バージョンを固定し、ハッシュ付きのロックファイルに記録する。

基準から外れる依存が必要な場合は、ループを止めて人の判断を待ちます。

## このプロジェクトのライセンス

コードは [MIT-0](../LICENSE) で公開します。同梱している第三者のコードは対象外で、それぞれのライセンスに従います（[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)）。MIT-0 を選んだ理由は次のとおりです。

- 依存関係はすべて許容型（MIT、BSD、Apache-2.0 など）か、ファイル単位の MPL-2.0 です。このプロジェクトのコードのライセンスを縛るものはありません。
- そのうえで、利用者に課す条件が最も少ないものを選びました。MIT-0 は MIT から著作権表示の義務を除いたもので、免責条項は残ります。
- ライセンスなしは全権利留保となり、利用できません。パブリックドメインの宣言は、著作者人格権を放棄できない日本の法律では扱いが不安定です。

## SBOM

| 項目 | 内容 |
|---|---|
| 形式 | CycloneDX JSON |
| Python の依存 | ロックファイルから導入した環境を `cyclonedx-py` で読み、ライセンスとあわせて生成する |
| 同梱ファイル（noVNC など） | 名前、バージョン、ライセンス、SHA-256 を `sbom/vendored.json` に記録し、SBOM に統合する |
| 開発ツール | 実行時と分けて生成する |
| PR ごと | CI で生成し、Actions の成果物に保存する |
| タグごと | GitHub Release に `vm-portal-<バージョン>.cdx.json` を添付する |

CI では次を確認し、満たさない場合は不合格にします。

- SBOM に含まれる依存がすべてこの一覧にある。
- ライセンスが基準に合っている。
- `pip-audit` などの脆弱性検査で、未対応の問題がない。
