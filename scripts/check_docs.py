#!/usr/bin/env python3
"""設計文書の対応関係と、公開してはならない情報の混入を検査する。"""
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
NFR = "docs/nfr-grade-mapping.md"
NFR_ROWS = 35
NFR_HEADER = "| 番号 | 大項目 | 中項目 | 区分 | ステップ | 対応する要件、文書 | 現時点の内容 |"
UNRELATED_HEADER = "| 要件 | 理由 |"
# 対応する要件か文書が要る区分
NFR_RELATED = ("対象", "一部")
# 要件を書けない区分。書けると、関係しない理由を書かずに判断済みにできる
NFR_UNUSED = ("対象外", "未定")
NFR_KINDS = (*NFR_RELATED, *NFR_UNUSED)
# 実装の列で、省略してよいフォルダ
SOURCE_DIR = "src/vm_portal/"
TRACE_HEADER = "| 要件 | 設計（権限マトリクス、設計書） | 実装 | 単体 | 契約 | E2E | 認可 | 漏えい | 状態 |"
TOOL_HEADER = "| テスト | 対象 |"
STEP_HEADER = "| ステップ | 利用者ができること | 状態 |"
STATUSES = ("未着手", "実装中", "合格", "見送り")
# マトリクスのステップの status に合う、README の状態。続きは「（」か「。」の後に書く
APPROVED_STEP = ("検証環境で確認済み", "実装中")
UNAPPROVED_STEP = ("設計中",)
PRIVATE_IP = re.compile(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)(?:\.\d{1,3}){2,3}\b")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def read(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


def requirement_ids():
    """要件の ID の一覧と違反を返す。行を見逃すと、その要件のほかの検査がすべて抜けるので、読めない行を拒否する。"""
    name = "docs/requirements.md"
    ids, errors, in_table = [], [], False
    text = read(name)
    for line in map(str.strip, text.split("\n")):
        if not line:
            in_table = False
        elif re.match(r"\|\s*ID\s*\|", line):
            in_table = True
        elif in_table and not re.fullmatch(r"\|[-:|\s]+\|", line):
            match = re.match(r"\|\s*(REQ-[0-9]+)\s*\|", line)
            if not match:
                errors.append(f"requirements.md の要件の行を読めません: {line}")
            elif match[1] in ids:
                errors.append(f"requirements.md に、重複した要件があります: {match[1]}")
            else:
                ids.append(match[1])
    # 表の外や別の列に書いた要件、全角や飾りで形を変えた ID も見逃さない
    for token in re.findall(r"REQ[\W_]*\d+", unicodedata.normalize("NFKC", text), re.I):
        if token not in ids:
            errors.append(f"requirements.md の要件の行を読めません。要件の表にない ID があります: {token!r}")
    return ids, errors


def check_markup():
    """表を隠せる書き方を拒否する。GitHub の表示を正確に再現できないので、使わないことにする。"""
    return [
        f"{name} に、使えない書き方（HTML、コメント、コードブロック、字下げした表）があります: {line.strip()}"
        for name in ("docs/requirements.md", "docs/traceability.md", NFR)
        for line in read(name).split("\n")
        if re.search(r"<[A-Za-z/!?]|```|~~~|^(?: {4}|\t)\s*\|", line)
    ]


def check_requirements():
    ids, errors = requirement_ids()
    required = set(ids)
    traced = {row[0] for row in read_table("docs/traceability.md", TRACE_HEADER)[0]}
    matrix = set(re.findall(r"REQ-\d+", read("docs/permission-matrix.yaml")))
    errors += [f"traceability.md にない要件: {i}" for i in sorted(required - traced)]
    errors += [f"requirements.md にない要件（traceability.md）: {i}" for i in sorted(traced - required)]
    errors += [f"requirements.md にない要件（permission-matrix.yaml）: {i}" for i in sorted(matrix - required)]
    return errors


def visible(text):
    """表示されない部分（コメントとコードブロック）を除く。"""
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)
    return re.sub(r"^ {0,3}(```|~~~).*?(?:^ {0,3}\1[^\n]*$|\Z)", "", text, flags=re.M | re.S)


