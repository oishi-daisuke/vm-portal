"""ステップ3の経路。対象はポータルで作成した VM だけで、VM ごとに同時に 1 件の処理だけを動かす。"""
import asyncio
import logging
import secrets
import sqlite3
import time
from typing import Annotated, Literal

from fastapi import Path as FastApiPath
from fastapi import Request
from pydantic import Field

from .app import (
    ApiError,
    StrictModel,
    VmId,
    _audit_denial,
    _finish_delete,
    _own_vm_or_404,
    _track,
    _verify_identity,
    client_ip,
    routes,
)
from .db import BACKUP_DELETE, BACKUP_RESTORE, BACKUP_RUN, CREATED, READY, SNAPSHOT_DELETE, SNAPSHOT_ROLLBACK
from .profile import MAX_BACKUPS, MAX_SNAPSHOTS
from .pve import PveError, VmNotFound, task_started_at, task_succeeded, vm_config_digest, vm_identity

logger = logging.getLogger("vm_portal")

ItemId = Annotated[str, FastApiPath(pattern=r"^[0-9a-f]{16}$")]
# 表示名は PVE へ渡さない。画面は textContent で表示する
DISPLAY_NAME = r"^[^\x00-\x1f\x7f]{1,40}$"
LIMIT_CODES = {"snapshot_limit", "backup_limit", "backup_capacity"}
RuleId = Annotated[str, FastApiPath(pattern=r"^vp[0-9a-f]{16}$")]
MAX_RULE_VMS = 8


class SnapshotRequest(StrictModel):
    name: Annotated[str, Field(pattern=DISPLAY_NAME)]


class HaRequest(StrictModel):
    enabled: bool


class RuleRequest(StrictModel):
    vmids: Annotated[list[Annotated[int, Field(ge=100, le=999_999_999)]], Field(min_length=2, max_length=MAX_RULE_VMS)]
    affinity: Literal["positive", "negative"]


def _protectable(request, vmid):
    """自テナントの、ポータルで作成した VM だけを対象にする。リストアなどは VM を丸ごと置き換えるため。"""
    actor = _own_vm_or_404(request, vmid)
    row = request.app.state.db.owned_vm(actor.user.tenant_id, vmid)
    if row["origin"] != CREATED:
        raise ApiError(403, "not_supported")
    return actor


def _auditor(request, actor, action, vmid):
    state = request.app.state

    def audit(result):
        state.db.audit(
            actor.user.username, action, result, tenant=actor.user.tenant,
            target=f"vm:{vmid}", source_ip=client_ip(request),
        )
    return audit


def _raise_problem(problem):
    if problem == "not_found":
        raise ApiError(404, "not_found")
    raise ApiError(403 if problem in LIMIT_CODES else 409, problem)


async def _identity_and_node(state, actor, vmid):
    config = await _verify_identity(state, actor.user.tenant_id, vmid)
    return config, await state.pve.node_of(vmid)


async def _start_operation(state, op, tenant, call):
    """PVE へ依頼して、タスクの結果を裏で待つ。"""
    try:
        upid = await call()
    except PveError as error:
        if error.definitive:
            state.db.finish_operation(op, succeeded=False)
        else:
            # 処理された可能性があるため、管理者の確認を待つ
            logger.warning("処理の結果が不明な VM があります: %s", op["vmid"])
        raise
    state.db.set_operation_task(op, upid)
    _track(state, _watch_operation(state, {**op, "task_upid": upid, "tenant": tenant}))


async def _watch_operation(state, op):
    def audit(result):
        state.db.audit(op["actor"], f"vm.{op['kind']}", result, tenant=op["tenant"], target=f"vm:{op['vmid']}")

    start = time.time()
    while time.time() - start < state.settings.vm_operation_seconds:
        try:
            task = await state.pve.task_status(op["node"], op["task_upid"])
            if task.get("status") == "stopped":
                succeeded = task_succeeded(task)
                backup = None
                result = "ok" if succeeded else "failed"
                if succeeded and op["kind"] == BACKUP_RUN:
                    backup = await _find_new_backup(state, op)
                    if backup is None:
                        succeeded, result = False, "ambiguous"
                        logger.warning("完成したバックアップを特定できません: %s", op["vmid"])
                finished = state.db.finish_operation(op, succeeded, backup)
                audit(result if finished else "abandoned")
                if finished and op["kind"] == BACKUP_RESTORE and not succeeded:
                    await _record_failed_restore(state, op)
                return
        except (PveError, sqlite3.Error):
            pass  # 結果を確かめられない、または記録できない間は、処理を残して再試行する
        await asyncio.sleep(state.settings.vm_poll_seconds)
    # 処理は残し、ポータルの再起動で確認を再開する
    audit("timeout")


