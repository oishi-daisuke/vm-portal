"""文書の検査が、壊した文書を不合格にすることを確かめる。"""
import importlib.util
import subprocess
import sys

import pytest

from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix

SCRIPT = REPO_ROOT / "scripts" / "check_docs.py"
ROW = "| REQ-001 | 設計 | src/vm_portal/app.py, static/ | test_a | n/a | test_a_e2e | CI | n/a | 合格 |"
HEADER = "| 要件 | 設計（権限マトリクス、設計書） | 実装 | 単体 | 契約 | E2E | 認可 | 漏えい | 状態 |\n|---|---|---|---|---|---|---|---|---|"
OTHER = "| REQ-002 | 設計 | - | - | n/a | n/a | n/a | n/a | 未着手 |"
TRACE = "docs/traceability.md"
README = "README.md"
MATRIX = "docs/permission-matrix.yaml"


@pytest.fixture
def tree(tmp_path):
    """検査に合格する小さなリポジトリを作る。"""
    files = {
        TRACE: f"{HEADER}\n{OTHER}\n{ROW}\n\n## 要件に対応しないテスト\n\n| テスト | 対象 |\n|---|---|\n| test_tool | scripts/tool.py |\n",
        "docs/requirements.md": "| REQ-001 | 要件 |\n| REQ-002 | 要件 |\n",
        MATRIX: "version: 1\nstatus:\n  step0: approved\n  # 注記\n  step1: draft\n  admin: approved\nroles: {}\n",
        "docs/nfr-grade-mapping.md": "".join(f"| A.{i} | 項目 |\n" for i in range(35)),
        README: "## 段階\n\n| ステップ | 利用者ができること | 状態 |\n|---|---|---|\n| 0 | 操作 | 検証環境で確認済み（v0.1.0） |\n| 1 | 操作 | 設計中 |\n\n## 文書\n",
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


def check(root, add=True):
    if add:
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
    ("| 合格 |", "| 合格 | 合格 |", "列の数"),
    ("| 合格 |", "| 合格 ||", "列の数"),
    ("| 合格 |", "| 合格", "列の数"),
    ("| REQ-001 |", "REQ-001 |", "列の数"),
    ("| REQ-001 |", "| **REQ-001** |", "要件 ID"),
])
def test_unreadable_row_fails(tree, old, new, message):
    replace(tree, TRACE, old, new)
    assert check(tree).returncode == 1
    assert message in check(tree).stdout


@pytest.mark.parametrize("name", ["tests/security/test_new.py", "tests/unit/new_test.py", "tests/test_new.py", "tests/unit/sub/test_new.py"])
def test_unreferenced_test_file_fails(tree, name):
    write(tree, name, "")
    assert_refused(tree, "参照されていない")


def test_mention_outside_test_columns_is_not_a_reference(tree):
    write(tree, "tests/unit/test_new.py", "")
    replace(tree, TRACE, "| 設計 |", "| test_new |")
    assert_refused(tree, "参照されていない")


@pytest.mark.parametrize("row", ["| test_tool | scripts/missing.py |", "| test_tool | src/vm_portal/app.py |", "| test_tool | scripts/other.py |"])
def test_tool_test_must_target_existing_script(tree, row):
    write(tree, "scripts/other.py", "")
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
    ("検証環境で確認済み（v0.1.0）", "検証環境で確認済みではない"),
    ("検証環境で確認済み（v0.1.0）", "実装中止"),
    ("検証環境で確認済み（v0.1.0）", "設計中 | 検証環境で確認済み"),
    ("| 1 | 操作 | 設計中 |", "|1| 操作 | 検証環境で確認済み |"),
    ("| 設計中 |", "| 検証環境で確認済み |"),
    ("| 設計中 |", "| 実装中 |"),
    ("| 1 | 操作 | 設計中 |\n", ""),
    ("| 1 | 操作 | 設計中 |\n", "| 1 | 操作 | 設計中 |\n| 2 | 操作 | 設計中 |\n"),
    ("| 1 | 操作 | 設計中 |\n", "| 1 | 操作 | 設計中 |\n| 1 | 操作 | 設計中 |\n"),
])
def test_readme_step_contradicting_matrix_fails(tree, old, new):
    replace(tree, README, old, new)
    assert_refused(tree, "README.md の")


