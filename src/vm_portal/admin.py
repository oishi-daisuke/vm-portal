"""管理者用 CLI。テナント、モード、利用者、VM の所有権、カタログを登録する。"""
import argparse
import asyncio
import getpass
import os
import re
import sqlite3
import sys

from . import auth, totp
from .config import REPO_ROOT, Settings
from .db import ASSIGNED, Database
from .matrix import load_matrix
from .pve import (
    PveClient,
    PveError,
    PveHaClient,
    VmNotFound,
    has_infra_tag,
    task_succeeded,
    vm_disk_gb,
    vm_identity,
    vm_memory_mb,
)

READ_ONLY_COMMANDS = {"tenant-list", "token-privileges", "admin-list"}
ISO_VOLID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*:iso/[A-Za-z0-9_.+-]+\.iso")
CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
BRIDGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,14}")
ADMIN_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
USER_PASSWORD_MIN = 12
# 管理者は全テナントを扱うため、利用者より長くする
ADMIN_PASSWORD_MIN = 16


def _read_password(from_stdin):
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return getpass.getpass("パスワード: ")


def _user_password(args):
    """利用者のパスワード。GUI からは args.password で渡り、CLI では標準入力か端末から読む。"""
    password = getattr(args, "password", None)
    if password is None:
        password = _read_password(args.password_stdin)
    if len(password) < USER_PASSWORD_MIN:
        raise SystemExit(f"パスワードは{USER_PASSWORD_MIN}文字以上にしてください")
    return password


def _notice(args, message):
    """注意を伝える。GUI からは args.notices に集め、応答で返す。"""
    notices = getattr(args, "notices", None)
    if notices is None:
        print(message)
    else:
        notices.append(message)


def _tenant_id(db, name):
    tenant_id = db.tenant_id(name)
    if tenant_id is None:
        raise SystemExit(f"テナントがありません: {name}")
    return tenant_id


def _parser():
    parser = argparse.ArgumentParser(prog="python -m vm_portal.admin")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tenant-add").add_argument("name")
    commands.add_parser("tenant-delete").add_argument("name")
    commands.add_parser("tenant-list")
    mode = commands.add_parser("tenant-mode")
    mode.add_argument("mode", type=int)
    target = mode.add_mutually_exclusive_group(required=True)
    target.add_argument("--tenant")
    target.add_argument("--all", action="store_true")
    range_ = commands.add_parser("tenant-range")
    range_.add_argument("name")
    range_.add_argument("vmid_min", type=int)
    range_.add_argument("vmid_max", type=int)
    quota = commands.add_parser("tenant-quota")
    quota.add_argument("name")
    quota.add_argument("--vms", type=int, required=True)
    quota.add_argument("--memory-mb", type=int, required=True)
    quota.add_argument("--disk-gb", type=int, required=True)
    backup_quota = quota.add_mutually_exclusive_group()
    backup_quota.add_argument("--backup-gb", type=int)
    backup_quota.add_argument("--backup-default", action="store_true")
    commands.add_parser("token-privileges").add_argument("mode", type=int)
    user = commands.add_parser("user-add")
    user.add_argument("username")
    user.add_argument("--tenant", required=True)
    user.add_argument("--role", action="append", default=[])
    user.add_argument("--password-stdin", action="store_true")
    roles = commands.add_parser("user-roles")
    roles.add_argument("username")
    roles.add_argument("--role", action="append", default=[])
    commands.add_parser("user-disable").add_argument("username")
    commands.add_parser("user-enable").add_argument("username")
    commands.add_parser("user-delete").add_argument("username")
    user_password = commands.add_parser("user-password")
    user_password.add_argument("username")
    user_password.add_argument("--password-stdin", action="store_true")
    admin_add = commands.add_parser("admin-add")
    admin_add.add_argument("username")
    admin_add.add_argument("--password-stdin", action="store_true")
    commands.add_parser("admin-list")
    for command in ("admin-disable", "admin-enable", "admin-delete", "admin-totp-reset"):
        commands.add_parser(command).add_argument("username")
    admin_password = commands.add_parser("admin-password")
    admin_password.add_argument("username")
    admin_password.add_argument("--password-stdin", action="store_true")
    assign = commands.add_parser("vm-assign")
    assign.add_argument("vmid", type=int)
    assign.add_argument("--tenant", required=True)
    commands.add_parser("vm-unassign").add_argument("vmid", type=int)
    commands.add_parser("vm-operation-clear").add_argument("vmid", type=int)
    purge = commands.add_parser("backup-purge")
    purge.add_argument("vmid", type=int)
    purge.add_argument("--record-only", action="store_true")
    commands.add_parser("vm-restore-clear").add_argument("vmid", type=int)
    commands.add_parser("vm-rule-clear").add_argument("vmid", type=int)
    desktop = commands.add_parser("desktop-bind")
    desktop.add_argument("username")
    desktop.add_argument("vmid", type=int)
    commands.add_parser("desktop-unbind").add_argument("username")
    iso = commands.add_parser("iso-add")
    iso.add_argument("iso_id")
    iso.add_argument("--name", required=True)
    iso.add_argument("--volid", required=True)
    commands.add_parser("iso-delete").add_argument("iso_id")
    network = commands.add_parser("network-add")
    network.add_argument("network_id")
    network.add_argument("--name", required=True)
    network.add_argument("--bridge", required=True)
    network.add_argument("--tag", type=int)
    commands.add_parser("network-delete").add_argument("network_id")
    for command in ("network-allow", "network-deny"):
        access = commands.add_parser(command)
        access.add_argument("network_id")
        access.add_argument("--tenant", required=True)
    return parser


