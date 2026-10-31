"""管理者用 CLI。テナント、利用者、VM の所有権を登録する。"""
import argparse
import asyncio
import getpass
import os
import sqlite3
import sys

from . import auth
from .config import REPO_ROOT, Settings
from .db import Database
from .matrix import load_matrix
from .pve import PveClient, VmNotFound, vm_identity

# 基盤用の VM に付けるタグ。テナントへ割り当てない
INFRA_TAG = "vm-portal-infra"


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


def _require_change(changed, target):
    # 誤字に気づけるよう、対象がなければ成功扱いにしない
    if not changed:
        raise SystemExit(f"対象がありません: {target}")


def _vm_uuid(vmid, read_config):
    try:
        config = read_config(vmid)
    except VmNotFound:
        raise SystemExit(f"VM がありません: {vmid}") from None
    if INFRA_TAG in str(config.get("tags", "")).split(";"):
        raise SystemExit(f"基盤用の VM は割り当てられません: {vmid}")
    identity = vm_identity(config)
    if identity is None:
        raise SystemExit(f"VM の固有値（smbios1 の uuid）がありません: {vmid}")
    return identity


def _apply(args, db, matrix, read_config):
    """コマンドを実行し、監査ログの (対象, テナント) を返す。"""
    match args.command:
        case "tenant-add":
            db.add_tenant(args.name)
            return args.name, args.name
        case "user-add":
            unknown = set(args.role) - set(matrix.roles)
            if unknown:
                raise SystemExit(f"未定義のロールです: {sorted(unknown)}")
            tenant_id = _tenant_id(db, args.tenant)
            password = _read_password(args.password_stdin)
            if len(password) < 12:
                raise SystemExit("パスワードは12文字以上にしてください")
            db.add_user(args.username, auth.hash_password(password), tenant_id, args.role)
            return args.username, args.tenant
        case "user-disable" | "user-enable":
            _require_change(db.set_user_enabled(args.username, args.command == "user-enable"), args.username)
            return args.username, None
        case "user-delete":
            _require_change(db.delete_user(args.username), args.username)
            return args.username, None
        case "tenant-delete":
            _require_change(db.delete_tenant(args.name), args.name)
            return args.name, args.name
        case "vm-assign":
            tenant_id = _tenant_id(db, args.tenant)
            db.assign_vm(args.vmid, tenant_id, _vm_uuid(args.vmid, read_config))
            return f"vm:{args.vmid}", args.tenant
        case "vm-unassign":
            _require_change(db.unassign_vm(args.vmid), args.vmid)
            return f"vm:{args.vmid}", None


def run(argv, db, matrix, read_config):
    args = _parser().parse_args(argv)
    try:
        target, tenant = _apply(args, db, matrix, read_config)
    except sqlite3.IntegrityError as error:
        raise SystemExit(f"実行できません（重複、または関連するデータが残っています）: {error}") from None
    actor = f"cli:{os.environ.get('PORTAL_ADMIN_ACTOR', 'unknown')}"
    db.audit(actor, args.command, "ok", tenant=tenant, target=target)


def _read_config_from_pve(vmid):
    settings = Settings.from_env()

    async def read():
        client = PveClient(
            settings.pve_api_url, settings.pve_token_id, settings.pve_token_secret, settings.pve_ca_file,
        )
        try:
            return await client.vm_config(vmid)
        finally:
            await client.aclose()

    return asyncio.run(read())


def main():
    db_path = os.environ.get("PORTAL_DB")
    if not db_path:
        raise SystemExit("環境変数 PORTAL_DB がありません")
    matrix_file = os.environ.get("PORTAL_MATRIX_FILE") or REPO_ROOT / "docs" / "permission-matrix.yaml"
    run(sys.argv[1:], Database(db_path), load_matrix(matrix_file), _read_config_from_pve)


if __name__ == "__main__":
    main()
