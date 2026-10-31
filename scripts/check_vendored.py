#!/usr/bin/env python3
"""同梱ファイルが記録と一致し、基準に合うことを検査して、SBOM に統合する。"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

from check_dependencies import license_ok, normalize, parse_list

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
STATIC = "src/vm_portal/static"
# 同梱の記録がなくてもよい、このプロジェクト自身のファイル
OWN_STATIC_FILES = {
    "app.js", "console.html", "console.js", "desktop.html", "desktop.js", "index.html", "protection.js", "style.css",
}


def tree_hash(path):
    """相対パスと内容から、ディレクトリ全体のハッシュを求める。"""
    digest = hashlib.sha256()
    # OS によって並び順が変わらないよう、パスの文字列で並べる
    files = {file.relative_to(path).as_posix(): file for file in path.rglob("*") if file.is_file()}
    for name in sorted(files):
        digest.update(name.encode() + b"\0")
        digest.update(hashlib.sha256(files[name].read_bytes()).digest())
    return digest.hexdigest()


def check(root):
    """(エラーの一覧, 記録された同梱物) を返す。"""
    components = json.loads((root / "sbom" / "vendored.json").read_text(encoding="utf-8"))["components"]
    errors = []
    if not components:
        errors.append("同梱ファイルの記録が空です")
    listed = parse_list((root / "docs" / "dependencies.md").read_text(encoding="utf-8"))
    recorded = []
    for component in components:
        name = component["name"]
        path = root / component["path"]
        recorded.append(path)
        if listed.get(normalize(name), (None,))[0] != component["version"]:
            errors.append(f"docs/dependencies.md の一覧と一致しません: {name} {component['version']}")
        if not path.is_dir() or tree_hash(path) != component["sha256"]:
            errors.append(f"同梱ファイルが記録と異なります: {name}")
        if not license_ok({"expression": component["license"]}):
            errors.append(f"ライセンスが基準外です: {name} {component['license']}")
    static = root / STATIC
    for file in (p for p in static.rglob("*") if p.is_file()):
        if file.parent == static and file.name in OWN_STATIC_FILES:
            continue
        if not any(path in file.parents for path in recorded):
            errors.append(f"記録のないファイルがあります: {file.relative_to(root).as_posix()}")
    return errors, components


def merge(components, sbom_path):
    sbom = json.loads(Path(sbom_path).read_text(encoding="utf-8"))
    for component in components:
        sbom["components"].append({
            "type": "library",
            "name": component["name"],
            "version": component["version"],
            "licenses": [{"expression": component["license"]}],
            "hashes": [{"alg": "SHA-256", "content": component["sha256"]}],
            "externalReferences": [{"type": "vcs", "url": component["upstream"]}],
        })
    Path(sbom_path).write_text(json.dumps(sbom, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--merge", help="同梱ファイルを追記する SBOM")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="検査するリポジトリ")
    args = parser.parse_args()
    errors, components = check(args.root)
    for error in errors:
        print(f"NG: {error}")
    if errors:
        return 1
    if args.merge:
        merge(components, args.merge)
    print(f"OK: 同梱ファイル {len(components)} 件が記録と一致しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