def test_step_changed_only_in_matrix_fails(tree):
    replace(tree, MATRIX, "step1: draft", "step1: approved")
    assert_refused(tree, "README.md の")


@pytest.mark.parametrize("value", ['"approved"', "'approved'", "approved  # 承認"])
def test_matrix_value_spelling_is_understood(tree, value):
    replace(tree, MATRIX, "step0: approved", f"step0: {value}")
    assert check(tree).returncode == 0


def test_unreadable_matrix_status_fails(tree):
    replace(tree, MATRIX, "status:\n", "state:\n")
    assert_refused(tree, "status を読めません")


BAD = ROW.replace("test_a |", "test_gone |")


@pytest.mark.parametrize("row", [
    BAD, BAD.replace("| REQ-001", "|REQ-001", 1), BAD.replace("REQ-001 ", "REQ-001", 1), "  " + BAD,
    BAD.replace("| REQ", "|  REQ", 1), BAD[2:], BAD.replace(" REQ", "\tREQ", 1), BAD.replace(" REQ", "\u3000REQ", 1),
    BAD.replace("REQ-001", "**REQ-001**"),
])
@pytest.mark.parametrize("place", ["after", "outside"])
def test_extra_row_is_never_ignored(tree, row, place):
    replace(tree, TRACE, ROW, f"{ROW}\n{row}" if place == "after" else f"{ROW}\n\n{row}")
    assert check(tree).returncode == 1


def test_duplicate_row_fails_even_when_valid(tree):
    replace(tree, TRACE, ROW, f"{ROW}\n{ROW}")
    assert_refused(tree, "重複した行")


@pytest.mark.parametrize("hide", ["<!--\n{}\n-->", "```\n{}\n```", "~~~text\n{}\n~~~", "<!--\n{}"])
@pytest.mark.parametrize("name", [TRACE, README])
def test_hidden_table_does_not_count(tree, hide, name):
    text = (tree / name).read_text(encoding="utf-8")
    write(tree, name, hide.format(text))
    assert check(tree).returncode == 1


def test_second_table_with_same_header_fails(tree):
    replace(tree, TRACE, ROW, f"{ROW}\n\n{HEADER}\n{ROW}")
    assert check(tree).returncode == 1


def test_first_row_and_first_path_are_checked(tree):
    replace(tree, TRACE, "src/vm_portal/app.py,", "src/vm_portal/gone.py,")
    assert_refused(tree, "実装のパスがありません")
    replace(tree, TRACE, "src/vm_portal/gone.py,", "src/vm_portal/app.py,")
    replace(tree, TRACE, "| 設計 | - | - |", "| 設計 | - | test_gone |")
    assert_refused(tree, "テストのファイルがありません")


@pytest.mark.parametrize("status", ["未着手", "実装中", "見送り"])
def test_unfinished_row_passes_but_names_must_exist(tree, status):
    replace(tree, TRACE, "| 未着手 |", f"| {status} |")
    assert check(tree).returncode == 0
    replace(tree, TRACE, "| 設計 | - | - |", "| 設計 | - | test_gone |")
    assert_refused(tree, "テストのファイルがありません")


def test_passed_row_without_implementation_fails(tree):
    replace(tree, TRACE, "src/vm_portal/app.py, static/", "-")
    assert_refused(tree, "「合格」なのに")


def test_tracked_but_deleted_test_fails(tree):
    assert check(tree).returncode == 0
    (tree / "tests/unit/test_a.py").unlink()
    result = check(tree, add=False)
    assert result.returncode == 1
    assert "テストのファイルがありません" in result.stdout


def test_same_test_name_in_two_folders_fails(tree):
    write(tree, "tests/security/test_a.py", "")
    assert_refused(tree, "同じ名前のテスト")


