"""HTTP API。経路は secured() でのみ登録し、既定で拒否する。"""
import asyncio
import contextlib
import ipaddress
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi import Path as FastApiPath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException
from websockets.exceptions import ConnectionClosed

from . import auth
from .admin_api import create_admin_app, create_admin_site, install_pages
from .config import ADMIN_GUI_SAME_ORIGIN, ADMIN_GUI_SEPARATE, Settings
from .console import (
    HANDSHAKE_SECONDS,
    ByteStream,
    ConsoleGrants,
    MessagePipe,
    RfbError,
    authenticate_upstream,
    forward_server_init,
    greet_browser,
    relay,
)
from .db import ASSIGNED, CREATED, CREATING, DELETING, READY, RESTORE_FAILED, RESTORING, Database, User
from .matrix import load_matrix
from .profile import MAX_DISK_GB, MAX_DISKS, MAX_MEMORY_MB, MIN_MEMORY_MB, VM_NAME, choose_node, create_params
from .pve import (
    POWER_ACTIONS,
    PveClient,
    PveError,
    PveHaClient,
    VmNotFound,
    created_by_task,
    has_infra_tag,
    has_unused_disk,
    supports,
    task_succeeded,
    vm_identity,
)

logger = logging.getLogger("vm_portal")

COOKIE = "__Host-vm_portal_session"
CONSOLE_PATH = "/ws/console/"
PUBLIC = "public"  # 認証なしで呼べる経路
SESSION = "session"  # ログインだけを要求する経路
STATIC_DIR = Path(__file__).parent / "static"
ADMIN_PREFIX = "/admin"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
MAX_BODY_BYTES = 16 * 1024
ABSENT_CHECKS = 3
DESKTOP_START_SECONDS = 60


class ApiError(HTTPException):
    def __init__(self, status_code, code):
        super().__init__(status_code=status_code, detail=code)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginRequest(StrictModel):
    username: Annotated[str, Field(min_length=1, max_length=64)]
    password: Annotated[str, Field(min_length=1, max_length=256)]


class PowerRequest(StrictModel):
    action: Literal[POWER_ACTIONS]


class DiskRequest(StrictModel):
    size_gb: Annotated[int, Field(ge=1, le=MAX_DISK_GB)]


class CreateVmRequest(StrictModel):
    vmid: Annotated[int, Field(ge=100, le=999_999_999)]
    name: Annotated[str, Field(pattern=VM_NAME)]
    iso_id: Annotated[str, Field(min_length=1, max_length=63)]
    disks: Annotated[list[DiskRequest], Field(min_length=1, max_length=MAX_DISKS)]
    memory_mb: Annotated[int, Field(ge=MIN_MEMORY_MB, le=MAX_MEMORY_MB)]
    network_id: Annotated[str, Field(min_length=1, max_length=63)]


VmId = Annotated[int, FastApiPath(ge=100, le=999_999_999)]
PUBLIC_STATUSES = {"running", "stopped", "paused", CREATING, DELETING, RESTORING, RESTORE_FAILED}


def _public_status(status):
    return status if status in PUBLIC_STATUSES else "unknown"


@dataclass(frozen=True)
class Actor:
    user: User
    capabilities: frozenset[str]
    session_hash: str


def client_ip(connection):
    """接続元の IP アドレスを返す。転送ヘッダーの値は検証し、形式の違う値で監査ログやログインの制限を崩させない。"""
    try:
        address = ipaddress.ip_address(connection.client.host if connection.client else None)
    except ValueError:
        return None
    if getattr(address, "scope_id", None):
        return None
    return str(getattr(address, "ipv4_mapped", None) or address)


def session_actor(state, cookies):
    """Cookie からログイン中の利用者を求める。無効なら None を返す。"""
    token = cookies.get(COOKIE)
    if not token:
        return None
    session_hash = auth.token_hash(token)
    user = state.db.session_user(session_hash)
    if user is None or not user.enabled:
        return None
    return Actor(user, state.matrix.capabilities_for(user.roles, user.tenant_mode), session_hash)


def _audit_denial(state, actor, action, result, target=None, source_ip=None):
    """拒否の記録は 1 利用者あたりの上限まで。連打で監査ログを増やされないようにする。"""
    if state.denial_limiter.allow(actor.user.id):
        state.db.audit(
            actor.user.username, action, result, tenant=actor.user.tenant, target=target, source_ip=source_ip,
        )


def _require(capability):
    def check(request: Request):
        actor = session_actor(request.app.state, request.cookies)
        if actor is None:
            raise ApiError(401, "unauthenticated")
        state = request.app.state
        if capability != SESSION and capability not in actor.capabilities:
            _audit_denial(
                state, actor, capability, "denied", source_ip=client_ip(request),
            )
            raise ApiError(403, "forbidden")
        limiter = state.action_limiter if request.method in MUTATING else state.read_limiter
        if capability != SESSION and not limiter.allow(actor.user.id):
            raise ApiError(429, "too_many_requests")
        request.state.actor = actor
    return check