def _check_admin_name(username):
    if not ADMIN_NAME.fullmatch(username):
        raise SystemExit("管理者の名前は英小文字、数字、. _ - で 64 文字以内にしてください")


def _admin_password(from_stdin):
    password = _read_password(from_stdin)
    if len(password) < ADMIN_PASSWORD_MIN:
        raise SystemExit(f"管理者のパスワードは{ADMIN_PASSWORD_MIN}文字以上にしてください")
    return password


def _print_totp(username, secret):
    # TOTP の秘密は、ここでだけ表示する。監査ログと画面には出さない
    print("認証アプリに次のどちらかを登録してください。この表示は一度だけです。")
    print(f"秘密: {secret}")
    print(f"URI: {totp.provisioning_uri(secret, username)}")


def _require_change(changed, target):
    # 誤字に気づけるよう、対象がなければ成功扱いにしない
    if not changed:
        raise SystemExit(f"対象がありません: {target}")


def _assign_values(vmid, pve):
    """(固有値, メモリ, ディスク) を返す。クォータには割り当てた VM も数える。"""
    try:
        config = pve.config(vmid)
    except VmNotFound:
        raise SystemExit(f"VM がありません: {vmid}") from None
    if has_infra_tag(config):
        raise SystemExit(f"基盤用の VM は割り当てられません: {vmid}")
    identity = vm_identity(config)
    if identity is None:
        raise SystemExit(f"VM の固有値（smbios1 の uuid）がありません: {vmid}")
    return identity, vm_memory_mb(config), vm_disk_gb(config)


def _check_roles(matrix, roles):
    unknown = set(roles) - set(matrix.roles)
    if unknown:
        raise SystemExit(f"未定義のロールです: {sorted(unknown)}")


def _is_raising(args, db):
    tenants = db.tenants() if args.all else [t for t in db.tenants() if t["name"] == args.tenant]
    return any(tenant["mode"] < args.mode for tenant in tenants)


def _check_root_privileges(mode, matrix, pve):
    """/ の権限を確かめ、足りない権限を返す。VM ごとの ACL を認めないモードで足りなければ拒否する。"""
    missing = matrix.privileges_for_mode(mode) - pve.privileges()
    if missing and mode > matrix.vm_acl_max_mode:
        # 権限が足りなければ、PVE の操作が失敗するだけの状態になるため引き上げを拒否する
        raise SystemExit(
            f"PVE トークンの権限が足りません: {sorted(missing)}。"
            f"先に token-privileges {mode} の内容を PVE のロールへ設定してください"
        )
    return missing


