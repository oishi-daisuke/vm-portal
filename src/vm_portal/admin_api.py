"""管理者用の API。利用者用とは別のアプリにし、アカウント、セッション、Cookie、ログインの制限を分ける。

PORTAL_ADMIN_GUI が off のときは作らない。same-origin のときは利用者用のアプリの /admin に置く。
separate-listener のときは、別のポートで待ち受けるアプリの /admin に置き、送信元と Origin をそのアプリで確かめる。
"""
import asyncio
import ipaddress
import time
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field

from . import auth, totp

COOKIE = "__Host-vm_portal_admin"
# Issue #46 の決定: ログインから 1 時間、操作がなければ 15 分で切る
SESSION_SECONDS = 3600
IDLE_SECONDS = 900
# 存在しない管理者でも同じ計算をする
DUMMY_TOTP_SECRET = totp.new_secret()
LOGIN = "admin.login"
LOGOUT = "admin.logout"


def _actor_name(username):
    return f"admin:{username}"


def _set_cookie(response, token):
    response.set_cookie(
        COOKIE, token, max_age=SESSION_SECONDS, path="/", secure=True, httponly=True, samesite="strict",
    )


def _clear_cookie(response):
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")


def current_admin(request: Request):
    """Cookie からログイン中の管理者を求める。利用者のセッションは対象にしない。"""
    from .app import ApiError

    token = request.cookies.get(COOKIE)
    admin = None
    if token:
        token_hash = auth.token_hash(token)
        admin = request.app.state.db.touch_admin_session(token_hash, time.time(), IDLE_SECONDS)
    if admin is None:
        raise ApiError(401, "unauthenticated")
    request.state.admin = admin
    request.state.admin_session = token_hash
    return admin


def create_admin_app(portal_state, origin):
    """利用者用のアプリと DB、設定、パスワードの検証用のスレッドを共有する管理者用のアプリを作る。

    origin は、エラーの応答のセキュリティヘッダーに使う。Origin の検証は、このアプリを置く側で行う。
    """
    from . import admin_routes
    from .app import ApiError, StrictModel, client_ip, install_error_handlers

    class AdminLoginRequest(StrictModel):
        username: Annotated[str, Field(min_length=1, max_length=64)]
        password: Annotated[str, Field(min_length=1, max_length=256)]
        code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = portal_state.settings
    app.state.db = portal_state.db
    app.state.password_pool = portal_state.password_pool
    # 利用者のログインの失敗で管理者がロックされないよう、別に数える
    app.state.login_guard = auth.LoginGuard()
    install_error_handlers(app, origin)

    @app.post("/api/login")
    async def login(body: AdminLoginRequest, request: Request):
        state = request.app.state
        ip = client_ip(request)
        source = auth.login_source(ip)
        guard = state.login_guard
        verdict = guard.admit(body.username, source)
        if verdict == auth.LIMITED:
            raise ApiError(429, "too_many_requests")
        valid = False
        try:
            admin = state.db.admin_by_name(body.username)
            if verdict == auth.ADMIT:
                valid = await asyncio.get_running_loop().run_in_executor(
                    state.password_pool, auth.verify_password, body.password,
                    admin.password_hash if admin else auth.DUMMY_HASH,
                )
            # パスワードが違っても TOTP を計算し、どちらで失敗したかを処理時間で分からないようにする
            step = totp.matching_step(
                admin.totp_secret if admin else DUMMY_TOTP_SECRET, body.code, admin.totp_last_step if admin else 0,
            )
        finally:
            if verdict == auth.ADMIT:
                guard.finished()
        if (
            admin is not None and valid and step is not None and admin.enabled
            and state.db.use_totp_step(admin.id, step)
        ):
            guard.succeeded(body.username, source)
            state.db.audit(_actor_name(admin.username), LOGIN, "ok", source_ip=ip)
            if old_token := request.cookies.get(COOKIE):
                state.db.delete_admin_session(auth.token_hash(old_token))
            token = auth.new_token()
            now = time.time()
            state.db.add_admin_session(auth.token_hash(token), admin.id, now + SESSION_SECONDS, now)
            response = JSONResponse({"username": admin.username})
            _set_cookie(response, token)
            return response
        # 入力間違いのパスワードが利用者名の欄に入っても残らないよう、未登録の名前は記録しない
        state.db.audit(_actor_name(admin.username) if admin else "admin:unknown", LOGIN, "failed", source_ip=ip)
        raise ApiError(401, "invalid_credentials")

    @app.post("/api/logout", status_code=204)
    def logout(request: Request, response: Response, admin=Depends(current_admin)):
        request.app.state.db.delete_admin_session(request.state.admin_session)
        request.app.state.db.audit(_actor_name(admin.username), LOGOUT, "ok", source_ip=client_ip(request))
        _clear_cookie(response)

    @app.get("/api/me")
    def me(admin=Depends(current_admin)):
        return {"username": admin.username}

    # テナント、利用者、VM の割り当ての操作。権限マトリクスで承認された操作だけが動く
    admin_routes.install(app, portal_state)
    return app


def allowed_source(ip, networks):
    """送信元が許可した範囲にあるか。アドレスが分からない接続は許さない。"""
    if ip is None:
        return False
    address = ipaddress.ip_address(ip)
    return any(address in network for network in networks)


def create_admin_site(portal_state):
    """separate-listener で、利用者用とは別のポートで待ち受けるアプリを作る。

    経路は same-origin と同じ /admin 以下に置く。転送ヘッダーは信頼せず、接続元のアドレスで送信元を確かめる。
    nftables でも同じ範囲に絞るが、規則が読み込まれていなくても、ここで拒否する。
    """
    from .app import ADMIN_PREFIX, MUTATING, BodyLimit, _security_headers, client_ip, install_error_handlers

    settings = portal_state.settings
    origin = settings.admin_origin
    networks = tuple(ipaddress.ip_network(network) for network in settings.admin_allowed_sources)
    site = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    site.add_middleware(BodyLimit)

    @site.middleware("http")
    async def protect(request: Request, call_next):
        if not allowed_source(client_ip(request), networks):
            response = JSONResponse({"error": "forbidden"}, status_code=403)
        elif request.method in MUTATING and request.headers.get("origin") != origin:
            response = JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            response = await call_next(request)
        if request.url.path.startswith(f"{ADMIN_PREFIX}/api/"):
            response.headers["Cache-Control"] = "no-store"
        _security_headers(response, origin)
        return response

    install_error_handlers(site, origin)
    site.mount(ADMIN_PREFIX, create_admin_app(portal_state, origin), name="admin")
    return site
