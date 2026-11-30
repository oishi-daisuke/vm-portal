#!/usr/bin/env python3
"""設計文書の対応関係と、公開してはならない情報の混入を検査する。"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
NFR_ROWS = 35
# 実装の列で、省略してよいフォルダ
SOURCE_DIR = "src/vm_portal/"
# 列は、要件、設計、実装、単体、契約、E2E、認可、漏えい、状態
TRACE_COLUMNS = 9
STATUSES = ("未着手", "実装中", "合格", "見送り")
# マトリクスのステップの status に合う、README の状態の書き出し
APPROVED_STEP = ("検証環境で確認済み", "実装中")
UNAPPROVED_STEP = ("設計中",)
PRIVATE_IP = re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)(?:\.\d{1,3}){2,3}\b")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def read(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


def table_ids(text):
    return set(re.findall(r"^\| (REQ-\d+) ", text, re.M))


def check_requirements():
    errors = []
    required = table_ids(read("docs/requirements.md"))
    traced = table_ids(read("docs/traceability.md"))
    matrix = set(re.findall(r"REQ-\d+", read("docs/permission-matrix.yaml")))
    errors += [f"traceability.md にない要件: {i}" for i in sorted(required - traced)]
    errors += [f"requirements.md にない要件（traceability.md）: {i}" for i in sorted(traced - required)]
    errors += [f"requirements.md にない要件（permission-matrix.yaml）: {i}" for i in sorted(matrix - required)]
    return errors


def tracked_files():
    """git が追跡するファイル。大文字と小文字の違いや、手元だけのファイルを見逃さない。"""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode("utf-8")
    return {name for name in listed.split("\0") if name and (ROOT / name).is_file()}


def cells(row):
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def items(cell):
    return [item.strip() for item in cell.split(",")]


def path_exists(path, files):
    """リポジトリのルートか src/vm_portal/ からのパス。フォルダは / で終える。"""
    if not path:
        return False
    for candidate in (path, SOURCE_DIR + path):
        if candidate in files:
            return True
        if candidate.endswith("/") and any(name.startswith(candidate) for name in files):
            return True
    return False


def check_traceability():
    errors = []
    files = tracked_files()
    tests = {
        name for name in files
        if re.fullmatch(r"tests/(?:.+/)?(?:test_[^/]*|[^/]*_test)\.py", name)
    }
    stems = {Path(name).stem for name in tests}
    unit_stems = {Path(name).stem for name in tests if name.startswith("tests/unit/")}
    referenced = set()
    text = read("docs/traceability.md")
    for line in re.findall(r"^\| REQ-\d+ .*$", text, re.M):
        row = cells(line)
        if len(row) != TRACE_COLUMNS:
            errors.append(f"traceability.md の列の数が {TRACE_COLUMNS} ではありません: {row[0]}")
            continue
        requirement, implementation, columns, status = row[0], row[2], row[3:8], row[8]
        if status not in STATUSES:
            errors.append(f"traceability.md の状態が決めた値ではありません: {requirement} の {status!r}")
        if implementation != "-":
            errors += [
                f"実装のパスがありません: {requirement} の {path!r}"
                for path in items(implementation) if not path_exists(path, files)
            ]
        for column in columns:
            for name in items(column):
                if name == "-":
                    if status == "合格":
                        errors.append(f"「合格」なのに、未作成（-）のテストがあります: {requirement}")
                elif name in stems:
                    referenced.add(name)
                elif name not in ("n/a", "CI"):
                    errors.append(f"テストのファイルがありません: {requirement} の {name!r}")
    # 要件に対応しないテスト。scripts/ の道具の単体テストに限る
    for name, target in re.findall(r"^\| (test_\w+) \| ([^|]*?) \|$", text, re.M):
        referenced.add(name)
        if name not in unit_stems:
            errors.append(f"要件に対応しないテストに、tests/unit/ のファイルがありません: {name}")
        if not (target.startswith("scripts/") and target in files):
            errors.append(f"要件に対応しないテストの対象が、scripts/ のファイルではありません: {target}")
    errors += [
        f"traceability.md から参照されていないテスト: {name}"
        for name in sorted(tests) if Path(name).stem not in referenced
    ]
    return errors


def check_steps():
    """README のステップの表を、マトリクスの status と比べる。CI は依存関係の導入前に動かすので、YAML は行で読む。"""
    block = re.search(
        r"^status:[ \t]*\n((?:[ \t]+.*\n|[ \t]*\n|#.*\n)*)", read("docs/permission-matrix.yaml"), re.M
    )
    matrix = re.findall(r"^[ \t]+step(\d+):[ \t]*[\"']?(\w+)", block.group(1), re.M) if block else []
    if not matrix:
        return ["permission-matrix.yaml の status を読めません"]
    section = re.search(r"^## 段階\n(.*?)(?=^## |\Z)", read("README.md"), re.M | re.S)
    rows = [cells(line) for line in re.findall(r"^\| \d+ \|.*$", section.group(1), re.M)] if section else []
    if sorted(row[0] for row in rows) != sorted(step for step, _ in matrix):
        return ["README.md のステップの一覧が、permission-matrix.yaml と違います"]
    status = dict(matrix)
    errors = []
    for row in rows:
        value = status[row[0]]
        allowed = APPROVED_STEP if value == "approved" else UNAPPROVED_STEP
        if not row[-1].startswith(allowed):
            errors.append(f"README.md のステップ {row[0]} の状態が、permission-matrix.yaml の {value} と矛盾します")
    return errors


def check_nfr():
    rows = re.findall(r"^\| ([A-F]\.\d+) ", read("docs/nfr-grade-mapping.md"), re.M)
    errors = []
    if len(rows) != NFR_ROWS:
        errors.append(f"非機能要求グレードの中項目が {NFR_ROWS} 行ではありません: {len(rows)} 行")
    if len(rows) != len(set(rows)):
        errors.append("非機能要求グレードの番号が重複しています")
    return errors


def check_secrets():
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.split(b"\0")
    errors = []
    for name in filter(None, (item.decode() for item in listed)):
        if name == ".env":
            errors.append(".env が追跡されています")
            continue
        path = ROOT / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if PRIVATE_IP.search(text):
            errors.append(f"プライベート IP があります: {name}")
        if PRIVATE_KEY.search(text):
            errors.append(f"秘密鍵があります: {name}")
    return errors


def main():
    errors = check_requirements() + check_traceability() + check_steps() + check_nfr() + check_secrets()
    for error in errors:
        print(f"NG: {error}")
    if errors:
        return 1
    print("OK: 文書の対応関係と公開情報の検査に合格しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
