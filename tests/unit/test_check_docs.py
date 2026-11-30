"""文書の検査が、壊した文書を不合格にすることを確かめる。"""
import subprocess
import sys

import pytest

from vm_portal.config import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "check_docs.py"
ROW = "| REQ-001 | 設計 | src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e | CI | n/a | 合格 |"
TRACE = "docs/traceability.md"
README = "README.md"
MATRIX = "docs/permission-matrix.yaml"


@pytest.fixture
def tree(tmp_path):
    """検査に合格する小さなリポジトリを作る。"""
    files = {
        TRACE: f"{ROW}\n\n## 要件に対応しないテスト\n\n| テスト | 対象 |\n|---|---|\n| test_tool | scripts/tool.py |\n",
        "docs/requirements.md": "| REQ-001 | 要件 |\n",
        MATRIX: "version: 1\nstatus:\n  step0: approved\n  # 注記\n  step1: draft\n  admin: approved\nroles: {}\n",
        "docs/nfr-grade-mapping.md": "".join(f"| A.{i} | 項目 |\n" for i in range(35)),
        README: "## 段階\n\n| 0 | 操作 | 検証環境で確認済み（v0.1.0） |\n| 1 | 操作 | 設計中 |\n\n## 文書\n",
        "src/vm_portal/app.py": "", "src/vm_portal/static/app.js": "", "scripts/tool.py": "",
        "tests/unit/test_a.py": "", "tests/unit/test_tool.py": "", "tests/e2e/test_a_e2e.py": "",
        "tests/conftest.py": "",
    }
    for name, text in files.items():
        write(tmp_path, name, text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def replace(root, name, old, new):
    text = (root / name).read_text(encoding="utf-8")
    assert old in text
    write(root, name, text.replace(old, new, 1))


def check(root):
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT), str(root)], capture_output=True, text=True, encoding="utf-8",
    )
    assert result.stderr == ""
    return result


def assert_refused(root, message):
    """狙った違反だけで不合格になる。"""
    result = check(root)
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert lines and all(message in line for line in lines), result.stdout


def test_valid_tree_passes(tree):
    result = check(tree)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("name", ["test_missing", "test_A", "conftest", "CI2", "", "test_a test_a_e2e"])
def test_unknown_test_name_fails(tree, name):
    replace(tree, TRACE, "| CI |", f"| {name} |")
    assert_refused(tree, "テストのファイルがありません")


@pytest.mark.parametrize("path", [
    "src/vm_portal/missing.py", "missing.py", "app.js", "vm_portal/app.py", "../app.py",
    "src/vm_portal/APP.py", "static", "missing/", "",
])
def test_unknown_implementation_path_fails(tree, path):
    replace(tree, TRACE, "static/", path)
    assert_refused(tree, "実装のパスがありません")


def test_untracked_implementation_fails(tree):
    write(tree, ".gitignore", "local.py\n")
    write(tree, "src/vm_portal/local.py", "")
    replace(tree, TRACE, "static/", "local.py")
    assert_refused(tree, "実装のパスがありません")


@pytest.mark.parametrize("cell", [
    "src/vm_portal/app.py, static/ | - | n/a | test_a_e2e | CI | test_a",
    "src/vm_portal/app.py, static/ | test_a | - | test_a_e2e | CI | n/a",
    "src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e, - | CI | n/a",
    "src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e | - | n/a",
    "src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e | CI | -",
])
def test_passed_row_with_missing_test_fails(tree, cell):
    replace(tree, TRACE, "src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e | CI | n/a", cell)
    assert_refused(tree, "「合格」なのに")


def test_row_in_progress_may_have_missing_parts(tree):
    replace(tree, TRACE, "static/ | test_a | n/a", "static/ | test_a | -")
    replace(tree, TRACE, "| 合格 |", "| 実装中 |")
    assert check(tree).returncode == 0


@pytest.mark.parametrize("old,new,message", [
    ("| 合格 |", "| 合格（仮） |", "状態が"),
    ("| 合格 |", "|  |", "状態が"),
    ("| CI | n/a | 合格 |", "| CI | 合格 |", "列の数"),
])
def test_unreadable_row_fails(tree, old, new, message):
    replace(tree, TRACE, old, new)
    assert check(tree).returncode == 1
    assert message in check(tree).stdout


@pytest.mark.parametrize("name", ["tests/security/test_new.py", "tests/unit/new_test.py", "tests/test_new.py"])
def test_unreferenced_test_file_fails(tree, name):
    write(tree, name, "")
    assert_refused(tree, "参照されていない")


def test_mention_outside_test_columns_is_not_a_reference(tree):
    write(tree, "tests/unit/test_new.py", "")
    replace(tree, TRACE, "| 設計 |", "| test_new |")
    assert_refused(tree, "参照されていない")


@pytest.mark.parametrize("row", ["| test_tool | scripts/missing.py |", "| test_tool | src/vm_portal/app.py |"])
def test_tool_test_must_target_existing_script(tree, row):
    replace(tree, TRACE, "| test_tool | scripts/tool.py |", row)
    assert_refused(tree, "scripts/ のファイルではありません")


def test_tool_test_must_be_a_unit_test(tree):
    (tree / "tests/unit/test_tool.py").unlink()
    write(tree, "tests/security/test_tool.py", "")
    assert_refused(tree, "tests/unit/ のファイルがありません")


@pytest.mark.parametrize("old,new", [
    ("検証環境で確認済み（v0.1.0）", "設計中"),
    ("検証環境で確認済み（v0.1.0）", "設計中（検証環境で確認済み）"),
    ("検証環境で確認済み（v0.1.0）", "未定"),
    ("| 設計中 |", "| 検証環境で確認済み |"),
    ("| 設計中 |", "| 実装中 |"),
    ("| 1 | 操作 | 設計中 |\n", ""),
    ("| 1 | 操作 | 設計中 |\n", "| 1 | 操作 | 設計中 |\n| 2 | 操作 | 設計中 |\n"),
    ("| 1 | 操作 | 設計中 |\n", "| 1 | 操作 | 設計中 |\n| 1 | 操作 | 設計中 |\n"),
])
def test_readme_step_contradicting_matrix_fails(tree, old, new):
    replace(tree, README, old, new)
    assert_refused(tree, "README.md のステップ")


def test_step_changed_only_in_matrix_fails(tree):
    replace(tree, MATRIX, "step1: draft", "step1: approved")
    assert_refused(tree, "README.md のステップ")


@pytest.mark.parametrize("value", ['"approved"', "'approved'", "approved  # 承認"])
def test_matrix_value_spelling_is_understood(tree, value):
    replace(tree, MATRIX, "step0: approved", f"step0: {value}")
    assert check(tree).returncode == 0


def test_unreadable_matrix_status_fails(tree):
    replace(tree, MATRIX, "status:\n", "state:\n")
    assert_refused(tree, "status を読めません")
