# トレーサビリティ表

V 字モデルの左側（要件、設計）と右側（テスト）の対応です。達成を示す表ではなく、対応を確認するための表です。実装やテストを追加する PR で同時に更新します。

- **実装:** 実装したファイルのパス。未実装は `-`。リポジトリのルートからのパスか、先頭の `src/vm_portal/` を省いたパスで書く。ほかの省略はしない。フォルダは `/` で終える
- **テスト列:** テストのファイル名（`.py` を除く）、未作成は `-`、該当しない場合は `n/a`。CI のステップで確かめるものは `CI`
- **状態:** 未着手、実装中、合格、見送り。実装かテスト列に `-` があれば「合格」にしない

`scripts/check_docs.py` が、次を検査します。

- 表の書式、列の数、重複した行。どの表も、見出しの行を変えず、途中に空行を入れない
- 実装のパスとテストのファイルの実在（`git ls-files` で見るので、新しいファイルは `git add` してから実行する）
- 状態の値と、「合格」の行の `-`
- どこからも参照されていないテストのファイルと、同じ名前のテストのファイル
- README のステップの表と、権限マトリクスの `status` の一致
- `requirements.md` の要件の行の書式と重複。要件は、1 列目の見出しが `ID` の表に書く
- この表、`requirements.md`、`nfr-grade-mapping.md` で、表を隠せる書き方（HTML、コメント、コードブロック、字下げした表）を使っていないこと

REQ-010、015、016 は、実装とほかのテストが終わり、手動では実機で確認しましたが、次の自動の E2E がないため「実装中」です。

