#!/usr/bin/env python3
"""設計文書の対応関係と、公開してはならない情報の混入を検査する。"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
NFR_ROWS = 35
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
    errors = check_requirements() + check_nfr() + check_secrets()
    for error in errors:
        print(f"NG: {error}")
    if errors:
        return 1
    print("OK: 文書の対応関係と公開情報の検査に合格しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
