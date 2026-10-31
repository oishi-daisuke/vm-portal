#!/usr/bin/env python3
"""同梱ファイルが記録と一致することを検査し、SBOM に統合する。"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "sbom" / "vendored.json"


def tree_hash(path):
    """相対パスと内容から、ディレクトリ全体のハッシュを求める。"""
    digest = hashlib.sha256()
    # OS によって並び順が変わらないよう、パスの文字列で並べる
    files = {file.relative_to(path).as_posix(): file for file in path.rglob("*") if file.is_file()}
    for name in sorted(files):
        digest.update(name.encode() + b"\0")
        digest.update(hashlib.sha256(files[name].read_bytes()).digest())
    return digest.hexdigest()


def merge(components, sbom_path):
    sbom = json.loads(Path(sbom_path).read_text(encoding="utf-8"))
    for component in components:
        sbom["components"].append({
            "type": "library",
            "name": component["name"],
            "version": component["version"],
            "licenses": [{"license": {"id": component["license"]}}],
            "hashes": [{"alg": "SHA-256", "content": component["sha256"]}],
            "externalReferences": [{"type": "vcs", "url": component["upstream"]}],
        })
    Path(sbom_path).write_text(json.dumps(sbom, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--merge", help="同梱ファイルを追記する SBOM")
    args = parser.parse_args()
    components = json.loads(MANIFEST.read_text(encoding="utf-8"))["components"]
    errors = [
        f"同梱ファイルが記録と異なります: {component['name']}"
        for component in components
        if tree_hash(ROOT / component["path"]) != component["sha256"]
    ]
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
