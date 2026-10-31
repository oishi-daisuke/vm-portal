# トレーサビリティ表

V 字モデルの左側（要件、設計）と右側（テスト）の対応です。達成を示す表ではなく、対応を確認するための表です。実装やテストを追加する PR で同時に更新します。

- **実装:** 実装したファイルのパス。未実装は `-`
- **テスト列:** テストケース ID、未作成は `-`、該当しない場合は `n/a`
- **状態:** 未着手、実装中、合格、見送り

| 要件 | 設計（権限マトリクス、設計書） | 実装 | 単体 | 契約 | E2E | 認可 | 漏えい | 状態 |
|---|---|---|---|---|---|---|---|---|
| REQ-001 | architecture.md | src/vm_portal/app.py, auth.py | test_foundation | n/a | test_portal_e2e | test_authorization | n/a | 合格 |
| REQ-002 | permission-matrix: roles | src/vm_portal/matrix.py | test_foundation | n/a | test_portal_e2e | test_authorization | n/a | 合格 |
| REQ-003 | architecture.md: 脅威モデル | src/vm_portal/db.py, admin.py | test_foundation | n/a | test_portal_e2e | test_authorization | test_leaks | 合格 |
| REQ-004 | architecture.md: 脅威モデル | src/vm_portal/db.py | test_foundation, test_authorization | n/a | test_portal_e2e | n/a | test_leaks | 合格 |
| REQ-005 | permission-matrix: 全体 | src/vm_portal/app.py | test_foundation | n/a | n/a | test_authorization | n/a | 合格 |
| REQ-006 | permission-matrix: pve_minimum | src/vm_portal/app.py, pve.py | test_foundation | test_pve_contract | n/a | n/a | n/a | 合格 |
| REQ-007 | dependencies.md | scripts/check_dependencies.py, ci.yml | CI | n/a | n/a | n/a | n/a | 合格 |
| REQ-008 | references.md | references.md | n/a | n/a | n/a | n/a | n/a | 実装中 |
| REQ-101 | vm.list, vm.status | src/vm_portal/app.py, pve.py, static/ | test_authorization | test_pve_contract | test_portal_e2e | test_authorization | test_leaks | 合格 |
| REQ-102 | vm.power | src/vm_portal/app.py, pve.py, static/ | test_authorization | test_pve_contract | test_portal_e2e | test_authorization | test_leaks | 合格 |
| REQ-103 | vm.console | src/vm_portal/console.py, app.py, static/console.js | test_console | test_console_contract | test_portal_e2e | test_console_security | test_console_security | 合格 |
| REQ-104 | vm.list, vm.status, vm.console | src/vm_portal/app.py | test_leaks | n/a | test_portal_e2e | n/a | test_leaks | 合格 |
| REQ-201 | vm.create | - | - | - | - | - | - | 未着手 |
| REQ-202 | vm.create | - | - | - | - | n/a | n/a | 未着手 |
| REQ-203 | catalog.iso | - | - | - | - | - | - | 未着手 |
| REQ-204 | vm.create | - | - | - | - | - | n/a | 未着手 |
| REQ-205 | vm.create | - | - | - | - | - | n/a | 未着手 |
| REQ-206 | catalog.network | - | - | - | - | - | - | 未着手 |
| REQ-207 | vm.create: set_by_portal | - | - | - | n/a | - | - | 未着手 |
| REQ-208 | vm.create | - | - | n/a | - | - | n/a | 未着手 |
| REQ-209 | vm.delete | - | - | - | - | - | n/a | 未着手 |
| REQ-301 | vm.snapshot.* | - | - | - | - | - | - | 未着手 |
| REQ-302 | vm.backup.* | - | - | - | - | - | - | 未着手 |
| REQ-303 | vm.ha.* | - | - | - | - | - | - | 未着手 |
| REQ-304 | vm.affinity.* | - | - | - | - | - | - | 未着手 |
| REQ-305 | vm.ha.read, vm.affinity.read, never_exposed | - | - | n/a | - | n/a | - | 未着手 |
| REQ-306 | admin_only | - | n/a | - | n/a | - | n/a | 未着手 |