def _check_vm_acl(vmid, mode, matrix, pve):
    root_missing = _check_root_privileges(mode, matrix, pve)
    held = pve.vm_privileges(vmid)
    missing = matrix.privileges_for_mode(mode) - set(held)
    if missing:
        raise SystemExit(f"PVE トークンの VM {vmid} への権限が足りません: {sorted(missing)}。先に VM の ACL を設定してください")
    # / の権限で足りないトークンに継承があると、ACL のない VM にも届く
    if root_missing and any(held.values()):
        raise SystemExit(f"PVE トークンの VM {vmid} の権限が継承されています。ACL を propagate 0 にしてください")


def _check_mode_privileges(args, db, matrix, pve):
    if not _check_root_privileges(args.mode, matrix, pve):
        return
    # VM ごとの ACL では、モードが上がるテナントの VM をそれぞれ確かめる。VM がなければ vm-assign で確かめる
    for tenant in db.tenants():
        if tenant["mode"] < args.mode and (args.all or tenant["name"] == args.tenant):
            for vmid in db.ready_vmids(tenant["id"]):
                _check_vm_acl(vmid, args.mode, matrix, pve)


def _set_mode(args, db, matrix, pve):
    if args.mode not in matrix.approved_steps:
        raise SystemExit(f"モード {args.mode} は権限マトリクスで承認されていません")
    if _is_raising(args, db):
        _check_mode_privileges(args, db, matrix, pve)
        _check_ha_token(matrix.ha_privileges_for_mode(args.mode), pve)
    if args.all:
        db.set_all_tenant_modes(args.mode)
    else:
        _require_change(db.set_tenant_mode(args.tenant, args.mode), args.tenant)
    _warn_excess_privileges(args, db, matrix, pve)
    return "all" if args.all else args.tenant, None if args.all else args.tenant, f"mode={args.mode}"


def _check_ha_token(required, pve):
    if not required:
        return
    held = pve.ha_privileges()
    missing = required - set(held)
    if missing:
        raise SystemExit(f"portal-ha トークンの権限が足りません: {sorted(missing)}")
    # 継承があると、ノードのシェルの API まで呼べる
    if any(held.values()):
        raise SystemExit("portal-ha トークンの権限が下位へ継承されています。ACL を propagate 0 にしてください")


def _warn_excess_privileges(args, db, matrix, pve):
    # 引き下げは緊急の遮断にも使うため、PVE が不通でも失敗させない
    highest = max((tenant["mode"] for tenant in db.tenants()), default=1)
    required = matrix.privileges_for_mode(highest)
    scoped = highest <= matrix.vm_acl_max_mode
    try:
        held = pve.privileges()
        vm_held = [pve.vm_privileges(vmid) for vmid in db.ready_vmids()] if scoped and required - held else []
    except (SystemExit, Exception) as error:
        # GUI では、PVE の応答の内容を画面に出さない
        detail = "" if getattr(args, "notices", None) is not None else f": {error}"
        _notice(args, f"注意: PVE トークンの権限を確認できませんでした{detail}")
        return
    excess = (held | set().union(*vm_held)) - required
    if excess:
        _notice(
            args,
            f"注意: PVE トークンに、現在の最高モード {highest} では不要な権限があります: {sorted(excess)}。"
            f"token-privileges {highest} の内容に絞ってください"
        )
    if held and scoped and not required - held:
        _notice(args, f"注意: PVE トークンの ACL が / にあります。最高モード {highest} なら VM ごとの ACL に絞れます")
    if any(any(privileges.values()) for privileges in vm_held):
        _notice(args, "注意: PVE トークンの VM の権限が下位へ継承されています。ACL を propagate 0 にしてください")


