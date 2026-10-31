"""ステップ3の経路。対象はポータルで作成した VM だけで、VM ごとに同時に 1 件の処理だけを動かす。"""
import asyncio
import logging
import time
from typing import Annotated

from fastapi import Path as FastApiPath
from fastapi import Request
from pydantic import Field

from .app import ApiError, StrictModel, VmId, _own_vm_or_404, _track, _verify_identity, client_ip, routes
from .db import CREATED, READY, SNAPSHOT_DELETE, SNAPSHOT_ROLLBACK
from .profile import MAX_SNAPSHOTS
from .pve import PveError, VmNotFound, task_succeeded, vm_identity

logger = logging.getLogger("vm_portal")

ItemId = Annotated[str, FastApiPath(pattern=r"^[0-9a-f]{16}$")]
# 表示名は PVE へ渡さない。画面は textContent で表示する
DISPLAY_NAME = r"^[^\x00-\x1f\x7f]{1,40}$"
LIMIT_CODES = {"snapshot_limit"}


class SnapshotRequest(StrictModel):
    name: Annotated[str, Field(pattern=DISPLAY_NAME)]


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
                finished = state.db.finish_operation(op, succeeded)
                audit(("ok" if succeeded else "failed") if finished else "abandoned")
                return
        except PveError:
            pass  # PVE に聞けない間は結果が分からないため、処理を残す
        await asyncio.sleep(state.settings.vm_poll_seconds)
    # 処理は残し、ポータルの再起動で確認を再開する
    audit("timeout")


def resume_operations(state):
    for op in state.db.unfinished_operations():
        if op["task_upid"]:
            _track(state, _watch_operation(state, op))
        else:
            logger.warning("処理の結果が不明な VM があります: %s", op["vmid"])


@routes.secured("GET", "/api/vms/{vmid}/snapshots", "vm.snapshot.read")
async def list_snapshots(vmid: VmId, request: Request):
    actor = _protectable(request, vmid)
    state = request.app.state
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
            vmid, vm_identity(config), body.name, node, actor.user.username, MAX_SNAPSHOTS,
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
