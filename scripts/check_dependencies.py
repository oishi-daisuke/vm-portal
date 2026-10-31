#!/usr/bin/env python3
"""SBOM の依存関係が一覧と一致し、ライセンスが基準に合うことを検査する。"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = {
    "MIT", "MIT-0", "BSD-2-Clause", "BSD-3-Clause", "0BSD", "Apache-2.0", "ISC", "PSF-2.0", "Python-2.0",
    "MPL-2.0",  # 改変せずに使う条件で利用可
}
CLASSIFIERS = {
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: BSD License": "BSD-3-Clause",
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
}
# 仮想環境に最初から入るため、ロックの対象にしない
IGNORED = {"pip", "setuptools", "wheel"}
RUNTIME = "実行時"


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def license_ok(entry):
    if "expression" in entry:
        # OR はどれか1つ、AND はすべてが基準に合う必要がある
        return any(
            all(term.strip() in ALLOWED for term in re.split(r"\s+AND\s+", choice))
            for choice in re.split(r"\s+OR\s+", entry["expression"])
        )
    license_ = entry["license"]
    return (license_.get("id") or CLASSIFIERS.get(license_.get("name"))) in ALLOWED


def parse_list(text):
    """docs/dependencies.md の表を {正規化した名前: (バージョン, 種別)} にする。"""
    rows = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 7 and cells[0] not in ("名前", "---"):
            rows[normalize(cells[0])] = (cells[1], cells[3])
    return rows


def check_sbom(path, listed, runtime):
    errors = []
    names = set()
    for component in json.loads(Path(path).read_text(encoding="utf-8"))["components"]:
        name, version = normalize(component["name"]), component["version"]
        if name in IGNORED:
            continue
        names.add(name)
        licenses = component.get("licenses", [])
        if not licenses or not all(license_ok(entry) for entry in licenses):
            errors.append(f"ライセンスが基準外です: {name} {version}")
        if name not in listed:
            errors.append(f"docs/dependencies.md にありません: {name}")
        elif listed[name][0] != version:
            errors.append(f"バージョンが一覧と異なります: {name} {version}（一覧: {listed[name][0]}）")
        elif runtime and listed[name][1] != RUNTIME:
            errors.append(f"種別が実行時ではありません: {name}")
    return errors, names


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--dev", required=True)
    args = parser.parse_args()
    listed = parse_list((ROOT / "docs" / "dependencies.md").read_text(encoding="utf-8"))
    errors, seen = check_sbom(args.runtime, listed, runtime=True)
    dev_errors, dev_seen = check_sbom(args.dev, listed, runtime=False)
    errors += dev_errors
    # GitHub Actions と同梱ファイルは Python の SBOM に現れない
    packages = {name for name, (_, kind) in listed.items() if kind in (RUNTIME, "開発時") and "/" not in name}
    errors += [f"SBOM にない依存が一覧にあります: {name}" for name in sorted(packages - seen - dev_seen)]
    for error in sorted(set(errors)):
        print(f"NG: {error}")
    if errors:
        return 1
    print(f"OK: {len(seen | dev_seen)} 件の依存関係が一覧とライセンスの基準に合っています")
    return 0


if __name__ == "__main__":
    sys.exit(main())