def _apply(args, db, matrix, pve):
    """コマンドを実行し、監査ログの (対象, テナント, 結果) を返す。記録しないコマンドは None を返す。"""
    match args.command:
        case "tenant-add":
            db.add_tenant(args.name)
            return args.name, args.name, "ok"
        case "tenant-delete":
            _require_change(db.delete_tenant(args.name), args.name)
            return args.name, args.name, "ok"
        case "tenant-list":
            for tenant in db.tenants():
                print(
                    f"{tenant['name']} mode={tenant['mode']} range={tenant['vmid_min']}-{tenant['vmid_max']} "
                    f"quota=vms:{tenant['quota_vms']},memory_mb:{tenant['quota_memory_mb']},disk_gb:{tenant['quota_disk_gb']},"
                    f"backup_gb:{'disk' if tenant['quota_backup_gb'] is None else tenant['quota_backup_gb']}"
                )
            return None
        case "tenant-mode":
            return _set_mode(args, db, matrix, pve)
        case "tenant-range":
            if not 100 <= args.vmid_min <= args.vmid_max <= 999_999_999:
                raise SystemExit("VM ID の範囲が正しくありません")
            if db.range_overlaps(args.name, args.vmid_min, args.vmid_max):
                raise SystemExit("他のテナントの範囲と重なっています")
            # 範囲内の既存の VM は、作成の応答から存在が分かってしまう
            # VM ごとの ACL のトークンには他の VM が見えないので、確かめられない
            if "VM.Audit" not in pve.privileges():
                raise SystemExit("VM ID の範囲を確かめるには、PVE トークンの / の ACL に VM.Audit の継承が必要です")
            tenant_id = db.tenant_id(args.name)
            # 紐付いた VM は同じテナントの他の利用者にも見せないため、範囲に含めない
            owned = {
                vmid for vmid, row in (db.owned_vms(tenant_id) if tenant_id else {}).items()
                if row["desktop_user_id"] is None
            }
            foreign = sorted(
                vmid for vmid in pve.vmids() - owned if args.vmid_min <= vmid <= args.vmid_max
            )
            if foreign:
                raise SystemExit(f"範囲内にこのテナントのものではない VM があります: {foreign}")
            _require_change(db.set_tenant_range(args.name, args.vmid_min, args.vmid_max), args.name)
            return args.name, args.name, f"range={args.vmid_min}-{args.vmid_max}"
        case "tenant-quota":
            if min(args.vms, args.memory_mb, args.disk_gb, args.backup_gb or 0) < 0:
                raise SystemExit("クォータは 0 以上にしてください")
            _require_change(db.set_tenant_quota(args.name, args.vms, args.memory_mb, args.disk_gb), args.name)
            # 省略したら変えない。既定（ディスク上限と同じ値）へ戻すには --backup-default を使う
            if args.backup_gb is not None or args.backup_default:
                db.set_tenant_backup_quota(args.name, args.backup_gb)
            return args.name, args.name, (
                f"vms={args.vms},memory_mb={args.memory_mb},disk_gb={args.disk_gb},"
                f"backup_gb={'default' if args.backup_default else args.backup_gb}"
            )
        case "token-privileges":
            print(",".join(sorted(matrix.privileges_for_mode(args.mode))))
            ha_privileges = matrix.ha_privileges_for_mode(args.mode)
            if ha_privileges:
                print(f"portal-ha: {','.join(sorted(ha_privileges))}")
            return None
        case "user-add":
            _check_roles(matrix, args.role)
            tenant_id = _tenant_id(db, args.tenant)
            password = _user_password(args)
            db.add_user(args.username, auth.hash_password(password), tenant_id, args.role)
            return args.username, args.tenant, "ok"
        case "user-roles":
            _check_roles(matrix, args.role)
            _require_change(db.set_user_roles(args.username, args.role), args.username)
            return args.username, None, f"roles={','.join(sorted(args.role))}"
        case "user-disable" | "user-enable":
            _require_change(db.set_user_enabled(args.username, args.command == "user-enable"), args.username)
            return args.username, None, "ok"
        case "user-delete":
            _require_change(db.delete_user(args.username), args.username)
            return args.username, None, "ok"
        case "user-password":
            password = _user_password(args)
            _require_change(db.set_user_password(args.username, auth.hash_password(password)), args.username)
            return args.username, None, "ok"
        case "admin-add":
            _check_admin_name(args.username)
            password = _admin_password(args.password_stdin)
            secret = totp.new_secret()
            db.add_admin(args.username, auth.hash_password(password), secret)
            _print_totp(args.username, secret)
            return f"admin:{args.username}", None, "ok"
        case "admin-list":
            for admin in db.admins():
                print(f"{admin['username']} enabled={bool(admin['enabled'])}")
            return None
        case "admin-disable" | "admin-enable":
            _require_change(db.set_admin_enabled(args.username, args.command == "admin-enable"), args.username)
            return f"admin:{args.username}", None, "ok"
        case "admin-delete":
            _require_change(db.delete_admin(args.username), args.username)
            return f"admin:{args.username}", None, "ok"
        case "admin-password":
            password = _admin_password(args.password_stdin)
            _require_change(db.set_admin_password(args.username, auth.hash_password(password)), args.username)
            return f"admin:{args.username}", None, "ok"
        case "admin-totp-reset":
            secret = totp.new_secret()
            _require_change(db.set_admin_totp(args.username, secret), args.username)
            _print_totp(args.username, secret)
            return f"admin:{args.username}", None, "ok"
        case "vm-assign":
            tenant_id = _tenant_id(db, args.tenant)
            # 他のテナントの範囲に置くと、作成の応答から存在が分かってしまう
            if db.range_overlaps(args.tenant, args.vmid, args.vmid):
                raise SystemExit(f"他のテナントの VM ID の範囲にあります: {args.vmid}")
            # ACL がないと VM が見えず、VM がないように見えるので、先に確かめる
            mode = next(tenant["mode"] for tenant in db.tenants() if tenant["name"] == args.tenant)
            _check_vm_acl(args.vmid, mode, matrix, pve)
            identity, memory_mb, disk_gb = _assign_values(args.vmid, pve)
            db.assign_vm(args.vmid, tenant_id, identity, memory_mb, disk_gb)
            return f"vm:{args.vmid}", args.tenant, "ok"
        case "vm-unassign":
            _require_change(db.unassign_vm(args.vmid), args.vmid)
            return f"vm:{args.vmid}", None, "ok"
        case "vm-operation-clear":
            _require_change(db.clear_operation(args.vmid), args.vmid)
            return f"vm:{args.vmid}", None, "ok"
        case "backup-purge":
            backups = db.backups_of_vm(args.vmid)
            _require_change(backups, args.vmid)
            # 実行中のリストアが使うボリュームを消さない
            if db.operation(args.vmid):
                raise SystemExit(f"処理を実行中です: {args.vmid}")
            for backup in backups:
                # --record-only はすでに実体がないときに使う
                if backup["volid"] and not args.record_only:
                    pve.delete_volume(backup["volid"])
                db.delete_backup(backup["id"])
            return f"vm:{args.vmid}", None, f"deleted={len(backups)}"
        case "vm-restore-clear":
            _require_change(db.clear_restore_failed(args.vmid), args.vmid)
            return f"vm:{args.vmid}", None, "ok"
        case "vm-rule-clear":
            rule = db.rule_of_vm(args.vmid)
            _require_change(rule, args.vmid)
            db.delete_rule(rule["id"])
            print(f"記録を削除しました。PVE のルール {rule['id']} は残るので確認してください")
            return f"rule:{rule['id']}", None, "ok"
        case "desktop-bind":
            user = db.user_by_name(args.username)
            _require_change(user, args.username)
            row = db.owned_vm(user.tenant_id, args.vmid)
            # 管理者が用意して割り当てた VM だけを紐付ける。利用者が削除できる VM は対象にしない
            if row is None or row["origin"] != ASSIGNED:
                raise SystemExit(f"利用者のテナントに割り当てた VM ではありません: {args.vmid}")
            db.bind_desktop(user.id, args.vmid)
            return f"vm:{args.vmid}", user.tenant, f"user={args.username}"
        case "desktop-unbind":
            user = db.user_by_name(args.username)
            _require_change(user, args.username)
            _require_change(db.unbind_desktop(user.id), args.username)
            return args.username, user.tenant, "ok"
        case "iso-add":
            if not ISO_VOLID.fullmatch(args.volid) or not CATALOG_ID.fullmatch(args.iso_id):
                raise SystemExit("ISO の ID か volid の形式が正しくありません")
            if not pve.iso_exists(args.volid):
                raise SystemExit(f"ストレージに ISO がありません: {args.volid}")
            db.add_iso(args.iso_id, args.name, args.volid)
            return f"iso:{args.iso_id}", None, "ok"
        case "iso-delete":
            _require_change(db.delete_iso(args.iso_id), args.iso_id)
            return f"iso:{args.iso_id}", None, "ok"
        case "network-add":
            if not CATALOG_ID.fullmatch(args.network_id) or not BRIDGE.fullmatch(args.bridge):
                raise SystemExit("ネットワークの ID かブリッジの形式が正しくありません")
            if args.tag is not None and not 1 <= args.tag <= 4094:
                raise SystemExit("VLAN タグは 1 から 4094 にしてください")
            db.add_network(args.network_id, args.name, args.bridge, args.tag)
            return f"network:{args.network_id}", None, "ok"
        case "network-delete":
            _require_change(db.delete_network(args.network_id), args.network_id)
            return f"network:{args.network_id}", None, "ok"
        case "network-allow":
            db.allow_network(_tenant_id(db, args.tenant), args.network_id)
            return f"network:{args.network_id}", args.tenant, "ok"
        case "network-deny":
            _require_change(db.deny_network(_tenant_id(db, args.tenant), args.network_id), args.network_id)
            return f"network:{args.network_id}", args.tenant, "ok"