async def _record_failed_restore(state, op):
    """失敗で VM の固有値が消えていれば、管理者が回復するまで一覧に残す。"""
    vmid = op["vmid"]
    try:
        identity = vm_identity(await state.pve.vm_config(vmid, node=op["node"]))
    except PveError:
        identity = None
    if identity != state.db.vm_uuid(vmid):
        state.db.mark_restore_failed(vmid)
        logger.warning("リストアに失敗して、VM を確認できません: %s", vmid)


def _backup_storage(state):
    storage = state.settings.backup_storage or state.settings.vm_storage
    if not storage:
        raise ApiError(503, "not_configured")
    return storage


async def _find_new_backup(state, op):
    """タスクの開始後に作られた、記録のないボリュームが 1 件だけなら返す。
    管理者の定期バックアップと重なると区別できないため、所有権に結び付けない。"""
    started = task_started_at(op["task_upid"]) or 0
    known = state.db.known_backup_volids(op["vmid"])
    content = await state.pve.list_backups(op["vmid"], op["node"], _backup_storage(state))
    found = [
        item for item in content
        if item.get("vmid") == op["vmid"] and item["volid"] not in known and item.get("ctime", 0) >= started
    ]
    if len(found) != 1:
        return None
    return {"volid": found[0]["volid"], "size": found[0].get("size", 0), "ctime": found[0].get("ctime", started)}


def resume_operations(state):
    for op in state.db.unfinished_operations():
        if op["task_upid"]:
            _track(state, _watch_operation(state, op))
        else:
            logger.warning("処理の結果が不明な VM があります: %s", op["vmid"])


def _is_restoring(state, vmid):
    """リストアの間は PVE の設定から VM の固有値が消える。VM を見失ったと判断しない。"""
    op = state.db.operation(vmid)
    return op is not None and op["kind"] == BACKUP_RESTORE


