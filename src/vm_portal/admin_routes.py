"""管理者用の操作の API。検証と変更は CLI（admin._apply）と同じ関数で行う。

操作は docs/permission-matrix.yaml の admin_operations にあるものだけを受け付ける。承認されていなければ、
経路は存在しないものと同じ応答にする。管理者は全テナントを扱うが、内部の名前は返さない。
"""
import argparse
import asyncio
import concurrent.futures
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator

from . import admin as cli
from . import auth
from .admin_api import current_admin
from .app import ApiError, StrictModel, client_ip
from .pve import PveError

# PVE への 1 回の問い合わせの上限（秒）
PVE_TIMEOUT = 60
SUMMARY_LENGTH = 200

# 既存の名前は CLI で登録されたものも扱えるよう、制御文字だけを拒否する
ExistingName = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")]
# GUI で新しく登録する名前は、画面と監査ログで扱いやすい文字に限る
NewTenant = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
NewUser = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")]
Role = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")]
Roles = Annotated[list[Role], Field(max_length=16)]
# 長さの下限は CLI と共通の検証で見る
Password = Annotated[str, Field(min_length=1, max_length=256)]
Vmid = Annotated[int, Field(strict=True, ge=100, le=999_999_999)]
Quota = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
Mode = Annotated[int, Field(strict=True, ge=0, le=9)]


class TenantName(StrictModel):
    name: NewTenant


class ConfirmTenant(StrictModel):
    name: ExistingName
    confirm_name: ExistingName


class TenantMode(StrictModel):
    tenant: ExistingName
    mode: Mode


class TenantRange(StrictModel):
    tenant: ExistingName
    vmid_min: Vmid
    vmid_max: Vmid


class TenantQuota(StrictModel):
    tenant: ExistingName
    vms: Quota
    memory_mb: Quota
    disk_gb: Quota
    # 省略したら変えない。backup_default で既定（ディスクの上限と同じ）に戻す
    backup_gb: Quota | None = None
    backup_default: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def one_backup_setting(self):
        if self.backup_gb is not None and self.backup_default:
            raise ValueError("backup_gb と backup_default は同時に指定できません")
        return self


class NewUserRequest(StrictModel):
    username: NewUser
    tenant: ExistingName
    roles: Roles
    password: Password


class UserRoles(StrictModel):
    username: ExistingName
    roles: Roles


class UserEnabled(StrictModel):
    username: ExistingName
    enabled: Annotated[bool, Field(strict=True)]


class ConfirmUser(StrictModel):
    username: ExistingName
    confirm_name: ExistingName


class UserPassword(StrictModel):
    username: ExistingName
    password: Password


class VmAssign(StrictModel):
    vmid: Vmid
    tenant: ExistingName


class VmUnassign(StrictModel):
    vmid: Vmid


