"""HTTP API。経路は secured() でのみ登録し、既定で拒否する。"""
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi import Path as FastApiPath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from . import auth
from .config import Settings
from .db import Database, User
from .matrix import load_matrix
from .pve import POWER_ACTIONS, PveClient, PveError, VmNotFound, supports

COOKIE = "__Host-vm_portal_session"
PUBLIC = "public"  # 認証なしで呼べる経路
SESSION = "session"  # ログインだけを要求する経路
STATIC_DIR = Path(__file__).parent / "static"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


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


VmId = Annotated[int, FastApiPath(ge=100, le=999_999_999)]
PUBLIC_STATUSES = {"running", "stopped", "paused"}


def _public_status(status):
    return status if status in PUBLIC_STATUSES else "unknown"


@dataclass(frozen=True)
class Actor:
    user: User
    capabilities: frozenset[str]
    session_hash: str


def client_ip(request):
    return request.client.host if request.client else None


def session_actor(state, cookies):
    """Cookie からログイン中の利用者を求める。無効なら None を返す。"""
    token = cookies.get(COOKIE)
    if not token:
        return None
    session_hash = auth.token_hash(token)
    user = state.db.session_user(session_hash)
    if user is None or not user.enabled:
        return None
    return Actor(user, state.matrix.capabilities_for(user.roles), session_hash)


def _require(capability):
    def check(request: Request):
        actor = session_actor(request.app.state, request.cookies)
        if actor is None:
            raise ApiError(401, "unauthenticated")
        if capability != SESSION and capability not in actor.capabilities:
            request.app.state.db.audit(
                actor.user.username, capability, "denied",
                tenant=actor.user.tenant, source_ip=client_ip(request),
            )
            raise ApiError(403, "forbidden")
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
        "capabilities": sorted(state.matrix.capabilities_for(user.roles)),
    })
    response.set_cookie(
        COOKIE, token, max_age=max_age, path="/", secure=True, httponly=True, samesite="strict",
    )
    return response


@routes.secured("POST", "/api/login", PUBLIC)
def login(body: LoginRequest, request: Request):
    # scrypt に時間がかかるため、同期関数としてスレッドプールで実行する。
    state = request.app.state
    ip = client_ip(request)
    user = state.db.user_by_name(body.username)
    valid = auth.verify_password(body.password, user.password_hash if user else auth.DUMMY_HASH)
    if user is not None and valid and user.enabled and user.locked_until <= time.time():
        state.db.record_login_success(user.id)
        state.db.audit(user.username, "login", "ok", tenant=user.tenant, source_ip=ip)
        return _login_response(state, user)
    if user is not None:
        state.db.record_login_failure(user.id)
    state.db.audit(body.username, "login", "failed", source_ip=ip)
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
    return {
        "username": actor.user.username,
        "tenant": actor.user.tenant,
        "capabilities": sorted(actor.capabilities),
    }


def _own_vm_or_404(request, vmid):
    """他テナントの VM と存在しない VM を区別させない。PVE へ問い合わせる前に確認する。"""
    actor = request.state.actor
    if not request.app.state.db.owns_vm(actor.user.tenant_id, vmid):
        request.app.state.db.audit(
            actor.user.username, "vm.access", "not_found", tenant=actor.user.tenant,
            target=f"vm:{vmid}", source_ip=client_ip(request),
        )
        raise ApiError(404, "not_found")
    return actor


@routes.secured("GET", "/api/vms", "vm.list")
async def list_vms(request: Request):
    actor = request.state.actor
    state = request.app.state
    owned = state.db.owned_vmids(actor.user.tenant_id)
    vms = [vm for vm in await state.pve.list_vms() if vm.get("vmid") in owned]
    return [
        {"vmid": vm["vmid"], "name": str(vm.get("name", "")), "status": _public_status(vm.get("status"))}
        for vm in sorted(vms, key=lambda vm: vm["vmid"])
    ]


@routes.secured("GET", "/api/vms/{vmid}", "vm.status")
async def vm_status(vmid: VmId, request: Request):
    _own_vm_or_404(request, vmid)
    try:
        status = await request.app.state.pve.vm_status(vmid)
    except VmNotFound:
        raise ApiError(404, "not_found") from None
    return {"status": _public_status(status.get("status")), "uptime": int(status.get("uptime", 0))}


@routes.secured("POST", "/api/vms/{vmid}/power", "vm.power", status_code=202)
async def vm_power(vmid: VmId, body: PowerRequest, request: Request):
    actor = _own_vm_or_404(request, vmid)
    state = request.app.state
    result = "failed"
    try:
        await state.pve.power(vmid, body.action)
        result = "accepted"
    except VmNotFound:
        result = "not_found"
        raise ApiError(404, "not_found") from None
    finally:
        state.db.audit(
            actor.user.username, f"vm.power.{body.action}", result, tenant=actor.user.tenant,
            target=f"vm:{vmid}", source_ip=client_ip(request),
        )
    return {"accepted": True}


def _security_headers(response, settings):
    websocket_origin = settings.origin.replace("https://", "wss://", 1)
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; connect-src 'self' {websocket_origin}; img-src 'self' data:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Strict-Transport-Security"] = "max-age=31536000"


def create_app(settings=None, pve=None, db=None):
    settings = settings or Settings.from_env()
    matrix = load_matrix(settings.matrix_file)
    client = pve or PveClient(
        settings.pve_api_url, settings.pve_token_id, settings.pve_token_secret, settings.pve_ca_file,
    )

    @asynccontextmanager
    async def lifespan(app):
        version = await client.version()
        if not supports(version, matrix.pve_minimum):
            raise RuntimeError(f"PVE {matrix.pve_minimum} 以降が必要です（接続先: {version}）")
        yield
        await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.matrix = matrix
    app.state.pve = client
    app.state.db = db or Database(settings.db_path)
    app.include_router(routes.router)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Cookie の SameSite に加え、変更操作では Origin も検証する。
        if request.method in MUTATING and request.headers.get("origin") != settings.origin:
            response = JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        _security_headers(response, settings)
        return response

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

    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app
