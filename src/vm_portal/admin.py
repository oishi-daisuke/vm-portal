"""管理者用 CLI。テナント、利用者、VM の所有権を登録する。"""
import argparse
import getpass
import os
import sys

from . import auth
from .config import REPO_ROOT
from .db import Database
from .matrix import load_matrix


def _read_password(from_stdin):
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return getpass.getpass("パスワード: ")


def _tenant_id(db, name):
    tenant_id = db.tenant_id(name)
    if tenant_id is None:
        raise SystemExit(f"テナントがありません: {name}")
    return tenant_id


def _parser():
    parser = argparse.ArgumentParser(prog="python -m vm_portal.admin")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tenant-add").add_argument("name")
    user = commands.add_parser("user-add")
    user.add_argument("username")
    user.add_argument("--tenant", required=True)
    user.add_argument("--role", action="append", default=[])
    user.add_argument("--password-stdin", action="store_true")
    commands.add_parser("user-disable").add_argument("username")
    commands.add_parser("user-enable").add_argument("username")
    commands.add_parser("user-delete").add_argument("username")
    commands.add_parser("tenant-delete").add_argument("name")
    assign = commands.add_parser("vm-assign")
    assign.add_argument("vmid", type=int)
    assign.add_argument("--tenant", required=True)
    commands.add_parser("vm-unassign").add_argument("vmid", type=int)
    return parser


def run(argv, db, matrix):
    args = _parser().parse_args(argv)
    match args.command:
        case "tenant-add":
            db.add_tenant(args.name)
            target = args.name
        case "user-add":
            unknown = set(args.role) - set(matrix.roles)
            if unknown:
                raise SystemExit(f"未定義のロールです: {sorted(unknown)}")
            tenant_id = _tenant_id(db, args.tenant)
            password = _read_password(args.password_stdin)
            if len(password) < 12:
                raise SystemExit("パスワードは12文字以上にしてください")
            db.add_user(args.username, auth.hash_password(password), tenant_id, args.role)
            target = args.username
        case "user-disable" | "user-enable":
            db.set_user_enabled(args.username, args.command == "user-enable")
            target = args.username
        case "user-delete":
            db.delete_user(args.username)
            target = args.username
        case "tenant-delete":
            # 利用者か VM が残っていれば、外部キーの制約で失敗する
            db.delete_tenant(args.name)
            target = args.name
        case "vm-assign":
            db.assign_vm(args.vmid, _tenant_id(db, args.tenant))
            target = f"vm:{args.vmid}"
        case "vm-unassign":
            db.unassign_vm(args.vmid)
            target = f"vm:{args.vmid}"
    db.audit("cli", args.command, "ok", target=target)


def main():
    db_path = os.environ.get("PORTAL_DB")
    if not db_path:
        raise SystemExit("環境変数 PORTAL_DB がありません")
    matrix_file = os.environ.get("PORTAL_MATRIX_FILE") or REPO_ROOT / "docs" / "permission-matrix.yaml"
    run(sys.argv[1:], Database(db_path), load_matrix(matrix_file))


if __name__ == "__main__":
    main()