def read_table(name, header):
    """見出しの行が一致する表を読み、行のセル、表の外の行、違反を返す。読めない行は見逃さずに違反にする。"""
    lines = [line.strip() for line in visible(read(name)).split("\n")]
    if lines.count(header) != 1:
        return [], lines, [f"{name} に、次の見出しの表が 1 つではありません: {header}"]
    start = lines.index(header)
    end = next((i for i in range(start, len(lines)) if not lines[i]), len(lines))
    rows, errors = [], []
    separator = r"\|(?:\s*:?-+:?\s*\|){%d}" % (header.count("|") - 1)
    if not re.fullmatch(separator, lines[start + 1] if start + 1 < len(lines) else ""):
        errors.append(f"{name} の表に、区切りの行がありません: {header}")
    for line in lines[start + 2:end]:
        row = [cell.strip() for cell in line[1:-1].split("|")]
        if not (line.startswith("|") and line.endswith("|") and line.count("|") == header.count("|")):
            errors.append(f"{name} の表に、列の数か書式が違う行があります: {line}")
        elif row[0] in [other[0] for other in rows]:
            errors.append(f"{name} の表に、重複した行があります: {row[0]}")
        else:
            rows.append(row)
    return rows, lines[:start] + lines[end:], errors


def tracked_files():
    """git が追跡するファイル。大文字と小文字の違いや、手元だけのファイルを見逃さない。"""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode("utf-8")
    return {name for name in listed.split("\0") if name and (ROOT / name).is_file()}


def items(cell):
    return [item.strip() for item in cell.split(",")]


def path_exists(path, files):
    """リポジトリのルートか src/vm_portal/ からのパス。フォルダは / で終える。"""
    return bool(path) and any(
        candidate in files or (candidate.endswith("/") and any(name.startswith(candidate) for name in files))
        for candidate in (path, SOURCE_DIR + path)
    )


def check_traceability():
    files = tracked_files()
    tests = sorted(
        name for name in files if re.fullmatch(r"tests/(?:.+/)?(?:test_[^/]*|[^/]*_test)\.py", name)
    )
    stems = [Path(name).stem for name in tests]
    unit_stems = {Path(name).stem for name in tests if name.startswith("tests/unit/")}
    rows, outside, errors = read_table("docs/traceability.md", TRACE_HEADER)
    errors += [
        f"traceability.md の表の外に、要件の行があります: {line}"
        for line in outside if re.match(r"[|\s*]*REQ-\d+[\s*]*\|", line)
    ]
    referenced = set()
    for requirement, _, implementation, *columns, status in rows:
        if not re.fullmatch(r"REQ-\d+", requirement):
            errors.append(f"traceability.md の要件 ID を読めません: {requirement!r}")
        if status not in STATUSES:
            errors.append(f"traceability.md の状態が決めた値ではありません: {requirement} の {status!r}")
        if implementation != "-":
            errors += [
                f"実装のパスがありません: {requirement} の {path!r}"
                for path in items(implementation) if not path_exists(path, files)
            ]
        names = [name for column in columns for name in items(column)]
        if status == "合格" and "-" in [implementation, *names]:
            errors.append(f"「合格」なのに、未実装か未作成（-）があります: {requirement}")
        errors += [
            f"テストのファイルがありません: {requirement} の {name!r}"
            for name in names if name not in stems and name not in ("-", "n/a", "CI")
        ]
        referenced.update(names)
    tools, _, tool_errors = read_table("docs/traceability.md", TOOL_HEADER)
    errors += tool_errors
    for name, target in tools:
        referenced.add(name)
        if name not in unit_stems:
            errors.append(f"要件に対応しないテストに、tests/unit/ のファイルがありません: {name}")
        # 名前の対応を固定し、ポータルのテストをこの表に逃がせないようにする
        if target not in files or target != f"scripts/{name[len('test_'):]}.py":
            errors.append(f"要件に対応しないテストの対象が、同じ名前の scripts/ のファイルではありません: {target}")
    errors += [f"traceability.md から参照されていないテスト: {name}" for name in tests if Path(name).stem not in referenced]
    errors += [f"同じ名前のテストのファイルがあります: {name}" for name in sorted(set(stems)) if stems.count(name) > 1]
    return errors