class Routes:
    """経路の登録窓口。capability の指定を必須にして、付け忘れを防ぐ。"""

    def __init__(self):
        self.router = APIRouter()

    def secured(self, method, path, capability, status_code=200):
        dependencies = [] if capability == PUBLIC else [Depends(_require(capability))]

        def register(handler):
            self.router.add_api_route(
                path, handler, methods=[method], status_code=status_code,
                dependencies=dependencies, openapi_extra={"x-capability": capability},
            )
            return handler
        return register


routes = Routes()


def _login_response(state, user):
    token = auth.new_token()
    max_age = state.settings.session_hours * 3600
    state.db.add_session(auth.token_hash(token), user.id, time.time() + max_age)
    response = JSONResponse({
        "username": user.username,
        "capabilities": sorted(state.matrix.capabilities_for(user.roles, user.tenant_mode)),
    })
    response.set_cookie(
        COOKIE, token, max_age=max_age, path="/", secure=True, httponly=True, samesite="strict",
    )
    return response


@routes.secured("POST", "/api/login", PUBLIC)
async def login(body: LoginRequest, request: Request):
    state = request.app.state
    ip = client_ip(request)
    source = auth.login_source(ip)
    guard = state.login_guard
    verdict = guard.admit(body.username, source)
    if verdict == auth.LIMITED:
        raise ApiError(429, "too_many_requests")
    valid = False
    try:
        user = state.db.user_by_name(body.username)
        if verdict == auth.ADMIT:
            # scrypt は専用のスレッドで実行し、認可の処理と資源を奪い合わないようにする
            valid = await asyncio.get_running_loop().run_in_executor(
                state.password_pool, auth.verify_password, body.password,
                user.password_hash if user else auth.DUMMY_HASH,
            )
    finally:
        if verdict == auth.ADMIT:
            guard.finished()
    if user is not None and valid and user.enabled:
        guard.succeeded(body.username, source)
        state.db.audit(user.username, "login", "ok", tenant=user.tenant, source_ip=ip)
        # 同じブラウザの古いセッションは引き継がない
        if old_token := request.cookies.get(COOKIE):
            state.db.delete_session(auth.token_hash(old_token))
        return _login_response(state, user)
    # パスワードの入力間違いが残らないよう、未登録の利用者名は記録しない
    state.db.audit(user.username if user else "unknown", "login", "failed", source_ip=ip)
    raise ApiError(401, "invalid_credentials")


@routes.secured("POST", "/api/logout", SESSION, status_code=204)
def logout(request: Request, response: Response):
    actor = request.state.actor
    request.app.state.db.delete_session(actor.session_hash)
    request.app.state.db.audit(
        actor.user.username, "logout", "ok", tenant=actor.user.tenant, source_ip=client_ip(request),
    )
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")


@routes.secured("GET", "/api/me", SESSION)
def me(request: Request):
    actor = request.state.actor
    body = {
        "username": actor.user.username,
        "tenant": actor.user.tenant,
        "capabilities": sorted(actor.capabilities),
    }
    # 作成できる利用者にだけ、自テナントの範囲と上限を返す
    if "vm.create" in actor.capabilities:
        body["limits"] = request.app.state.db.tenant_limits(actor.user.tenant_id)
    return body


def _visible(row, actor):
    """他の利用者に紐付いたデスクトップ VM は、同じテナントでも存在しないものとして扱う。"""
    return row is not None and row["desktop_user_id"] in (None, actor.user.id)


def _own_vm_or_404(request, vmid):
    """他テナントの VM と存在しない VM を区別させない。PVE へ問い合わせる前に確認する。"""
    actor = request.state.actor
    if not _visible(request.app.state.db.owned_vm(actor.user.tenant_id, vmid), actor):
        _audit_denial(
            request.app.state, actor, "vm.access", "not_found", target=f"vm:{vmid}", source_ip=client_ip(request),
        )
        raise ApiError(404, "not_found")
    return actor


async def _verify_identity(state, tenant_id, vmid):
    """作成中、削除中の VM と、VM ID が再利用された別の VM は存在しないものとして扱う。"""
    owned = state.db.owned_vm(tenant_id, vmid)
    if owned is None or owned["state"] != READY:
        raise VmNotFound(vmid)
    config = await state.pve.vm_config(vmid)
    if vm_identity(config) != owned["vm_uuid"]:
        raise VmNotFound(vmid)
    return config