@routes.secured("GET", "/api/vms/{vmid}/snapshots", "vm.snapshot.read")
async def list_snapshots(vmid: VmId, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    if _is_restoring(state, vmid):
        return {"items": [], "limit": MAX_SNAPSHOTS, "busy": True}
    try:
        config, node = await _identity_and_node(state, actor, vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    uuid = vm_identity(config)
    present = {item.get("name") for item in await state.pve.list_snapshots(vmid, node)}
    rows = state.db.snapshots(vmid, uuid)
    # リストアや管理者の操作で消えたものは数えない
    missing = [row["id"] for row in rows if row["state"] == READY and row["snapname"] not in present]
    state.db.forget_snapshots(missing)
    return {
        "items": [
            {"id": row["id"], "name": row["display_name"], "created_at": int(row["created_at"]), "state": row["state"]}
            for row in rows if row["id"] not in missing
        ],
        "limit": MAX_SNAPSHOTS,
        "busy": state.db.operation(vmid) is not None,
    }


@routes.secured("POST", "/api/vms/{vmid}/snapshots", "vm.snapshot.write", status_code=202)
async def create_snapshot(vmid: VmId, body: SnapshotRequest, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    audit = _auditor(request, actor, "vm.snapshot.create", vmid)
    audit("requested")
    result = "failed"
    try:
        config, node = await _identity_and_node(state, actor, vmid)
        problem, op, snapname = state.db.begin_snapshot(
            vmid, vm_identity(config), body.name, node, actor.user.username, MAX_SNAPSHOTS, vm_config_digest(config),
        )
        if problem:
            result = problem
            _raise_problem(problem)
        await _start_operation(
            state, op, actor.user.tenant, lambda: state.pve.create_snapshot(vmid, node, snapname),
        )
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"accepted": True}


async def _change_snapshot(request, vmid, snapshot_id, kind, must_be_stopped, make_call):
    actor = _protectable(request, vmid)
    state = request.app.state
    audit = _auditor(request, actor, f"vm.{kind}", vmid)
    audit("requested")
    result = "failed"
    try:
        config, node = await _identity_and_node(state, actor, vmid)
        uuid = vm_identity(config)
        snapshot = state.db.snapshot(vmid, uuid, snapshot_id)
        if snapshot is None:
            result = "not_found"
            raise ApiError(404, "not_found")
        # 管理者が変えた設定（隔離のためのネットワークなど）を、利用者の操作で元に戻させない
        if kind == SNAPSHOT_ROLLBACK and snapshot["config_digest"] != vm_config_digest(config):
            result = "config_changed"
            raise ApiError(409, "config_changed")
        if must_be_stopped and (await state.pve.vm_status(vmid, node=node)).get("status") != "stopped":
            result = "must_be_stopped"
            raise ApiError(409, "must_be_stopped")
        problem, op = state.db.begin_snapshot_change(vmid, uuid, snapshot_id, kind, node, actor.user.username)
        if problem:
            result = problem
            _raise_problem(problem)
        await _start_operation(state, op, actor.user.tenant, lambda: make_call(state, node, snapshot["snapname"]))
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"accepted": True}


@routes.secured("DELETE", "/api/vms/{vmid}/snapshots/{snapshot_id}", "vm.snapshot.write", status_code=202)
async def delete_snapshot(vmid: VmId, snapshot_id: ItemId, request: Request):
    return await _change_snapshot(
        request, vmid, snapshot_id, SNAPSHOT_DELETE, False,
        lambda state, node, snapname: state.pve.delete_snapshot(vmid, node, snapname),
    )


@routes.secured("POST", "/api/vms/{vmid}/snapshots/{snapshot_id}/rollback", "vm.snapshot.rollback", status_code=202)
async def rollback_snapshot(vmid: VmId, snapshot_id: ItemId, request: Request):
    return await _change_snapshot(
        request, vmid, snapshot_id, SNAPSHOT_ROLLBACK, True,
        lambda state, node, snapname: state.pve.rollback_snapshot(vmid, node, snapname),
    )


def _public_backup(row, missing=False):
    return {
        "id": row["id"], "created_at": int(row["created_at"]), "size_bytes": row["size_bytes"],
        "state": "missing" if missing else row["state"],
    }


@routes.secured("GET", "/api/vms/{vmid}/backups", "vm.backup.read")
async def list_backups(vmid: VmId, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    tenant_id = actor.user.tenant_id
    if _is_restoring(state, vmid):
        uuid = state.db.owned_vm_uuid(tenant_id, vmid)
        return {
            "items": [_public_backup(row) for row in state.db.backups(vmid, tenant_id, uuid)],
            "limit": MAX_BACKUPS,
            "busy": True,
            "capacity": state.db.backup_capacity(tenant_id),
        }
    try:
        config, node = await _identity_and_node(state, actor, vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    rows = state.db.backups(vmid, tenant_id, vm_identity(config))
    content = await state.pve.list_backups(vmid, node, _backup_storage(state))
    present = {item.get("volid") for item in content}
    # PVE にあっても記録のないものは見せない。一覧にないだけでは消えたと確定できないため、記録と使用量は残す
    return {
        "items": [_public_backup(row, row["state"] == READY and row["volid"] not in present) for row in rows],
        "limit": MAX_BACKUPS,
        "busy": state.db.operation(vmid) is not None,
        "capacity": state.db.backup_capacity(tenant_id),
    }


@routes.secured("POST", "/api/vms/{vmid}/backups", "vm.backup.run", status_code=202)
async def run_backup(vmid: VmId, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    audit = _auditor(request, actor, f"vm.{BACKUP_RUN}", vmid)
    audit("requested")
    result = "failed"
    try:
        storage = _backup_storage(state)
        config, node = await _identity_and_node(state, actor, vmid)
        problem, op = state.db.begin_backup(
            vmid, actor.user.tenant_id, vm_identity(config), node, actor.user.username, MAX_BACKUPS,
            vm_config_digest(config),
        )
        if problem:
            result = problem
            _raise_problem(problem)
        await _start_operation(state, op, actor.user.tenant, lambda: state.pve.run_backup(vmid, node, storage))
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"accepted": True}


async def _change_backup(request, vmid, backup_id, kind, must_be_stopped, make_call):
    actor = _protectable(request, vmid)
    state = request.app.state
    tenant_id = actor.user.tenant_id
    audit = _auditor(request, actor, f"vm.{kind}", vmid)
    audit("requested")
    result = "failed"
    try:
        config, node = await _identity_and_node(state, actor, vmid)
        uuid = vm_identity(config)
        # 所有権の照合は DB だけで行う。PVE のボリューム名を利用者から受け取らない
        backup = state.db.backup(vmid, tenant_id, uuid, backup_id)
        if backup is None or not backup["volid"]:
            result = "not_found"
            raise ApiError(404, "not_found")
        # 管理者が変えた設定（隔離のためのネットワークなど）を、利用者の操作で元に戻させない
        if kind == BACKUP_RESTORE and backup["config_digest"] != vm_config_digest(config):
            result = "config_changed"
            raise ApiError(409, "config_changed")
        if must_be_stopped and (await state.pve.vm_status(vmid, node=node)).get("status") != "stopped":
            result = "must_be_stopped"
            raise ApiError(409, "must_be_stopped")
        problem, op = state.db.begin_backup_change(vmid, tenant_id, uuid, backup_id, kind, node, actor.user.username)
        if problem:
            result = problem
            _raise_problem(problem)
        await _start_operation(state, op, actor.user.tenant, lambda: make_call(state, node, backup["volid"]))
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"accepted": True}


@routes.secured("POST", "/api/vms/{vmid}/backups/{backup_id}/restore", "vm.backup.restore", status_code=202)
async def restore_backup(vmid: VmId, backup_id: ItemId, request: Request):
    return await _change_backup(
        request, vmid, backup_id, BACKUP_RESTORE, True,
        lambda state, node, volid: state.pve.restore_backup(vmid, node, volid),
    )


@routes.secured("DELETE", "/api/vms/{vmid}/backups/{backup_id}", "vm.backup.delete", status_code=202)
async def delete_backup(vmid: VmId, backup_id: ItemId, request: Request):
    return await _change_backup(
        request, vmid, backup_id, BACKUP_DELETE, False,
        lambda state, node, volid: state.pve.delete_volume(node, volid),
    )


async def _wait_task(state, node, upid):
    """タスクの結果を待つ。分からないまま期限を過ぎたら None を返す。"""
    start = time.time()
    while time.time() - start < state.settings.vm_task_seconds:
        try:
            task = await state.pve.task_status(node, upid)
            if task.get("status") == "stopped":
                return task_succeeded(task)
        except PveError:
            pass
        await asyncio.sleep(state.settings.vm_poll_seconds)
    return None


async def delete_backups_then_vm(state, row, backups, actor_name):
    """同意を得たバックアップを先に消してから、VM を削除する。失敗したら VM を残して利用者に戻す。"""
    vmid, reservation, node = row["vmid"], row["reservation"], row["node"]

    def stop(result):
        state.db.cancel_deleting(vmid, reservation)
        state.db.audit(actor_name, "vm.delete", result, tenant=row["tenant"], target=f"vm:{vmid}")

    try:
        for backup in backups:
            # 一覧にないだけでは消えたと確定できないため、必ず依頼する
            if not await _wait_task(state, node, await state.pve.delete_volume(node, backup["volid"])):
                stop("backup_delete_failed")
                return
            state.db.delete_backup(backup["id"])
            state.db.audit(actor_name, "vm.backup.delete", "ok", tenant=row["tenant"], target=f"vm:{vmid}")
    except (PveError, sqlite3.Error):
        stop("backup_delete_failed")
        return
    try:
        upid = await state.pve.delete_vm(vmid, node)
    except PveError as error:
        if error.definitive:
            stop("vm_delete_failed")
            return
        upid = None  # 処理された可能性がある。VM の有無を確かめ続ける
    state.db.set_task(vmid, reservation, upid)
    await _finish_delete(state, {**row, "task_upid": upid}, actor_name)


def _ha_client(state):
    if state.pve_ha is None:
        raise ApiError(503, "not_configured")
    return state.pve_ha


@routes.secured("GET", "/api/vms/{vmid}/ha", "vm.ha.read")
async def read_ha(vmid: VmId, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    ha = _ha_client(state)
    try:
        if _is_restoring(state, vmid):
            # リストアの間は固有値が消える。別の固有値なら、別の VM に入れ替わっている
            identity = vm_identity(await state.pve.vm_config(vmid))
            if identity not in (None, state.db.vm_uuid(vmid)):
                raise VmNotFound(vmid)
        else:
            await _verify_identity(state, actor.user.tenant_id, vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    return {"enabled": vmid in await ha.ha_vmids()}


@routes.secured("PUT", "/api/vms/{vmid}/ha", "vm.ha.write")
async def write_ha(vmid: VmId, body: HaRequest, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
    ha = _ha_client(state)
    audit = _auditor(request, actor, "vm.ha.enable" if body.enabled else "vm.ha.disable", vmid)
    audit("requested")
    result = "failed"
    try:
        # HA の設定はクラスタで 1 つ。ルールとの確認と変更の間に、他の変更を挟まない
        async with state.ha_lock:
            await _verify_identity(state, actor.user.tenant_id, vmid)
            if state.db.operation(vmid):
                result = "busy"
                raise ApiError(409, "busy")
            await _forget_stale_rules(state, actor.user.tenant_id)
            enabled = vmid in await ha.ha_vmids()
            if body.enabled and not enabled:
                # 電源の状態に合わせる。既定の started では、停止中の VM が起動する
                status = (await state.pve.vm_status(vmid)).get("status")
                await ha.enable_ha(vmid, "stopped" if status == "stopped" else "started")
            elif enabled and not body.enabled:
                if state.db.rule_of_vm(vmid) or await _in_other_rule(state, actor.user.tenant_id, [vmid]):
                    result = "in_rule"
                    raise ApiError(409, "in_rule")
                await ha.disable_ha(vmid)
        result = "ok"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        audit(result)
    return {"enabled": body.enabled}


async def _forget_stale_rules(state, tenant_id):
    """管理者が PVE で消したルールを記録から外す。"""
    present = await state.pve_ha.affinity_rule_ids()
    stale = [rule for rule in state.db.rules(tenant_id) if rule["id"] not in present]
    if not stale:
        return  # 止まったノードで待たないよう、全接続先には消すときだけ聞く
    try:
        present = await state.pve_ha.rule_ids_on_every_endpoint()
    except PveError:
        logger.warning("全接続先に聞けないので、PVE にないルールの記録を残します")
        return
    for rule in stale:
        if rule["id"] not in present:
            state.db.delete_rule(rule["id"])


async def _in_other_rule(state, tenant_id, vmids, rule_id=None):
    """ポータルの記録にないルール（管理者が作ったもの）が VM を含むか。
    矛盾するルールは PVE で無効になり、そのルールの他の VM にも影響する。"""
    mine = {rule["id"] for rule in state.db.rules(tenant_id)}
    wanted = {f"vm:{vmid}" for vmid in vmids}
    for rule in await state.pve_ha.affinity_rules():
        if rule["rule"] not in mine and rule["rule"] != rule_id and wanted & set(rule.get("resources", "").split(",")):
            return True
    return False


def _public_rule(rule):
    return {"id": rule["id"], "vmids": rule["vmids"], "affinity": rule["affinity"]}


@routes.secured("GET", "/api/affinity-rules", "vm.affinity.read")
async def list_rules(request: Request):
    actor = request.state.actor
    state = request.app.state
    _ha_client(state)
    async with state.ha_lock:
        await _forget_stale_rules(state, actor.user.tenant_id)
        return {"items": [_public_rule(rule) for rule in state.db.rules(actor.user.tenant_id)]}


def _check_rule_shape(state, body):
    """PVE へ問い合わせる前に、入力だけで分かる問題を拒否する。"""
    if len(set(body.vmids)) != len(body.vmids):
        raise ApiError(400, "invalid_request")


async def _check_rule_vms(request, body, rule_id=None):
    """全ての VM が自テナントの、ポータルで作成した HA 有効な VM であることを確かめる。"""
    actor = request.state.actor
    state = request.app.state
    for vmid in body.vmids:
        _protectable(request, vmid)
    # negative のルールはノードより多い VM を分けられず、PVE で無効になる。ノード数が分かるため、所有権の確認のあとで見る
    if body.affinity == "negative" and len(body.vmids) > len(state.settings.vm_nodes):
        raise ApiError(400, "too_many_vms")
    try:
        for vmid in body.vmids:
            await _verify_identity(state, actor.user.tenant_id, vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    if not set(body.vmids) <= await state.pve_ha.ha_vmids():
        raise ApiError(409, "ha_required")
    for vmid in body.vmids:
        current = state.db.rule_of_vm(vmid)
        if current and current["id"] != rule_id:
            raise ApiError(409, "already_in_rule")
    if await _in_other_rule(state, actor.user.tenant_id, body.vmids, rule_id):
        raise ApiError(409, "already_in_rule")


def _rule_auditor(request, actor, action, target):
    state = request.app.state

    def audit(result):
        state.db.audit(
            actor.user.username, action, result, tenant=actor.user.tenant, target=target, source_ip=client_ip(request),
        )
    return audit


@routes.secured("POST", "/api/affinity-rules", "vm.affinity.write", status_code=201)
async def create_rule(body: RuleRequest, request: Request):
    actor = request.state.actor
    state = request.app.state
    ha = _ha_client(state)
    rule_id = f"vp{secrets.token_hex(8)}"
    audit = _rule_auditor(request, actor, "vm.affinity.create", f"rule:{rule_id}")
    audit("requested")
    result = "failed"
    try:
        _check_rule_shape(state, body)
        async with state.ha_lock:
            await _forget_stale_rules(state, actor.user.tenant_id)
            await _check_rule_vms(request, body)
            # 先に記録する。結果が不明なときは、次の確認で PVE になければ記録から外れる
            state.db.save_rule(rule_id, actor.user.tenant_id, body.affinity, body.vmids)
            try:
                await ha.create_rule(rule_id, body.affinity, body.vmids)
            except PveError as error:
                if error.definitive:
                    state.db.delete_rule(rule_id)
                raise
        result = "ok"
    except ApiError as error:
        result = error.detail
        raise
    finally:
        audit(result)
    return {"id": rule_id, "vmids": sorted(body.vmids), "affinity": body.affinity}


def _own_rule_or_404(request, rule_id):
    actor = request.state.actor
    state = request.app.state
    if state.db.rule(actor.user.tenant_id, rule_id) is None:
        _audit_denial(
            state, actor, "vm.affinity.access", "not_found", target=f"rule:{rule_id}", source_ip=client_ip(request),
        )
        raise ApiError(404, "not_found")
    return actor


@routes.secured("PUT", "/api/affinity-rules/{rule_id}", "vm.affinity.write")
async def update_rule(rule_id: RuleId, body: RuleRequest, request: Request):
    actor = _own_rule_or_404(request, rule_id)
    state = request.app.state
    ha = _ha_client(state)
    audit = _rule_auditor(request, actor, "vm.affinity.update", f"rule:{rule_id}")
    audit("requested")
    result = "failed"
    try:
        _check_rule_shape(state, body)
        async with state.ha_lock:
            await _forget_stale_rules(state, actor.user.tenant_id)
            _own_rule_or_404(request, rule_id)
            await _check_rule_vms(request, body, rule_id)
            await ha.update_rule(rule_id, body.affinity, body.vmids)
            state.db.save_rule(rule_id, actor.user.tenant_id, body.affinity, body.vmids)
        result = "ok"
    except ApiError as error:
        result = error.detail
        raise
    finally:
        audit(result)
    return {"id": rule_id, "vmids": sorted(body.vmids), "affinity": body.affinity}


@routes.secured("DELETE", "/api/affinity-rules/{rule_id}", "vm.affinity.write", status_code=204)
async def delete_rule(rule_id: RuleId, request: Request):
    actor = _own_rule_or_404(request, rule_id)
    state = request.app.state
    ha = _ha_client(state)
    audit = _rule_auditor(request, actor, "vm.affinity.delete", f"rule:{rule_id}")
    audit("requested")
    result = "failed"
    try:
        async with state.ha_lock:
            await ha.delete_rule(rule_id)
            state.db.delete_rule(rule_id)
        result = "ok"
    finally:
        audit(result)


async def forget_vm_rules(state, vmid, tenant, actor_name):
    """削除した VM をルールの記録から外す。VM の purge で PVE はすでに外している。
    残りが 1 台のルールは無効のまま残るため、PVE からも消す。失敗しても VM の削除は止めない。"""
    async with state.ha_lock:
        rule = state.db.rule_of_vm(vmid)
        if rule is None:
            return
        target = f"rule:{rule['id']}"
        state.db.remove_vm_from_rule(vmid)
        if len(rule["vmids"]) - 1 >= 2:
            state.db.audit(actor_name, "vm.affinity.update", f"vm_deleted:{vmid}", tenant=tenant, target=target)
            return
        state.db.delete_rule(rule["id"])
        try:
            if state.pve_ha is None:
                raise PveError("portal-ha トークンがありません")
            await state.pve_ha.delete_rule(rule["id"])
            state.db.audit(actor_name, "vm.affinity.delete", "ok", tenant=tenant, target=target)
        except PveError:
            logger.warning("無効になったルールを削除できませんでした: %s", rule["id"])
            state.db.audit(actor_name, "vm.affinity.delete", "failed", tenant=tenant, target=target)