@pytest.mark.parametrize("row", ["|test_gone|scripts/gone.py|", "| test_gone | scripts/gone.py | x |", "| gone | x |"])
def test_every_row_of_tool_table_is_checked(tree, row):
    replace(tree, TRACE, "| test_tool |", f"{row}\n| test_tool |")
    assert check(tree).returncode == 1


def test_step_table_at_end_of_readme(tree):
    replace(tree, README, "\n\n## 文書\n", "")
    assert check(tree).returncode == 0


def test_numbers_in_other_readme_tables_are_ignored(tree):
    replace(tree, README, "## 文書\n", "## 文書\n\n| 番号 | 説明 |\n|---|---|\n| 0 | 設計中 |\n")
    assert check(tree).returncode == 0


def test_approved_step_may_be_in_progress(tree):
    replace(tree, README, "検証環境で確認済み（v0.1.0）", "実装中")
    assert check(tree).returncode == 0


def test_any_value_other_than_approved_is_unapproved(tree):
    replace(tree, MATRIX, "step1: draft", "step1: pending")
    assert check(tree).returncode == 0
    replace(tree, README, "設計中", "検証環境で確認済み")
    assert_refused(tree, "README.md の")


@pytest.mark.parametrize("old,new", [
    ("step0: approved", "step0: approved false"),
    ("step1: draft", "step1: approved-later"),
    ("step1: draft", "step1: &x draft"),
    ("step1: draft", '"step1": draft'),
    ("step1: draft", "step1 : draft"),
    ("step1: draft", "step1: draft\n  step1: draft"),
    ("status:\n", "status: {step0: approved}\n"),
    ("roles: {}\n", "roles: {}\nstatus:\n  step0: draft\n"),
    ("roles: {}\n", 'roles: {}\n"status":\n  step0: draft\n'),
])
def test_ambiguous_matrix_status_fails(tree, old, new):
    replace(tree, MATRIX, old, new)
    assert_refused(tree, "status を読めません")


def test_comment_and_blank_line_do_not_end_status(tree):
    replace(tree, MATRIX, "status:\n", "status:  # 承認の状態\n\n# 行頭の注記\n")
    assert check(tree).returncode == 0


def test_line_reading_agrees_with_runtime():
    spec = importlib.util.spec_from_file_location("check_docs_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = REPO_ROOT
    approved = {int(step) for step, value in module.matrix_steps().items() if value == "approved"}
    assert approved == load_matrix(REPO_ROOT / MATRIX).approved_steps


@pytest.mark.parametrize("name,old,new,message", [
    ("docs/requirements.md", "| REQ-002 | 要件 |", "| REQ-002 | 要件 |\n| REQ-003 | 要件 |", "traceability.md にない要件"),
    ("docs/nfr-grade-mapping.md", "| A.0 | 項目 |\n", "", "中項目が"),
    ("scripts/tool.py", "", ".".join(["10", "0", "0", "1"]), "プライベート IP"),
])
def test_existing_checks_still_run(tree, name, old, new, message):
    replace(tree, name, old, new)
    assert_refused(tree, message)


@pytest.mark.parametrize("row", ["x" + ROW, ROW + "x"])
def test_text_outside_the_cells_fails(tree, row):
    replace(tree, TRACE, ROW, row)
    result = check(tree)
    assert result.returncode == 1
    assert "列の数か書式" in result.stdout


@pytest.mark.parametrize("name,header", [(TRACE, "| テスト | 対象 |"), (README, "| ステップ | 利用者ができること | 状態 |")])
def test_repeated_header_fails(tree, name, header):
    write(tree, name, (tree / name).read_text(encoding="utf-8") + f"\n{header}\n")
    result = check(tree)
    assert result.returncode == 1
    assert "見出しの表が 1 つではありません" in result.stdout


def test_tool_test_with_matching_name_needs_the_script(tree):
    (tree / "scripts/tool.py").unlink()
    assert_refused(tree, "scripts/ のファイルではありません")