@routes.secured("GET", "/api/vms", "vm.list")
async def list_vms(request: Request):
    actor = request.state.actor
    state = request.app.state
    owned = {
        vmid: row for vmid, row in state.db.owned_vms(actor.user.tenant_id).items() if _visible(row, actor)
    }
    # ステップ3を使える利用者にだけ、操作の対象かどうかを返す
    protection = {"vm.snapshot.read", "vm.backup.read", "vm.ha.read"} & actor.capabilities

    def extra(vmid):
        return {"protectable": owned[vmid]["origin"] == CREATED} if protection else {}

    result = [
        {"vmid": vmid, "name": row["name"], "status": row["state"], **extra(vmid)}
        for vmid, row in owned.items() if row["state"] != READY
    ]
    # リストアの間は PVE の設定から固有値が消えるため、照合せずに状態だけを示す
    restoring = state.db.restoring_vms(actor.user.tenant_id) & set(owned)
    result += [
        {"vmid": vmid, "name": owned[vmid]["name"], "status": RESTORING, **extra(vmid)}
        for vmid in restoring if owned[vmid]["state"] == READY
    ]
    # リストアに失敗した VM も、管理者が回復するまで一覧に残す
    failed = {vmid for vmid, row in owned.items() if row["restore_failed"] and row["state"] == READY} - restoring
    result += [{"vmid": vmid, "name": owned[vmid]["name"], "status": RESTORE_FAILED, **extra(vmid)} for vmid in failed]
    vms = [
        vm for vm in await state.pve.list_vms()
        if vm.get("vmid") in owned and owned[vm["vmid"]]["state"] == READY and vm["vmid"] not in restoring | failed
    ]
    configs = await asyncio.gather(
        *(state.pve.vm_config(vm["vmid"], node=vm["node"]) for vm in vms), return_exceptions=True,
    )
    verified = [
        (vm, config) for vm, config in zip(vms, configs)
        # 設定を読めない VM と固有値が違う VM は見せない
        if not isinstance(config, PveError) and vm_identity(config) == owned[vm["vmid"]]["vm_uuid"]
    ]
    statuses = await asyncio.gather(*(_current_status(state, vm) for vm, _config in verified))
    for (vm, config), status in zip(verified, statuses):
        # /cluster/resources の name は VM ID の再利用直後に前の VM の名前になるため使わない
        result.append({"vmid": vm["vmid"], "name": str(config.get("name", "")), "status": status, **extra(vm["vmid"])})
    return sorted(result, key=lambda vm: vm["vmid"])


async def _current_status(state, vm):
    """/cluster/resources の状態は、作成直後に欠けるか、同じ ID の前の VM の値になるため使わない。"""
    try:
        return _public_status((await state.pve.vm_status(vm["vmid"], node=vm["node"])).get("status"))
    except (PveError, VmNotFound):
        return "unknown"


def _track(state, coroutine):
    """裏で動く処理を保持する。参照が消えると途中で回収されるため。"""
    task = asyncio.create_task(coroutine)
    state.background_tasks.add(task)
    task.add_done_callback(state.background_tasks.discard)
    task.add_done_callback(_log_task_failure)


def _log_task_failure(task):
    if not task.cancelled() and task.exception():
        logger.error("バックグラウンド処理が失敗しました: %s", type(task.exception()).__name__)


async def _finish_create(state, row, actor_name):
    """作成タスクの結果を待ち、作成した VM の固有値を所有権に結び付ける。"""
    vmid, reservation = row["vmid"], row["reservation"]

    def audit(result):
        state.db.audit(actor_name, "vm.create", result, tenant=row["tenant"], target=f"vm:{vmid}")

    if not row["task_upid"]:
        audit("unknown")
        return
    start = time.time()
    while time.time() - start < state.settings.vm_task_seconds:
        try:
            task = await state.pve.task_status(row["node"], row["task_upid"])
            if task.get("status") == "stopped":
                if not task_succeeded(task):
                    audit("failed" if state.db.release(vmid, reservation) else "abandoned")
                    return
                config = await state.pve.vm_config(vmid, node=row["node"])
                if vm_identity(config) and not config.get("lock"):
                    # タスクの成功の後に VM が入れ替わった場合に備え、自分が作った VM であることを確かめる
                    if (
                        config.get("name") != row["name"]
                        or has_infra_tag(config)
                        or not created_by_task(config, row["task_upid"])
                    ):
                        audit("foreign" if state.db.release(vmid, reservation) else "abandoned")
                        return
                    finished = state.db.finish_create(vmid, reservation, vm_identity(config))
                    audit("ok" if finished else "abandoned")
                    return
        except PveError:
            pass  # PVE に聞けない間は結果が分からないため、予約を解除しない
        await asyncio.sleep(state.settings.vm_poll_seconds)
    # 予約は残し、ポータルの再起動で確認を再開する
    audit("timeout")