def run(argv, db, matrix, pve):
    args = _parser().parse_args(argv)
    if args.command in READ_ONLY_COMMANDS:
        _apply(args, db, matrix, pve)
        return
    actor = f"cli:{os.environ.get('PORTAL_ADMIN_ACTOR', 'unknown')}"
    # 記録できなければ操作しない。パスワードは引数に含まれない
    summary = " ".join(argv[1:])[:200]
    db.audit(actor, args.command, "requested", target=summary)
    try:
        target, tenant, result = _apply(args, db, matrix, pve)
    except sqlite3.IntegrityError as error:
        db.audit(actor, args.command, "failed", target=summary)
        raise SystemExit(f"実行できません（重複、または関連するデータが残っています）: {error}") from None
    except (SystemExit, Exception):
        db.audit(actor, args.command, "failed", target=summary)
        raise
    db.audit(actor, args.command, result, tenant=tenant, target=target)


class PveAccess:
    """CLI から PVE へ問い合わせる窓口。必要になったときだけ設定を読む。"""

    def _call(self, make_call):
        settings = Settings.from_env()

        async def call():
            client = PveClient(
                settings.pve_api_urls, settings.pve_token_id, settings.pve_token_secret, settings.pve_ca_file,
            )
            try:
                return await make_call(client, settings)
            finally:
                await client.aclose()

        try:
            return asyncio.run(call())
        except PveError as error:
            raise SystemExit(f"PVE に問い合わせできません: {error}") from None

    def config(self, vmid):
        return self._call(lambda client, _settings: client.vm_config(vmid))

    def privileges(self):
        return self._call(lambda client, _settings: client.token_privileges())

    def vm_privileges(self, vmid):
        return self._call(lambda client, _settings: client.vm_token_privileges(vmid))

    def ha_privileges(self):
        settings = Settings.from_env()
        if not settings.pve_ha_token_secret:
            raise SystemExit("環境変数 PVE_HA_TOKEN_SECRET がありません")

        async def call():
            client = PveHaClient(
                settings.pve_api_urls, settings.pve_ha_token_id, settings.pve_ha_token_secret, settings.pve_ca_file,
            )
            try:
                return await client.privileges()
            finally:
                await client.aclose()

        try:
            return asyncio.run(call())
        except PveError as error:
            raise SystemExit(f"PVE に問い合わせできません: {error}") from None

    def vmids(self):
        return self._call(lambda client, _settings: client.all_vmids())

    def delete_volume(self, volid):
        """削除の完了まで待つ。失敗したら記録を消さないよう、終了する。"""
        async def call(client, settings):
            node = settings.vm_nodes[0]
            upid = await client.delete_volume(node, volid)
            for _ in range(60):
                task = await client.task_status(node, upid)
                if task.get("status") == "stopped":
                    if not task_succeeded(task):
                        raise SystemExit(f"ボリュームを削除できませんでした: {volid}")
                    return
                await asyncio.sleep(2)
            raise SystemExit(f"ボリュームの削除が終わりません: {volid}")

        self._call(call)

    def iso_exists(self, volid):
        return self._call(lambda client, settings: client.iso_exists(settings.vm_nodes[0], volid))


def main():
    db_path = os.environ.get("PORTAL_DB")
    if not db_path:
        raise SystemExit("環境変数 PORTAL_DB がありません")
    matrix_file = os.environ.get("PORTAL_MATRIX_FILE") or REPO_ROOT / "docs" / "permission-matrix.yaml"
    run(sys.argv[1:], Database(db_path), load_matrix(matrix_file), PveAccess())


if __name__ == "__main__":
    main()
