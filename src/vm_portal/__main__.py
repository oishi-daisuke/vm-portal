"""ポータルを起動する。"""
import os

import uvicorn

from .app import create_app


def proxy_options(settings):
    """転送ヘッダーを信頼する範囲。uvicorn は指定がないと環境変数かループバックを信頼するので、必ず渡す。"""
    return {
        "proxy_headers": bool(settings.trusted_proxies),
        "forwarded_allow_ips": list(settings.trusted_proxies),
    }


def main():
    app = create_app()
    uvicorn.run(
        app,
        host=os.environ.get("PORTAL_HOST", "0.0.0.0"),
        # deploy/vm-portal.nft の接続数の制限と同じポートに固定する
        port=8443,
        ssl_certfile=os.environ["PORTAL_TLS_CERT"],
        ssl_keyfile=os.environ["PORTAL_TLS_KEY"],
        access_log=False,
        server_header=False,
        # INFO ではコンソールのトークンを含むパスが記録される
        log_level="warning",
        **proxy_options(app.state.settings),
    )


if __name__ == "__main__":
    main()