async def _finish_delete(state, row, actor_name):
    """削除の結果を待って、所有権を解除する。タスクが分からなければ VM の有無で確かめる。"""
    vmid, reservation = row["vmid"], row["reservation"]

    def audit(result):
        state.db.audit(actor_name, "vm.delete", result, tenant=row["tenant"], target=f"vm:{vmid}")

    start = time.time()
    absent = 0
    while time.time() - start < state.settings.vm_task_seconds:
        try:
            if row["task_upid"]:
                task = await state.pve.task_status(row["node"], row["task_upid"])
                if task.get("status") == "stopped":
                    if task_succeeded(task):
                        await protection.forget_vm_rules(state, vmid, row["tenant"], actor_name)
                        audit("ok" if state.db.release(vmid, reservation) else "abandoned")
                    else:
                        state.db.cancel_deleting(vmid, reservation)
                        audit("failed")
                    return
            else:
                # VM.Audit がなければ一覧に出ないので、見えないだけの VM を削除済みと誤認する
                visible = "VM.Audit" in await state.pve.vm_token_privileges(vmid)
                # 一度の欠落では判断しない。全接続先に聞けないときは PveError になり、判断を待つ
                absent = absent + 1 if visible and vmid not in await state.pve.vmids_on_every_endpoint() else 0
                if absent >= ABSENT_CHECKS:
                    await protection.forget_vm_rules(state, vmid, row["tenant"], actor_name)
                    audit("ok" if state.db.release(vmid, reservation) else "abandoned")
                    return
        except PveError:
            pass
        await asyncio.sleep(state.settings.vm_poll_seconds)
    # 期限を過ぎても VM が残っていれば、利用者が使えるように戻す
    try:
        if vmid in await state.pve.all_vmids():
            state.db.cancel_deleting(vmid, reservation)
    except PveError:
        pass
    logger.warning("VM の削除の結果を確かめられませんでした。管理者の確認が必要です: %s", vmid)
    audit("timeout")


def _resume_unfinished(state):
    protection.resume_operations(state)
    for row in state.db.unfinished_vms():
        if row["state"] == DELETING:
            _track(state, _finish_delete(state, row, "portal"))
        elif row["task_upid"]:
            _track(state, _finish_create(state, row, "portal"))
        else:
            # 依頼の結果が分からない行は、同じ ID の別の VM を取り込まないよう管理者に任せる
            logger.warning("作成の結果が不明な VM があります: %s", row["vmid"])


@routes.secured("POST", "/api/vms", "vm.create", status_code=202)
async def create_vm(body: CreateVmRequest, request: Request):
    actor = request.state.actor
    state = request.app.state
    settings = state.settings
    tenant_id = actor.user.tenant_id
    if not settings.vm_nodes or not settings.vm_storage:
        raise ApiError(503, "not_configured")
    iso = state.db.iso(body.iso_id)
    network = state.db.tenant_network(tenant_id, body.network_id)
    if iso is None or network is None:
        raise ApiError(400, "invalid_request")

    def audit(result):
        state.db.audit(
            actor.user.username, "vm.create", result, tenant=actor.user.tenant,
            target=f"vm:{body.vmid}", source_ip=client_ip(request),
        )

    # 記録できなければ操作しない
    audit("requested")
    disk_gb = sum(disk.size_gb for disk in body.disks)
    # 範囲の外の VM ID については、PVE に存在するかどうかを問い合わせない
    tenant = next(row for row in state.db.tenants() if row["id"] == tenant_id)
    if tenant["vmid_min"] is None or not tenant["vmid_min"] <= body.vmid <= tenant["vmid_max"]:
        audit("vmid_out_of_range")
        raise ApiError(403, "vmid_out_of_range")
    vms = await state.pve.list_vms()
    if body.vmid in await state.pve.all_vmids():
        audit("vmid_in_use")
        raise ApiError(409, "vmid_in_use")
    node = choose_node(settings.vm_nodes, vms)
    problem = state.db.reserve_vm(tenant_id, body.vmid, body.name, node, body.memory_mb, disk_gb)
    if problem:
        audit(problem)
        raise ApiError(403 if problem == "quota_exceeded" else 409, problem)
    row = {**state.db.owned_vm(tenant_id, body.vmid), "tenant": actor.user.tenant}
    try:
        upid = await state.pve.create_vm(node, create_params(
            settings, body.vmid, body.name, body.memory_mb, [disk.size_gb for disk in body.disks],
            iso["volid"], network["bridge"], network["tag"],
        ))
    except PveError as error:
        if error.definitive:
            state.db.release(body.vmid, row["reservation"])
            audit("failed")
        else:
            # VM ができている可能性があるため、予約を残して管理者の確認を待つ
            audit("unknown")
        raise
    state.db.set_task(body.vmid, row["reservation"], upid)
    _track(state, _finish_create(state, {**row, "task_upid": upid}, actor.user.username))
    audit("accepted")
    return {"accepted": True, "vmid": body.vmid}


