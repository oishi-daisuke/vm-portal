"""ポータルを起動する。"""
import asyncio
import contextlib
import os
import signal

import uvicorn

from .app import create_app
from .config import ADMIN_GUI_SEPARATE, PORTAL_PORT


def proxy_options(settings):
    """転送ヘッダーを信頼する範囲。uvicorn は指定がないと環境変数かループバックを信頼するので、必ず渡す。"""
    return {
        "proxy_headers": bool(settings.trusted_proxies),
        "forwarded_allow_ips": list(settings.trusted_proxies),
    }


def common_options():
    return {
        "ssl_certfile": os.environ["PORTAL_TLS_CERT"],
        "ssl_keyfile": os.environ["PORTAL_TLS_KEY"],
        "access_log": False,
        "server_header": False,
        # INFO ではコンソールのトークンを含むパスが記録される
        "log_level": "warning",
    }


def admin_config(app):
    """管理者用のポートの設定。送信元は接続元のアドレスで確かめるので、転送ヘッダーを信頼しない。"""
    settings = app.state.settings
    return uvicorn.Config(
        app.state.admin_site,
        host=settings.admin_listen_host,
        port=settings.admin_listen_port,
        # 起動時の確認は利用者用のアプリで行う
        lifespan="off",
        proxy_headers=False,
        forwarded_allow_ips=[],
        **common_options(),
    )


class Server(uvicorn.Server):
    """シグナルは serve_all でまとめて受け、両方のポートを止める。"""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def serve_all(servers):
    """複数のポートを 1 つのプロセスで待ち受ける。どれかが止まったら、残りも止める。"""
    def stop():
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)

    async def run(server):
        try:
            await server.serve()
        finally:
            stop()

    await asyncio.gather(*(run(server) for server in servers))


def main():
    app = create_app()
    options = {
        "host": os.environ.get("PORTAL_HOST", "0.0.0.0"),
        # deploy/vm-portal.nft の接続数の制限と同じポートに固定する
        "port": PORTAL_PORT,
        **common_options(),
        **proxy_options(app.state.settings),
    }
    if app.state.settings.admin_gui != ADMIN_GUI_SEPARATE:
        uvicorn.run(app, **options)
        return
    servers = [Server(uvicorn.Config(app, **options)), Server(admin_config(app))]
    asyncio.run(serve_all(servers))


if __name__ == "__main__":
    main()