def matrix_steps():
    """マトリクスのステップの status。CI は依存関係の導入前に動かすので、YAML を使わず、読めない書き方を拒否する。"""
    lines = read("docs/permission-matrix.yaml").split("\n")
    starts = [i for i, line in enumerate(lines) if re.match(r"[\"']?status\b", line)]
    if len(starts) != 1 or not re.fullmatch(r"status:\s*(?:#.*)?", lines[starts[0]]):
        return {}
    result = {}
    for line in lines[starts[0] + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            break
        entry = re.fullmatch(r"  (\w+): +([\"']?)(\w+)\2\s*(?:\s#.*)?", line)
        if not entry or entry[1] in result:
            return {}
        result[entry[1]] = entry[3]
    return {key[len("step"):]: value for key, value in result.items() if key.startswith("step")}


def check_steps():
    """README のステップの表を、マトリクスの status と比べる。"""
    matrix = matrix_steps()
    if not matrix:
        return ["permission-matrix.yaml の status を読めません"]
    rows, _, errors = read_table("README.md", STEP_HEADER)
    if not errors and sorted(row[0] for row in rows) != sorted(matrix):
        return ["README.md のステップの一覧が、permission-matrix.yaml と違います"]
    for step, _, state in rows:
        value = matrix.get(step)
        allowed = APPROVED_STEP if value == "approved" else UNAPPROVED_STEP
        # 「確認済みではない」のような続きを、同じ状態とみなさない
        if re.split("[（。]", state)[0] not in allowed:
            errors.append(f"README.md のステップ {step} の状態が、permission-matrix.yaml の {value} と矛盾します")
    return errors


def check_nfr():
    files = tracked_files()
    required = set(requirement_ids()[0])
    steps = set(matrix_steps())
    rows, outside, errors = read_table(NFR, NFR_HEADER)
    unrelated, others, table_errors = read_table(NFR, UNRELATED_HEADER)
    errors += table_errors
    errors += [
        f"{NFR} の表の外に、中項目か要件の行があります: {line}"
        for line in outside if line in others and re.match(r"[|\s*]*(?:[A-F]\.|REQ-)\d+[\s*]*\|", line)
    ]
    if len(rows) != NFR_ROWS:
        errors.append(f"非機能要求グレードの中項目が {NFR_ROWS} 行ではありません: {len(rows)} 行")
    related = set()
    for number, _, _, kind, step, references, _ in rows:
        if not re.fullmatch(r"[A-F]\.\d+", number):
            errors.append(f"非機能要求グレードの番号を読めません: {number!r}")
        if kind not in NFR_KINDS:
            errors.append(f"{number} の区分が決めた値ではありません: {kind!r}")
        # マトリクスを読めないことは check_steps が報告する
        if steps and step != "-" and (not set(items(step)) <= steps or len(items(step)) != len(set(items(step)))):
            errors.append(f"{number} のステップが、permission-matrix.yaml のステップの一覧ではありません: {step!r}")
        if references == "-":
            if kind in NFR_RELATED:
                errors.append(f"{number} は「{kind}」なのに、対応する要件、文書がありません")
            continue
        for name in items(references):
            if name in required and kind in NFR_UNUSED:
                errors.append(f"{number} は「{kind}」なので、要件を書けません: {name}")
            elif name in required:
                related.add(name)
            # 文書は、リポジトリのルートからのパスか、先頭の docs/ を省いたパス
            elif name not in files and "docs/" + name not in files:
                errors.append(f"{number} の参照先がありません: {name!r}")
    for requirement, reason in unrelated:
        if requirement not in required:
            errors.append(f"非機能に関係しない要件が、requirements.md にありません: {requirement!r}")
        if re.sub(r"&\w+;|\W|[ー_]", "", reason) in ("", "なし", "未定", "TBD"):
            errors.append(f"非機能に関係しない要件の理由がありません: {requirement}")
    excluded = {row[0] for row in unrelated}
    errors += [f"非機能の対応表と、関係しない要件の表の両方にあります: {i}" for i in sorted(related & excluded)]
    errors += [f"非機能に関係するかどうかが決まっていません: {i}" for i in sorted(required - related - excluded)]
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
    errors = check_markup() + check_requirements() + check_traceability() + check_steps() + check_nfr() + check_secrets()
    for error in errors:
        print(f"NG: {error}")
    if errors:
        return 1
    print("OK: 文書の対応関係と公開情報の検査に合格しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
