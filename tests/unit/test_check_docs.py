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
NFR = "docs/nfr-grade-mapping.md"
REQUIREMENTS = "docs/requirements.md"
NFR_HEADER = "| 番号 | 大項目 | 中項目 | 区分 | ステップ | 対応する要件、文書 | 現時点の内容 |\n|---|---|---|---|---|---|---|"
NFR_ROW = "| A.0 | 可用性 | 項目 | 対象 | 0, 1 | REQ-001, loop.md, docs/loop.md, README.md | 内容 |"
NFR_NONE = "| REQ-002 | 理由 |"
NFR_TEXT = "\n".join([
    NFR_HEADER, NFR_ROW, *(f"| A.{i} | 可用性 | 項目 | 対象外 | - | - | 内容 |" for i in range(1, 35)),
    "", "## 非機能に関係しない要件", "", "| 要件 | 理由 |", "|---|---|", NFR_NONE, "",
])
MATRIX = "docs/permission-matrix.yaml"


@pytest.fixture
def tree(tmp_path):
    """検査に合格する小さなリポジトリを作る。"""
    files = {
        TRACE: f"{HEADER}\n{OTHER}\n{ROW}\n\n## 要件に対応しないテスト\n\n| テスト | 対象 |\n|---|---|\n| test_tool | scripts/tool.py |\n",
        "docs/requirements.md": "| ID | 要件 |\n|---|---|\n| REQ-001 | 要件 |\n| REQ-002 | 要件 |\n",
        MATRIX: "version: 1\nstatus:\n  step0: approved\n  # 注記\n  step1: draft\n  admin: approved\nroles: {}\n",
        NFR: NFR_TEXT, "docs/loop.md": "",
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
    (TRACE, OTHER + "\n", "", "traceability.md にない要件"),
    (NFR, "| A.34 | 可用性 | 項目 | 対象外 | - | - | 内容 |\n", "", "中項目が"),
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


@pytest.mark.parametrize("old,new,message", [
    ("| 対象 |", "| 対象 | 対象 |", "列の数"),
    ("| 対象 |", "|", "列の数"),
    (NFR_ROW, NFR_ROW[1:], "列の数"),
    ("| A.1 |", "| A.0 |", "重複した行"),
    ("| A.1 |", "| **A.1** |", "番号を読めません"),
    ("| A.1 |", "| G.1 |", "番号を読めません"),
])
def test_unreadable_nfr_row_fails(tree, old, new, message):
    replace(tree, NFR, old, new)
    result = check(tree)
    assert result.returncode == 1
    assert message in result.stdout


@pytest.mark.parametrize("row", [NFR_ROW, NFR_ROW.replace("| A.0", "|A.0"), NFR_ROW.replace("A.0", "**A.9**")])
def test_nfr_row_outside_the_table_fails(tree, row):
    replace(tree, NFR, "## 非機能に", f"{row}\n\n## 非機能に")
    assert_refused(tree, "表の外に")


@pytest.mark.parametrize("value", ["", "-", "対象（一部）", "対象 一部", "済み"])
def test_unknown_nfr_class_fails(tree, value):
    replace(tree, NFR, "| 対象 |", f"| {value} |")
    assert_refused(tree, "の区分が")


@pytest.mark.parametrize("value", ["対象", "一部"])
def test_related_nfr_row_needs_a_reference(tree, value):
    replace(tree, NFR, "| 対象外 | - | - |", f"| {value} | 1 | - |")
    assert_refused(tree, "対応する要件、文書がありません")


@pytest.mark.parametrize("value", ["対象外", "未定", "一部", "対象"])
def test_every_nfr_class_is_accepted(tree, value):
    replace(tree, NFR, "| 対象外 | - | - |", f"| {value} | 1 | loop.md |")
    assert check(tree).returncode == 0


UNUSED_ROW = "| A.{} | 可用性 | 項目 | 対象外 | - | - |"


@pytest.mark.parametrize("kind", ["対象外", "未定"])
@pytest.mark.parametrize("references", ["REQ-001", "REQ-001, loop.md", "loop.md, REQ-001"])
@pytest.mark.parametrize("row", [1, 34])
def test_requirement_in_unused_nfr_row_fails(tree, kind, references, row):
    """ほかの「対象」の行や、関係しない要件の表での判断があっても認めない。"""
    replace(tree, NFR, UNUSED_ROW.format(row), f"| A.{row} | 可用性 | 項目 | {kind} | - | {references} |")
    assert_refused(tree, f"A.{row} は「{kind}」なので、要件を書けません: REQ-001")


def test_every_requirement_in_unused_nfr_row_is_reported(tree):
    replace(tree, NFR, UNUSED_ROW.format(1), "| A.1 | 可用性 | 項目 | 未定 | - | REQ-001, loop.md, REQ-002 |")
    assert_refused(tree, "A.1 は「未定」なので、要件を書けません")
    assert [line.rpartition(": ")[2] for line in check(tree).stdout.splitlines()] == ["REQ-001", "REQ-002"]


@pytest.mark.parametrize("kind", ["対象外", "未定"])
def test_requirement_in_unused_nfr_row_is_not_a_decision(tree, kind):
    replace(tree, NFR, "REQ-001, loop.md", "loop.md")
    replace(tree, NFR, UNUSED_ROW.format(1), f"| A.1 | 可用性 | 項目 | {kind} | - | REQ-001 |")
    result = check(tree)
    assert result.returncode == 1
    assert "決まっていません: REQ-001" in result.stdout
    assert f"A.1 は「{kind}」なので、要件を書けません: REQ-001" in result.stdout


@pytest.mark.parametrize("kind", ["対象外", "未定"])
def test_unused_nfr_row_may_refer_to_documents(tree, kind):
    replace(tree, NFR, UNUSED_ROW.format(1), f"| A.1 | 可用性 | 項目 | {kind} | - | loop.md, README.md |")
    assert check(tree).returncode == 0


@pytest.mark.parametrize("kind", ["対象", "一部"])
def test_requirement_in_related_nfr_row_is_a_decision(tree, kind):
    replace(tree, NFR, "REQ-001, loop.md", "loop.md")
    replace(tree, NFR, UNUSED_ROW.format(1), f"| A.1 | 可用性 | 項目 | {kind} | 1 | REQ-001 |")
    assert check(tree).returncode == 0


def test_undecided_row_may_have_no_reference(tree):
    replace(tree, NFR, "| 対象外 | - | - |", "| 未定 | - | - |")
    assert check(tree).returncode == 0


@pytest.mark.parametrize("value", ["", "2", "0, 2", "0 1", "0、1", "0, -", "0, 0", "0-1", "step0", "0,"])
def test_unknown_nfr_step_fails(tree, value):
    replace(tree, NFR, "| 0, 1 |", f"| {value} |")
    assert_refused(tree, "のステップが")


@pytest.mark.parametrize("value", [
    "REQ-003", "REQ-01", "REQ-001〜002", "REQ-001 loop.md", "missing.md", "evaluate.md", "LOOP.md", "../README.md", "docs/", "", "-",
])
@pytest.mark.parametrize("first", [True, False])
def test_unknown_nfr_reference_fails(tree, value, first):
    replace(tree, NFR, "docs/loop.md, README.md", f"{value}, README.md" if first else f"README.md, {value}")
    assert_refused(tree, "参照先がありません")


@pytest.mark.parametrize("row", [1, 33])
def test_every_nfr_row_is_checked(tree, row):
    old = f"| A.{row} | 可用性 | 項目 | 対象外 | - | - |"
    replace(tree, NFR, old, old[:-3] + "REQ-009 |")
    assert_refused(tree, "参照先がありません")


def test_untracked_nfr_reference_fails(tree):
    write(tree, ".gitignore", "local.md\n")
    write(tree, "docs/local.md", "")
    replace(tree, NFR, "docs/loop.md", "local.md")
    assert_refused(tree, "参照先がありません")


def add_requirement(tree, row="| REQ-003 | 要件 |"):
    replace(tree, REQUIREMENTS, "| REQ-002 | 要件 |", f"| REQ-002 | 要件 |\n{row}")


def test_new_requirement_needs_an_nfr_decision(tree):
    add_requirement(tree)
    replace(tree, TRACE, OTHER, OTHER + "\n" + OTHER.replace("REQ-002", "REQ-003"))
    assert_refused(tree, "非機能に関係するかどうかが決まっていません: REQ-003")
    replace(tree, NFR, NFR_NONE, NFR_NONE + "\n| REQ-003 | 理由 |")
    assert check(tree).returncode == 0


def test_removed_requirement_must_leave_the_unrelated_table(tree):
    replace(tree, NFR, NFR_NONE, NFR_NONE + "\n| REQ-003 | 理由 |")
    assert_refused(tree, "requirements.md にありません")


def test_requirement_in_both_places_fails(tree):
    replace(tree, NFR, "REQ-001, loop.md", "REQ-001, REQ-002, loop.md")
    assert_refused(tree, "両方にあります: REQ-002")


@pytest.mark.parametrize("text", ["REQ-002 は関係しない", "| A.0 | REQ-002 |"])
def test_mention_elsewhere_is_not_a_decision(tree, text):
    replace(tree, NFR, NFR_NONE + "\n", "")
    replace(tree, NFR, "| 内容 |", "| REQ-002 |")
    write(tree, NFR, (tree / NFR).read_text(encoding="utf-8") + f"\n注記 {text}\n")
    assert_refused(tree, "決まっていません: REQ-002")


@pytest.mark.parametrize("reason", ["", "-", "--", "—", "ー", "。", "なし", "なし。", "未定", "TBD", "&nbsp;", "`-`", "\u200b", "_"])
def test_unrelated_requirement_needs_a_reason(tree, reason):
    replace(tree, NFR, "| 理由 |\n|---|---|\n| REQ-002 | 理由 |", f"| 理由 |\n|---|---|\n| REQ-002 | {reason} |")
    assert_refused(tree, "理由がありません")


@pytest.mark.parametrize("row", ["|REQ-002|理由|", "| REQ-002 | 理由 | 理由 |", NFR_NONE + "\n" + NFR_NONE])
def test_rows_of_unrelated_table_are_read_strictly(tree, row):
    replace(tree, NFR, NFR_NONE, row)
    assert check(tree).returncode == (0 if row == "|REQ-002|理由|" else 1)


def test_missing_unrelated_table_fails(tree):
    replace(tree, NFR, "| 要件 | 理由 |\n|---|---|\n" + NFR_NONE, "")
    result = check(tree)
    assert result.returncode == 1
    assert "見出しの表が 1 つではありません" in result.stdout


@pytest.mark.parametrize("row", [
    "| REQ-003 | 要件 |", "|REQ-003 | 要件 |", "|  REQ-003 | 要件 |", "|\tREQ-003 | 要件 |", "  | REQ-003| 要件 |",
])
def test_readable_requirement_row_is_counted(tree, row):
    add_requirement(tree, row)
    result = check(tree)
    assert "traceability.md にない要件: REQ-003" in result.stdout
    assert "決まっていません: REQ-003" in result.stdout


# ID と読める文字のない行は、要件の表の中でだけ拒否する
WITHOUT_ID = ["| NFR-003 | 要件 |", "| 新規 | 要件 |", "|  | 要件 |", "| &#82;EQ-003 | 要件 |"]
MALFORMED = [
    "REQ-003 | 要件", "| **REQ-003** | 要件 |", "| REQ-003、004 | 要件 |", "| `REQ-003` | 要件 |", "| [REQ-003](x) | 要件 |",
    "| ~~REQ-003~~ | 要件 |", "| _REQ-003_ | 要件 |", "| \\REQ-003 | 要件 |", "| REQ\\-003 | 要件 |",
    "| REQ\u2011003 | 要件 |", "| ＲＥＱ-003 | 要件 |", "| REQ-００３ | 要件 |", "| \u200bREQ-003 | 要件 |", "| req-003 | 要件 |",
    "| REQ 003 | 要件 |", "| REQ_003 | 要件 |", "| 要件 REQ-003 | 要件 |",
    "| 要件 | REQ-003 |", "> | REQ-003 | 要件 |", "- REQ-003: 要件", "REQ-003: 要件",
]


@pytest.mark.parametrize("row", [*MALFORMED, *("\n" + row for row in MALFORMED), *WITHOUT_ID])
def test_malformed_requirement_row_is_never_ignored(tree, row):
    add_requirement(tree, row)
    assert_refused(tree, "要件の行を読めません")


@pytest.mark.parametrize("text", ["REQ-001 は `a|b` を返す", "| 段階 | 要件 |\n|---|---|\n| REQ-001 | 補足 |", "REQ-001 の補足"])
def test_mention_of_known_requirement_passes(tree, text):
    write(tree, REQUIREMENTS, (tree / REQUIREMENTS).read_text(encoding="utf-8") + f"\n{text}\n")
    assert check(tree).returncode == 0


@pytest.mark.parametrize("text", [
    "```\n<!--\n```", "`<!--`", "\\<!--", "<!-->", "```x```", "~~~", "<div hidden>", "</div>", "<?x", "    | REQ-001 | 理由 |",
    "\t| REQ-001 | 理由 |",
])
@pytest.mark.parametrize("name", [REQUIREMENTS, TRACE, NFR])
def test_markup_that_can_hide_a_table_fails(tree, name, text):
    write(tree, name, (tree / name).read_text(encoding="utf-8") + f"\n{text}\n")
    result = check(tree)
    assert result.returncode == 1
    assert "使えない書き方" in result.stdout


def test_duplicate_requirement_fails(tree):
    add_requirement(tree, "| REQ-002 | 別の要件 |")
    assert_refused(tree, "requirements.md に、重複した要件")


@pytest.mark.parametrize("name", [TRACE, README, NFR])
def test_row_in_place_of_separator_fails(tree, name):
    text = (tree / name).read_text(encoding="utf-8").split("\n")
    index = next(i for i, line in enumerate(text) if line.startswith("|---"))
    text[index] = text[index + 1]
    write(tree, name, "\n".join(text))
    result = check(tree)
    assert result.returncode == 1
    assert "区切りの行" in result.stdout


@pytest.mark.parametrize("separator", ["|---|", "| |", "|:|:|:|:|:|:|:|", "|---|---|---|---|---|---|---|---|", "|-:-|---|---|---|---|---|---|"])
def test_wrong_separator_fails(tree, separator):
    replace(tree, NFR, "|---|---|---|---|---|---|---|", separator)
    assert_refused(tree, "区切りの行")


def test_aligned_separator_passes(tree):
    replace(tree, NFR, "|---|---|---|---|---|---|---|", "| :---: |:--|--:|---|---| - |---|")
    assert check(tree).returncode == 0


@pytest.mark.parametrize("old,new,message", [
    ("対象外 | - | -", "済み | - | -", "の区分が"),
    ("対象外 | - | -", "対象外 | 9 | -", "のステップが"),
    ("| A.34 |", "| A.1x |", "番号を読めません"),
    ("| A.34 |", "| A.1.1 |", "番号を読めません"),
])
def test_last_nfr_row_is_checked(tree, old, new, message):
    row = "| A.34 | 可用性 | 項目 | 対象外 | - | - | 内容 |"
    replace(tree, NFR, row, row.replace(old, new))
    assert_refused(tree, message)


def test_every_reason_is_checked(tree):
    replace(tree, NFR, "REQ-001, loop.md", "loop.md")
    replace(tree, NFR, NFR_NONE, NFR_NONE + "\n| REQ-001 | - |")
    assert_refused(tree, "理由がありません")


def test_requirement_row_outside_the_nfr_tables_fails(tree):
    write(tree, NFR, (tree / NFR).read_text(encoding="utf-8") + "\n| 要件 | メモ |\n|---|---|\n| REQ-001 | メモ |\n")
    assert_refused(tree, "表の外に")