- REQ-010: リバースプロキシを経由したブラウザの操作（[Issue](https://github.com/oishi-daisuke/vm-portal/issues/54)）
- REQ-015: VM ごとの ACL のトークンで動くポータルでの、ブラウザの操作（[Issue](https://github.com/oishi-daisuke/vm-portal/issues/55)）
- REQ-016: 接続先の切り替えの前後の、ブラウザの操作（[Issue](https://github.com/oishi-daisuke/vm-portal/issues/56)）。接続先をブラウザへ渡さないことは、既存の E2E が確かめている

| 要件 | 設計（権限マトリクス、設計書） | 実装 | 単体 | 契約 | E2E | 認可 | 漏えい | 状態 |
|---|---|---|---|---|---|---|---|---|
| REQ-001 | architecture.md | src/vm_portal/app.py, auth.py | test_foundation | n/a | test_portal_e2e | test_authorization, test_background_tasks, test_hardening, test_review3 | n/a | 合格 |
| REQ-002 | permission-matrix: roles | src/vm_portal/matrix.py | test_foundation | n/a | test_portal_e2e | test_authorization | n/a | 合格 |
| REQ-003 | architecture.md: 脅威モデル | src/vm_portal/db.py, admin.py | test_foundation | n/a | test_portal_e2e | test_authorization, test_hardening, test_background_tasks, test_review3 | test_leaks | 合格 |
| REQ-004 | architecture.md: 脅威モデル | src/vm_portal/db.py | test_foundation, test_authorization, test_background_tasks, test_hardening, test_review3 | n/a | test_portal_e2e | n/a | test_leaks | 合格 |
| REQ-005 | permission-matrix: 全体 | src/vm_portal/app.py | test_foundation | n/a | test_portal_e2e | test_authorization | n/a | 合格 |
| REQ-006 | permission-matrix: pve_minimum | src/vm_portal/app.py, pve.py | test_foundation, test_api_endpoints | test_pve_contract | n/a | n/a | n/a | 合格 |
| REQ-007 | dependencies.md | scripts/check_dependencies.py, scripts/check_vendored.py, .github/workflows/ci.yml | CI, test_check_vendored | n/a | n/a | n/a | n/a | 合格 |
| REQ-008 | references.md | docs/references.md | n/a | n/a | n/a | n/a | n/a | 合格 |
| REQ-009 | permission-matrix: status, requirements.md: モード, modes.md | src/vm_portal/matrix.py, admin.py, app.py | test_modes | test_step2_contract | test_step2_e2e | test_modes | n/a | 合格 |
| REQ-010 | architecture.md: 脅威モデル, deploy.md | src/vm_portal/config.py, __main__.py, app.py, firewall.py, deploy/vm-portal.nft, scripts/deploy.sh | test_firewall | n/a | - | test_proxy | n/a | 実装中 |
| REQ-011 | desktop.console | src/vm_portal/app.py, static/desktop.js | test_desktop | test_desktop_e2e | test_desktop_e2e | test_desktop | test_desktop | 合格 |
| REQ-012 | desktop.console | src/vm_portal/db.py, admin.py | test_desktop | n/a | test_desktop_e2e | test_desktop | n/a | 合格 |
| REQ-013 | desktop.console | src/vm_portal/app.py | test_desktop | test_desktop_e2e | test_desktop_e2e | test_desktop | n/a | 合格 |
| REQ-014 | desktop.console | src/vm_portal/app.py, static/desktop.js | test_desktop | n/a | test_desktop_e2e | test_desktop | test_desktop | 合格 |
| REQ-015 | pve_tokens.portal-vm, portal_internal: token.permissions | src/vm_portal/matrix.py, pve.py, admin.py, app.py, db.py | test_token_scope | test_token_scope_contract | - | test_token_scope | test_token_scope | 実装中 |
| REQ-016 | architecture.md: PVE API の接続先, deploy.md | src/vm_portal/config.py, pve.py, app.py, scripts/deploy.sh | test_api_endpoints | test_api_endpoints_contract | - | test_api_endpoints | test_api_endpoints | 実装中 |
| REQ-017 | desktop.console, architecture.md: デスクトップの再接続と時間の上限, deploy.md | src/vm_portal/config.py, app.py, static/desktop.js, scripts/deploy.sh | test_desktop_reconnect | n/a | test_desktop_reconnect_e2e | test_desktop_reconnect | test_desktop_reconnect | 合格 |
| REQ-018 | architecture.md: 管理者のアカウント, deploy.md: 管理者用の GUI, permission-matrix.yaml: admin_operations | src/vm_portal/admin_api.py, admin_routes.py, admin_static/, totp.py, db.py, admin.py, matrix.py, config.py, app.py, __main__.py, firewall.py, scripts/deploy.sh | test_totp, test_admin_accounts, test_admin_listener, test_admin_operations, test_admin_gui | n/a | test_admin_gui_e2e | test_admin_accounts, test_admin_listener, test_admin_operations, test_admin_gui | test_admin_accounts, test_admin_listener, test_admin_operations, test_admin_gui, test_admin_gui_e2e | 合格 |
| REQ-101 | vm.list, vm.status | src/vm_portal/app.py, pve.py, static/ | test_authorization, test_background_tasks | test_pve_contract | test_portal_e2e | test_authorization, test_hardening, test_review3 | test_leaks, test_hardening | 合格 |
| REQ-102 | vm.power | src/vm_portal/app.py, pve.py, static/ | test_authorization | test_pve_contract | test_portal_e2e | test_authorization, test_background_tasks, test_hardening | test_leaks | 合格 |
| REQ-103 | vm.console | src/vm_portal/console.py, app.py, static/console.js | test_console, test_review3, test_background_tasks | test_console_contract | test_portal_e2e | test_console_security, test_hardening | test_console_security, test_review3 | 合格 |
| REQ-104 | vm.list, vm.status, vm.console | src/vm_portal/app.py | test_leaks | n/a | test_portal_e2e | n/a | test_leaks, test_hardening | 合格 |
| REQ-201 | vm.create | src/vm_portal/app.py, db.py | test_step2, test_background_tasks, test_review3 | test_step2_contract | test_step2_e2e | test_step2, test_background_tasks, test_review3 | test_step2 | 合格 |
| REQ-202 | vm.create | src/vm_portal/app.py | test_step2 | test_step2_contract | test_step2_e2e | n/a | n/a | 合格 |
| REQ-203 | catalog.iso | src/vm_portal/app.py, admin.py | test_step2 | test_step2_contract | test_step2_e2e | test_step2 | test_step2 | 合格 |
| REQ-204 | vm.create | src/vm_portal/profile.py, db.py | test_step2 | test_step2_contract | test_step2_e2e | test_step2 | n/a | 合格 |
| REQ-205 | vm.create | src/vm_portal/profile.py, db.py | test_step2 | test_step2_contract | test_step2_e2e | test_step2 | n/a | 合格 |
| REQ-206 | catalog.network | src/vm_portal/app.py, admin.py | test_step2 | test_step2_contract | test_step2_e2e | test_step2 | test_step2 | 合格 |
| REQ-207 | vm.create: set_by_portal | src/vm_portal/profile.py | test_step2 | test_step2_contract | n/a | test_step2 | test_step2 | 合格 |
| REQ-208 | vm.create | src/vm_portal/db.py | test_step2, test_background_tasks, test_limits | n/a | test_step2_e2e | test_step2, test_limits | test_limits | 合格 |
| REQ-209 | vm.delete | src/vm_portal/app.py | test_step2, test_background_tasks, test_review3 | test_step2_contract | test_step2_e2e | test_step2, test_background_tasks | test_step2 | 合格 |
| REQ-301 | vm.snapshot.* | src/vm_portal/protection.py, db.py, pve.py, static/protection.js | test_step3_snapshots | test_step3_contract | test_step3_e2e | test_step3_snapshots | test_step3_snapshots | 合格 |
| REQ-302 | vm.backup.* | src/vm_portal/protection.py, db.py, pve.py, admin.py | test_step3_backups, test_step3_review | test_step3_contract | test_step3_e2e | test_step3_backups, test_step3_review | test_step3_backups | 合格 |
| REQ-303 | vm.ha.* | src/vm_portal/protection.py, pve.py, static/protection.js | test_step3_ha, test_step3_review | test_step3_contract | test_step3_e2e | test_step3_ha, test_step3_review | test_step3_ha | 合格 |
| REQ-304 | vm.affinity.* | src/vm_portal/protection.py, db.py, pve.py, static/protection.js | test_step3_ha | test_step3_contract | test_step3_e2e | test_step3_ha | test_step3_ha | 合格 |
| REQ-305 | vm.ha.read, vm.affinity.read, never_exposed | src/vm_portal/protection.py, pve.py | test_step3_ha | n/a | test_step3_e2e | n/a | test_step3_ha | 合格 |
| REQ-306 | admin_only | docs/deploy.md | test_step3_ha | test_step3_contract | n/a | n/a | n/a | 合格 |
| REQ-307 | vm.snapshot.*, vm.backup.* | src/vm_portal/db.py, profile.py | test_step3_snapshots, test_step3_backups | n/a | test_step3_e2e | test_step3_snapshots, test_step3_backups | n/a | 合格 |
| REQ-308 | portal_internal: vm.delete.backups | src/vm_portal/app.py, protection.py, static/app.js | test_step3_backups | test_step3_contract | test_step3_e2e | test_step3_backups | n/a | 合格 |

## 要件に対応しないテスト

`scripts/` の道具の単体テストだけを書きます。ポータルの動作を確かめるテストは、上の表の要件の行に書きます。

| テスト | 対象 |
|---|---|
| test_check_docs | scripts/check_docs.py |
| test_choose_portal_host | scripts/choose_portal_host.py |