@routes.secured("DELETE", "/api/vms/{vmid}", "vm.delete", status_code=202)
async def delete_vm(vmid: VmId, request: Request, delete_backups: bool = False):
    actor = _own_vm_or_404(request, vmid)
    state = request.app.state

    def audit(result):
        state.db.audit(
            actor.user.username, "vm.delete", result, tenant=actor.user.tenant,
            target=f"vm:{vmid}", source_ip=client_ip(request),
        )

    audit("requested")
    result = "failed"
    row = None
    upid = None
    try:
        config = await _verify_identity(state, actor.user.tenant_id, vmid)
        row = state.db.owned_vm(actor.user.tenant_id, vmid)
        # 管理者が割り当てた VM は削除させない
        if row["origin"] == ASSIGNED:
            result = "not_deletable"
            raise ApiError(403, "not_deletable")
        # 取り込まれたディスクは VM のものとは限らない。削除すると一緒に消えるため、管理者が確認する
        if has_unused_disk(config):
            result = "needs_admin"
            raise ApiError(409, "needs_admin")
        status = await state.pve.vm_status(vmid)
        if status.get("status") != "stopped":
            result = "must_be_stopped"
            raise ApiError(409, "must_be_stopped")
        node = await state.pve.node_of(vmid)
        if state.db.operation(vmid):
            result = "busy"
            raise ApiError(409, "busy")
        # HA の変更は確認と依頼の間に ha_lock を持つ。削除中の VM へ HA を設定させない
        async with state.ha_lock:
            marked = state.db.mark_deleting(vmid, node)
        if not marked:
            result = "not_found"
            raise ApiError(404, "not_found")
        row["node"] = node
        result = "deleting"
        # 印を付けたあとはバックアップが増えない。処理の完了との競合を避けるため、ここで読む
        backups = state.db.backups(vmid, actor.user.tenant_id, row["vm_uuid"])
        if backups and not delete_backups:
            state.db.cancel_deleting(vmid, row["reservation"])
            result = "has_backups"
            raise ApiError(409, "has_backups")
        # モードを下げたテナントでも消せるよう、モードではなくロールで判断する
        role_capabilities = state.matrix.capabilities_for(actor.user.roles, max(state.matrix.approved_steps))
        if backups and "vm.backup.delete" not in role_capabilities:
            state.db.cancel_deleting(vmid, row["reservation"])
            result = "backups_forbidden"
            raise ApiError(403, "backups_forbidden")
        if backups:
            _track(state, protection.delete_backups_then_vm(
                state, {**row, "tenant": actor.user.tenant}, backups, actor.user.username,
            ))
            result = "accepted_with_backups"
            return {"accepted": True}
        upid = await state.pve.delete_vm(vmid, node)
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    except PveError as error:
        if result == "deleting":
            # 拒否されたなら元に戻す。結果が不明なら、VM の有無を確かめ続ける
            result = "unknown"
            if error.definitive:
                state.db.cancel_deleting(vmid, row["reservation"])
                result = "failed"
        raise
    finally:
        if result in ("accepted", "unknown"):
            state.db.set_task(vmid, row["reservation"], upid)
            _track(state, _finish_delete(
                state, {**row, "task_upid": upid, "tenant": actor.user.tenant}, actor.user.username,
            ))
        audit(result)
    return {"accepted": True}


@routes.secured("GET", "/api/catalog/isos", "catalog.iso")
def catalog_isos(request: Request):
    return [{"id": iso["id"], "name": iso["display_name"]} for iso in request.app.state.db.isos()]


@routes.secured("GET", "/api/catalog/networks", "catalog.network")
def catalog_networks(request: Request):
    networks = request.app.state.db.tenant_networks(request.state.actor.user.tenant_id)
    return [{"id": network["id"], "name": network["display_name"]} for network in networks]


@routes.secured("GET", "/api/vms/{vmid}", "vm.status")
async def vm_status(vmid: VmId, request: Request):
    actor = _own_vm_or_404(request, vmid)
    state = request.app.state
    try:
        await _verify_identity(state, actor.user.tenant_id, vmid)
        status = await state.pve.vm_status(vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    return {"status": _public_status(status.get("status")), "uptime": int(status.get("uptime", 0))}


@routes.secured("POST", "/api/vms/{vmid}/power", "vm.power", status_code=202)
async def vm_power(vmid: VmId, body: PowerRequest, request: Request):
    actor = _own_vm_or_404(request, vmid)
    state = request.app.state

    def audit(result):
        state.db.audit(
            actor.user.username, f"vm.power.{body.action}", result, tenant=actor.user.tenant,
            target=f"vm:{vmid}", source_ip=client_ip(request),
        )

    # 記録できなければ操作しない
    audit("requested")
    result = "failed"
    try:
        await _verify_identity(state, actor.user.tenant_id, vmid)
        await state.pve.power(vmid, body.action)
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"accepted": True}