class LoopPve:
    """CLI の検証から呼ぶ PVE の窓口。ワーカースレッドから、イベントループの非同期のクライアントを呼ぶ。

    CLI の PveAccess と同じ名前のメソッドを持つ。PVE の失敗は PveError のまま返し、内容は応答に出さない。
    """

    def __init__(self, loop, pve, pve_ha):
        self._loop = loop
        self._pve = pve
        self._pve_ha = pve_ha

    def _run(self, coroutine):
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(PVE_TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise PveError("timeout") from None

    def config(self, vmid):
        return self._run(self._pve.vm_config(vmid))

    def privileges(self):
        return self._run(self._pve.token_privileges())

    def vm_privileges(self, vmid):
        return self._run(self._pve.vm_token_privileges(vmid))

    def ha_privileges(self):
        if self._pve_ha is None:
            raise SystemExit("portal-ha トークンが設定されていません")
        return self._run(self._pve_ha.privileges())

    def vmids(self):
        return self._run(self._pve.all_vmids())


def operation(name):
    """経路が行う管理者の操作を宣言する。承認済みの操作でなければ、経路がないものと同じ応答にする。"""
    def check(request: Request):
        state = request.app.state
        if name not in state.matrix.admin_operations:
            raise ApiError(404, "not_found")
        admin = current_admin(request)
        limiter = state.admin_read_limiter if request.method == "GET" else state.admin_action_limiter
        if not limiter.allow(admin.id):
            raise ApiError(429, "too_many_requests")
        return admin

    return {"dependencies": [Depends(check)], "openapi_extra": {"x-admin-operation": name}}


def _confirm(expected, given):
    def check():
        if expected != given:
            raise SystemExit("確認のために入力した名前が一致しません")
    return check


async def _execute(request, command, summary, precheck=None, **fields):
    """CLI と同じ関数で検証して変更し、CLI と同じ形で監査ログに残す。経路は actor の admin: で分かる。"""
    state = request.app.state
    actor = f"admin:{request.state.admin.username}"
    ip = client_ip(request)
    args = argparse.Namespace(command=command, notices=[], **fields)
    loop = asyncio.get_running_loop()
    pve = LoopPve(loop, state.pve, state.pve_ha)
    summary = summary[:SUMMARY_LENGTH]

    def work():
        state.db.audit(actor, command, "requested", target=summary, source_ip=ip)
        try:
            if precheck is not None:
                precheck()
            target, tenant, result = cli._apply(args, state.db, state.matrix, pve)
        except SystemExit as error:
            state.db.audit(actor, command, "failed", target=summary, source_ip=ip)
            return "rejected", str(error.code)
        except sqlite3.IntegrityError:
            state.db.audit(actor, command, "failed", target=summary, source_ip=ip)
            return "conflict", None
        except BaseException:
            state.db.audit(actor, command, "failed", target=summary, source_ip=ip)
            raise
        state.db.audit(actor, command, result, tenant=tenant, target=target, source_ip=ip)
        return "ok", None

    # 管理者の変更は 1 件ずつ行い、範囲の重なりなどの確認と変更の間に別の変更が入らないようにする
    outcome, message = await loop.run_in_executor(state.admin_pool, work)
    if outcome == "rejected":
        return JSONResponse({"error": "rejected", "message": message}, status_code=400)
    if outcome == "conflict":
        return JSONResponse({"error": "conflict"}, status_code=409)
    return {"notices": args.notices}


router = APIRouter(prefix="/api")


@router.get("/tenants", **operation("admin.tenant.list"))
def tenant_list(request: Request):
    return [
        {
            "name": row["name"],
            "mode": row["mode"],
            "vmid_min": row["vmid_min"],
            "vmid_max": row["vmid_max"],
            "quota": {
                "vms": row["quota_vms"],
                "memory_mb": row["quota_memory_mb"],
                "disk_gb": row["quota_disk_gb"],
                # None はディスクの上限と同じ
                "backup_gb": row["quota_backup_gb"],
            },
            "users": row["users"],
            "vms": row["vms"],
        }
        for row in request.app.state.db.tenant_overview()
    ]


@router.post("/tenants", **operation("admin.tenant.add"))
async def tenant_add(body: TenantName, request: Request):
    return await _execute(request, "tenant-add", f"tenant-add {body.name}", name=body.name)


@router.post("/tenants/delete", **operation("admin.tenant.delete"))
async def tenant_delete(body: ConfirmTenant, request: Request):
    return await _execute(
        request, "tenant-delete", f"tenant-delete {body.name}", _confirm(body.name, body.confirm_name), name=body.name,
    )


@router.post("/tenants/mode", **operation("admin.tenant.mode"))
async def tenant_mode(body: TenantMode, request: Request):
    return await _execute(
        request, "tenant-mode", f"tenant-mode {body.mode} --tenant {body.tenant}",
        mode=body.mode, tenant=body.tenant, all=False,
    )


@router.post("/tenants/range", **operation("admin.tenant.range"))
async def tenant_range(body: TenantRange, request: Request):
    return await _execute(
        request, "tenant-range", f"tenant-range {body.tenant} {body.vmid_min} {body.vmid_max}",
        name=body.tenant, vmid_min=body.vmid_min, vmid_max=body.vmid_max,
    )


@router.post("/tenants/quota", **operation("admin.tenant.quota"))
async def tenant_quota(body: TenantQuota, request: Request):
    backup = "--backup-default" if body.backup_default else "" if body.backup_gb is None else f"--backup-gb {body.backup_gb}"
    return await _execute(
        request, "tenant-quota",
        f"tenant-quota {body.tenant} --vms {body.vms} --memory-mb {body.memory_mb} --disk-gb {body.disk_gb} {backup}".rstrip(),
        name=body.tenant, vms=body.vms, memory_mb=body.memory_mb, disk_gb=body.disk_gb,
        backup_gb=body.backup_gb, backup_default=body.backup_default,
    )


@router.get("/users", **operation("admin.user.list"))
def user_list(request: Request):
    return request.app.state.db.user_overview()


@router.post("/users", **operation("admin.user.add"))
async def user_add(body: NewUserRequest, request: Request):
    roles = "".join(f" --role {role}" for role in body.roles)
    # パスワードは監査ログに残さない
    return await _execute(
        request, "user-add", f"user-add {body.username} --tenant {body.tenant}{roles}",
        username=body.username, tenant=body.tenant, role=list(body.roles), password=body.password,
        password_stdin=False,
    )


@router.post("/users/roles", **operation("admin.user.roles"))
async def user_roles(body: UserRoles, request: Request):
    roles = "".join(f" --role {role}" for role in body.roles)
    return await _execute(
        request, "user-roles", f"user-roles {body.username}{roles}", username=body.username, role=list(body.roles),
    )


@router.post("/users/enabled", **operation("admin.user.enabled"))
async def user_enabled(body: UserEnabled, request: Request):
    command = "user-enable" if body.enabled else "user-disable"
    return await _execute(request, command, f"{command} {body.username}", username=body.username)


@router.post("/users/delete", **operation("admin.user.delete"))
async def user_delete(body: ConfirmUser, request: Request):
    return await _execute(
        request, "user-delete", f"user-delete {body.username}", _confirm(body.username, body.confirm_name),
        username=body.username,
    )


@router.post("/users/password", **operation("admin.user.password"))
async def user_password(body: UserPassword, request: Request):
    return await _execute(
        request, "user-password", f"user-password {body.username}",
        username=body.username, password=body.password, password_stdin=False,
    )


@router.get("/vms", **operation("admin.vm.list"))
def vm_list(request: Request):
    return request.app.state.db.vm_overview()


@router.post("/vms/assign", **operation("admin.vm.assign"))
async def vm_assign(body: VmAssign, request: Request):
    return await _execute(
        request, "vm-assign", f"vm-assign {body.vmid} --tenant {body.tenant}", vmid=body.vmid, tenant=body.tenant,
    )


@router.post("/vms/unassign", **operation("admin.vm.unassign"))
async def vm_unassign(body: VmUnassign, request: Request):
    return await _execute(request, "vm-unassign", f"vm-unassign {body.vmid}", vmid=body.vmid)


def install(app, portal_state):
    """管理者用のアプリに操作の経路を加える。状態は利用者用のアプリと共有する。"""
    app.state.matrix = portal_state.matrix
    app.state.pve = portal_state.pve
    app.state.pve_ha = portal_state.pve_ha
    if not hasattr(portal_state, "admin_pool"):
        portal_state.admin_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="admin")
    app.state.admin_pool = portal_state.admin_pool
    app.state.admin_action_limiter = auth.ActionLimiter()
    app.state.admin_read_limiter = auth.ActionLimiter(auth.READS_PER_MINUTE)
    app.include_router(router)
