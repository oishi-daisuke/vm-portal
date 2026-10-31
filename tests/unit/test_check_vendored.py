import json
import subprocess
import sys

import pytest

from vm_portal.config import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "check_vendored.py"
STATIC = "src/vm_portal/static"


def run_check(root):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True, text=True, encoding="utf-8", env={"PYTHONIOENCODING": "utf-8", "SYSTEMROOT": ""},
    )


@pytest.fixture
def tree(tmp_path):
    """同梱ファイル1つだけの小さなリポジトリを作る。"""
    sys.path.insert(0, str(SCRIPT.parent))
    from check_vendored import tree_hash

    vendored = tmp_path / STATIC / "lib"
    vendored.mkdir(parents=True)
    (vendored / "lib.js").write_text("// lib", encoding="utf-8")
    (tmp_path / "sbom").mkdir()
    manifest = {"components": [{
        "name": "lib", "version": "1.0", "license": "MIT", "upstream": "https://example.invalid/lib",
        "path": f"{STATIC}/lib", "sha256": tree_hash(vendored),
    }]}
    (tmp_path / "sbom" / "vendored.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "dependencies.md").write_text(
        "| lib | 1.0 | 画面 | 同梱 | MIT | 理由 | #1 |\n", encoding="utf-8",
    )
    return tmp_path, manifest


def write_manifest(root, manifest):
    (root / "sbom" / "vendored.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_repository_passes():
    assert run_check(REPO_ROOT).returncode == 0


def test_valid_tree_passes(tree):
    assert run_check(tree[0]).returncode == 0


def test_rejected_license_fails(tree):
    root, manifest = tree
    manifest["components"][0]["license"] = "GPL-3.0-only"
    write_manifest(root, manifest)
    assert run_check(root).returncode == 1


def test_modified_file_fails(tree):
    root, _ = tree
    (root / STATIC / "lib" / "lib.js").write_text("// changed", encoding="utf-8")
    assert run_check(root).returncode == 1


@pytest.mark.parametrize("name", ["evil.min.js", "thirdparty/lib.js"])
def test_unrecorded_static_file_fails(tree, name):
    root, _ = tree
    path = root / STATIC / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// unknown", encoding="utf-8")
    assert run_check(root).returncode == 1


def test_version_or_component_not_in_list_fails(tree):
    root, manifest = tree
    manifest["components"][0]["version"] = "0.0.1"
    write_manifest(root, manifest)
    assert run_check(root).returncode == 1
    manifest["components"][0].update(version="1.0", name="other")
    write_manifest(root, manifest)
    assert run_check(root).returncode == 1


def test_empty_manifest_fails(tree):
    root, _ = tree
    write_manifest(root, {"components": []})
    assert run_check(root).returncode == 1
