"""ポータルを起動する。"""
import os

import uvicorn

from .app import create_app


def main():
    uvicorn.run(
        create_app(),
        host=os.environ.get("PORTAL_HOST", "0.0.0.0"),
        port=int(os.environ.get("PORTAL_PORT", "8443")),
        ssl_certfile=os.environ["PORTAL_TLS_CERT"],
        ssl_keyfile=os.environ["PORTAL_TLS_KEY"],
        access_log=False,
        server_header=False,
        # INFO ではコンソールのトークンを含むパスが記録される
        log_level="warning",
        limit_concurrency=256,
    )


if __name__ == "__main__":
    main()