@routes.secured("POST", "/api/vms/{vmid}/console", "vm.console", status_code=201)
async def vm_console(vmid: VmId, request: Request):
    actor = _own_vm_or_404(request, vmid)
    state = request.app.state
    try:
        await _verify_identity(state, actor.user.tenant_id, vmid)
        status = await state.pve.vm_status(vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    if status.get("status") != "running":
        raise ApiError(409, "not_running")
    token = state.console_grants.issue(actor.session_hash, vmid)
    if token is None:
        raise ApiError(429, "too_many_requests")
    state.db.audit(
        actor.user.username, "vm.console.grant", "ok", tenant=actor.user.tenant,
        target=f"vm:{vmid}", source_ip=client_ip(request),
    )
    return {"path": f"{CONSOLE_PATH}{token}"}


def _console_allowed(state, actor, vmid):
    if actor is None:
        return False
    row = state.db.owned_vm(actor.user.tenant_id, vmid)
    if not _visible(row, actor):
        return False
    if "desktop.console" in actor.capabilities and row["desktop_user_id"] == actor.user.id:
        return True
    return "vm.console" in actor.capabilities


@routes.secured("POST", "/api/desktop/console", "desktop.console", status_code=201)
async def desktop_console(request: Request, response: Response, start: bool = True):
    """アカウントに紐付いた VM へ接続する。利用者は VM を指定できない。

    自動の再接続は start=false で呼ぶ。止められた VM を、開いたままのタブが起動しないようにする。
    """
    actor = request.state.actor
    state = request.app.state
    vmid = state.db.desktop_vmid(actor.user.id)

    def audit(action, result):
        state.db.audit(
            actor.user.username, action, result, tenant=actor.user.tenant,
            target=f"vm:{vmid}" if vmid else None, source_ip=client_ip(request),
        )

    if vmid is None:
        _audit_denial(state, actor, "desktop.console", "not_found", source_ip=client_ip(request))
        raise ApiError(404, "not_found")
    try:
        await _verify_identity(state, actor.user.tenant_id, vmid)
        status = await state.pve.vm_status(vmid)
        if status.get("status") != "running":
            if not start:
                raise ApiError(409, "not_running")
            await _start_desktop(state, vmid, status.get("status"), audit)
            response.status_code = 202
            return {"state": "starting"}
    except VmNotFound:
        audit("desktop.console", "not_found")
        raise ApiError(404, "not_found") from None
    # 起動を確かめたので、次に止まったときの依頼を待たせない
    state.desktop_starts.pop(vmid, None)
    token = state.console_grants.issue(actor.session_hash, vmid)
    if token is None:
        raise ApiError(429, "too_many_requests")
    audit("desktop.console.grant", "ok")
    return {"path": f"{CONSOLE_PATH}{token}"}


async def _start_desktop(state, vmid, status, audit):
    # 起動を待つ間は利用者の画面が再試行するため、同じ VM へ重ねて依頼しない
    now = time.time()
    if status != "stopped" or now - state.desktop_starts.get(vmid, 0) < DESKTOP_START_SECONDS:
        return
    audit("desktop.start", "requested")
    state.desktop_starts[vmid] = now
    try:
        await state.pve.power(vmid, "start")
    except PveError as error:
        # 届いた可能性があれば、切り替え先へ重ねて送らないよう、待ち時間を残す
        if error.definitive:
            state.desktop_starts.pop(vmid, None)
        audit("desktop.start", "failed")
        raise
    audit("desktop.start", "accepted")


async def _serve_console(websocket):
    state = websocket.app.state
    path = websocket.url.path
    grant = state.console_grants.redeem(path.removeprefix(CONSOLE_PATH)) if path.startswith(CONSOLE_PATH) else None
    actor = session_actor(state, websocket.cookies)
    ip = client_ip(websocket)
    if actor is None:
        # 匿名の接続で監査ログを増やされないよう、記録せずに拒否する
        await websocket.close(code=1008)
        return
    connections = state.console_connections
    if (
        grant is None
        or websocket.headers.get("origin") != state.settings.origin
        or actor.session_hash != grant.session_hash
        or not _console_allowed(state, actor, grant.vmid)
        or connections.get(actor.user.id, 0) >= state.settings.console_max_connections
    ):
        _audit_denial(
            state, actor, "vm.console.connect", "denied",
            target=f"vm:{grant.vmid}" if grant else None, source_ip=ip,
        )
        await websocket.close(code=1008)
        return

    def audit(result, action="vm.console.connect"):
        state.db.audit(
            actor.user.username, action, result, tenant=actor.user.tenant,
            target=f"vm:{grant.vmid}", source_ip=ip,
        )

    connections[actor.user.id] = connections.get(actor.user.id, 0) + 1
    try:
        await _relay_console(state, websocket, actor, grant, audit)
    finally:
        connections[actor.user.id] -= 1
        if connections[actor.user.id] <= 0:
            del connections[actor.user.id]


async def _relay_console(state, websocket, actor, grant, audit):
    upstream = None
    try:
        await _verify_identity(state, actor.user.tenant_id, grant.vmid)
        ticket, upstream = await state.pve.open_console(grant.vmid)
        upstream_stream = ByteStream(upstream.recv, upstream.send)
        await asyncio.wait_for(authenticate_upstream(upstream_stream, ticket), HANDSHAKE_SECONDS)
    except (PveError, VmNotFound, RfbError, TimeoutError, ConnectionClosed):
        audit("failed")
        await websocket.close(code=1011)
        if upstream is not None:
            await upstream.close()
        return

    connected = False
    try:
        subprotocols = websocket.scope.get("subprotocols", [])
        await websocket.accept(subprotocol="binary" if "binary" in subprotocols else None)
        browser_stream = ByteStream(websocket.receive_bytes, websocket.send_bytes)
        await asyncio.wait_for(greet_browser(browser_stream), HANDSHAKE_SECONDS)
        audit("ok")
        connected = True

        def still_allowed():
            return _console_allowed(state, session_actor(state, websocket.cookies), grant.vmid)

        await relay(
            MessagePipe(browser_stream, websocket.receive_bytes, websocket.send_bytes),
            MessagePipe(upstream_stream, upstream.recv, upstream.send),
            lambda: forward_server_init(upstream_stream, websocket.send_bytes),
            state.settings.console_max_seconds, still_allowed, state.settings.console_recheck_seconds,
        )
    except (RfbError, TimeoutError, WebSocketDisconnect, KeyError):
        # ブラウザ側の切断や不正な通信。上流を閉じて終える
        if not connected:
            audit("failed")
    finally:
        await upstream.close()
        if connected:
            audit("ok", action="vm.console.disconnect")
        # 相手がすでに切断していれば、閉じる処理は失敗する
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close()


class BodyLimit:
    """上限を超える本文を、メモリへ読み込む前に拒否する。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length", b"0")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            await JSONResponse({"error": "too_large"}, status_code=413)(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            # Content-Length のないチャンク転送は、読みながら数える
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise ApiError(413, "too_large")
            return message

        await self.app(scope, limited_receive, send)


class WebSocketGateway:
    """WebSocket の入口。コンソール以外はすべて拒否する。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await _serve_console(WebSocket(scope, receive, send))
        else:
            await self.app(scope, receive, send)


async def _check_token(state):
    """モードとトークンの権限のずれを記録する。ポータル全体は止めない。"""
    highest = max((tenant["mode"] for tenant in state.db.tenants()), default=1)
    required = state.matrix.privileges_for_mode(highest)
    scoped = highest <= state.matrix.vm_acl_max_mode
    vm_held = {}
    try:
        held = await state.pve.token_privileges()
        if scoped and required - held:
            # VM ごとの ACL では、ポータルが扱う VM をそれぞれ確かめる
            for vmid in state.db.ready_vmids():
                vm_held[vmid] = await state.pve.vm_token_privileges(vmid)
    except PveError:
        logger.warning("PVE トークンの権限を確認できませんでした")
        return
    if required - held and not scoped:
        logger.warning("PVE トークンの権限が最高モード %s に足りません: %s", highest, sorted(required - held))
    if held - required:
        logger.warning("PVE トークンに最高モード %s では不要な権限があります: %s", highest, sorted(held - required))
    if not required - held and held and scoped:
        logger.warning("PVE トークンの ACL が / にあります。最高モード %s なら VM ごとの ACL に絞れます", highest)
    _warn_vm_acl(vm_held, required, highest)
    await _check_ha_token(state, highest)


def _warn_vm_acl(vm_held, required, highest):
    lacking = sorted(vmid for vmid, privileges in vm_held.items() if required - set(privileges))
    if lacking:
        logger.warning("PVE トークンの権限が最高モード %s に足りない VM があります。ACL を設定してください: %s", highest, lacking)
    excess = set().union(*vm_held.values()) - required if vm_held else set()
    if excess:
        logger.warning("PVE トークンに最高モード %s では不要な権限があります: %s", highest, sorted(excess))
    # 継承があると、ACL のない VM にも届く
    if any(any(privileges.values()) for privileges in vm_held.values()):
        logger.warning("PVE トークンの VM の権限が下位へ継承されています。ACL を propagate 0 にしてください")


async def _check_ha_token(state, highest):
    required = state.matrix.ha_privileges_for_mode(highest)
    if not required:
        return
    if state.pve_ha is None:
        logger.warning("portal-ha トークンが設定されていません。HA とアフィニティを使えません")
        return
    try:
        held = await state.pve_ha.privileges()
    except PveError:
        logger.warning("portal-ha トークンの権限を確認できませんでした")
        return
    if required - set(held):
        logger.warning("portal-ha トークンの権限が足りません: %s", sorted(required - set(held)))
    # 継承があると、ノードのシェルの API まで呼べる
    if any(held.values()):
        logger.warning("portal-ha トークンの権限が下位へ継承されています。ACL を propagate 0 にしてください")


def _security_headers(response, origin):
    websocket_origin = origin.replace("https://", "wss://", 1)
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; connect-src 'self' {websocket_origin}; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Strict-Transport-Security"] = "max-age=31536000"


async def _check_endpoints(client, ha_client, minimum):
    """切り替え先も含めて確かめる。止まっているノードがあっても、残りのノードで起動する。
    確かめられなかった接続先は、次の起動まで使わない。"""
    versions = await client.endpoint_versions()
    usable = [index for index, version in enumerate(versions) if version is not None]
    if not usable:
        raise PveError("PVE_API_URL のどの接続先も使えません")
    for position, version in enumerate(versions, 1):
        if version is None:
            logger.warning("PVE_API_URL の %d 番目を使えません。サービスを再起動するまで切り替え先にしません", position)
        elif not supports(version, minimum):
            raise RuntimeError(f"PVE {minimum} 以降が必要です（PVE_API_URL の {position} 番目: {version}）")
    client.keep_endpoints(usable)
    if ha_client is not None:
        ha_client.keep_endpoints(usable)


def install_error_handlers(app, origin):
    """応答に入力や内部の情報を含めないよう、エラーを固定の形にする。管理者用のアプリでも使う。"""
    @app.exception_handler(HTTPException)
    async def http_error(_request, error):
        code = error.detail if isinstance(error, ApiError) else "not_found" if error.status_code == 404 else "invalid_request"
        return JSONResponse({"error": code}, status_code=error.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _error):
        # FastAPI の既定は入力を応答に含めるため、固定の応答に置き換える。
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    @app.exception_handler(PveError)
    async def pve_error(_request, _error):
        return JSONResponse({"error": "upstream_unavailable"}, status_code=502)

    @app.exception_handler(sqlite3.Error)
    async def database_error(_request, _error):
        return JSONResponse({"error": "unavailable"}, status_code=503)

    @app.exception_handler(Exception)
    async def unexpected_error(_request, _error):
        # ミドルウェアの外で応答するため、ここでもヘッダーを付ける
        response = JSONResponse({"error": "internal_error"}, status_code=500)
        response.headers["Cache-Control"] = "no-store"
        _security_headers(response, origin)
        return response


def create_app(settings=None, pve=None, db=None, pve_ha=None):
    settings = settings or Settings.from_env()
    matrix = load_matrix(settings.matrix_file)
    client = pve or PveClient(
        settings.pve_api_urls, settings.pve_token_id, settings.pve_token_secret, settings.pve_ca_file,
    )
    ha_client = pve_ha
    if ha_client is None and settings.pve_ha_token_secret:
        ha_client = PveHaClient(
            settings.pve_api_urls, settings.pve_ha_token_id, settings.pve_ha_token_secret, settings.pve_ca_file,
        )

    @asynccontextmanager
    async def lifespan(app):
        await _check_endpoints(client, ha_client, matrix.pve_minimum)
        await _check_token(app.state)
        _resume_unfinished(app.state)
        yield
        for task in list(app.state.background_tasks):
            task.cancel()
        await client.aclose()
        if ha_client is not None:
            await ha_client.aclose()
        app.state.password_pool.shutdown(wait=False)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.matrix = matrix
    app.state.pve = client
    app.state.pve_ha = ha_client
    app.state.db = db or Database(settings.db_path)
    app.state.console_grants = ConsoleGrants(settings.console_token_seconds)
    app.state.console_connections = {}
    app.state.background_tasks = set()
    app.state.desktop_starts = {}
    app.state.action_limiter = auth.ActionLimiter()
    app.state.read_limiter = auth.ActionLimiter(auth.READS_PER_MINUTE)
    app.state.denial_limiter = auth.ActionLimiter(auth.RECORDED_DENIALS_PER_MINUTE)
    app.state.login_guard = auth.LoginGuard()
    app.state.password_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="password")
    app.state.ha_lock = asyncio.Lock()
    app.include_router(routes.router)
    app.add_middleware(WebSocketGateway)
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Cookie の SameSite に加え、変更操作では Origin も検証する。
        if request.method in MUTATING and request.headers.get("origin") != settings.origin:
            response = JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            response = await call_next(request)
        if request.url.path.startswith(("/api/", f"{ADMIN_PREFIX}/api/")):
            response.headers["Cache-Control"] = "no-store"
        _security_headers(response, settings.origin)
        return response

    install_error_handlers(app, settings.origin)

    if settings.admin_gui == ADMIN_GUI_SAME_ORIGIN:
        # 静的ファイルより先に置く。off と separate-listener のときは経路を作らず、/admin 以下は存在しない経路と同じになる
        install_pages(app, ADMIN_PREFIX)
        app.mount(ADMIN_PREFIX, create_admin_app(app.state, settings.origin), name="admin")
    elif settings.admin_gui == ADMIN_GUI_SEPARATE:
        # 別のポートで待ち受けるアプリ。__main__.py が起動する
        app.state.admin_site = create_admin_site(app.state)
    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


# 共通処理を定義したあとで読み込む。経路は routes に登録される
from . import protection  # noqa: E402
