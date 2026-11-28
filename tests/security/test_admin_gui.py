"""管理者用の画面（Issue #46 の 4 つ目の PR）。

画面のファイルが、管理者用の GUI を出す設定のときだけ、管理者用の場所から配られること、
利用者用の画面や利用者用のポートに混ざらないこと、画面が内部の名前を持たず、受け取った値を HTML として扱わないことを確かめる。
"""
import dataclasses
import re

import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, settings_for
from vm_portal import admin_api
from vm_portal.app import STATIC_DIR, create_app

ADMIN_ORIGIN = "https://portal.example.invalid:9443"
ALLOWED = ("192.0.2.10", 50000)
DENIED = ("198.51.100.20", 50000)
PAGES = {
    "/admin/": "text/html",
    "/admin/admin.js": "text/javascript",
    "/admin/style.css": "text/css",
}
ADMIN_FILES = sorted(path.name for path in admin_api.ADMIN_STATIC_DIR.iterdir())


def build(tmp_path, fake_pve, db, mode, **changes):
    settings = dataclasses.replace(settings_for(tmp_path), admin_gui=mode, **changes)
    return create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())


def separate(tmp_path, fake_pve, db):
    return build(
        tmp_path, fake_pve, db, "separate-listener",
        admin_listen_host="192.0.2.1", admin_listen_port=9443,
        admin_allowed_sources=("192.0.2.0/24",), admin_origin=ADMIN_ORIGIN,
    )


@pytest.fixture
def same_origin(tmp_path, fake_pve, db):
    with TestClient(build(tmp_path, fake_pve, db, "same-origin"), base_url=ORIGIN) as web:
        yield web


@pytest.fixture
def separate_app(tmp_path, fake_pve, db):
    return separate(tmp_path, fake_pve, db)


@pytest.fixture
def user_port(separate_app):
    with TestClient(separate_app, base_url=ORIGIN) as web:
        yield web


@pytest.fixture
def admin_port(separate_app, user_port):
    with TestClient(separate_app.state.admin_site, base_url=ADMIN_ORIGIN, client=ALLOWED) as web:
        yield web


def unknown(web, path="/no-such-page/"):
    response = web.get(path)
    return response.status_code, response.json()


# 配る場所
def test_admin_files_are_not_in_the_user_static_directory():
    # 利用者用の static は、どの設定でも / から配る。管理者用の画面をそこに置かない
    assert ADMIN_FILES == ["admin.js", "index.html"]
    assert not (STATIC_DIR / "admin.js").exists()
    assert not (STATIC_DIR / "admin").exists()
    assert "admin" not in (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("path,media_type", PAGES.items())
def test_same_origin_serves_pages_under_admin(same_origin, path, media_type):
    response = same_origin.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media_type)
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_admin_without_slash_redirects_to_the_page(same_origin):
    response = same_origin.get("/admin", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == "/admin/"


@pytest.mark.parametrize("path", [
    "/admin/index.html", "/admin/../static/app.js", "/admin/x.js", "/admin/admin_api.py", "/admin/static/style.css",
    "/admin/admin_static/admin.js", "/admin/%2e%2e/admin_api.py",
])
def test_only_fixed_files_are_served(same_origin, path):
    response = same_origin.get(path)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}


@pytest.mark.parametrize("query", ["path=/etc/passwd", "path=../admin_api.py", "media_type=text/html"])
def test_query_cannot_choose_another_file(same_origin, query):
    page = same_origin.get("/admin/admin.js").content
    response = same_origin.get(f"/admin/admin.js?{query}")
    assert response.status_code == 200
    assert response.content == page
    assert response.headers["content-type"].startswith("text/javascript")


@pytest.mark.parametrize("path", PAGES)
def test_pages_accept_only_get(same_origin, path):
    response = same_origin.post(path, headers={"Origin": ORIGIN}, json={})
    assert response.status_code in (404, 405)


@pytest.mark.parametrize("path", [*PAGES, "/admin"])
def test_off_serves_no_admin_pages(tmp_path, fake_pve, db, path):
    with TestClient(build(tmp_path, fake_pve, db, "off"), base_url=ORIGIN) as web:
        response = web.get(path, follow_redirects=False)
        assert (response.status_code, response.json()) == unknown(web)


@pytest.mark.parametrize("path", [*PAGES, "/admin"])
def test_user_port_serves_no_admin_pages_with_separate_listener(user_port, path):
    response = user_port.get(path, follow_redirects=False)
    assert (response.status_code, response.json()) == unknown(user_port)


@pytest.mark.parametrize("path,media_type", PAGES.items())
def test_admin_port_serves_pages(admin_port, path, media_type):
    response = admin_port.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media_type)
    # 管理者用のポートの Origin で CSP を作る
    assert "wss://portal.example.invalid:9443" in response.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", [*PAGES, "/admin"])
def test_admin_port_refuses_pages_to_other_sources(separate_app, user_port, path):
    with TestClient(separate_app.state.admin_site, base_url=ADMIN_ORIGIN, client=DENIED) as web:
        response = web.get(path, follow_redirects=False)
        assert response.status_code == 403
        assert response.json() == {"error": "forbidden"}


def test_admin_port_serves_no_user_pages(admin_port):
    for path in ("/", "/index.html", "/app.js", "/style.css", "/console.html"):
        assert admin_port.get(path).status_code == 404, path


# 画面の中身
def page_texts():
    return {name: (admin_api.ADMIN_STATIC_DIR / name).read_text(encoding="utf-8") for name in ADMIN_FILES}


def test_pages_have_no_internal_names():
    for name, text in page_texts().items():
        for secret in (SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, "UPID", "vmbr", "portal-vm", "!portal",
                       "PVEAPIToken", "pve_token", "node", "storage", "bridge"):
            assert secret.lower() not in text.lower(), (name, secret)


def test_page_has_no_inline_script_or_handlers():
    # CSP の script-src は 'self' だけ。インラインのスクリプトとイベントの属性を使わない
    html = page_texts()["index.html"]
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert "src=" in tag, tag
    assert not re.search(r"<script\b[^>]*>\s*[^<\s]", html)
    assert not re.search(r"\son[a-z]+\s*=", html)
    assert not re.search(r"\sstyle\s*=", html)


def test_page_uses_only_relative_urls():
    # same-origin でも、利用者用の / 以下の API を呼ばない
    html = page_texts()["index.html"]
    for url in re.findall(r'(?:src|href)="([^"]+)"', html):
        assert not url.startswith(("/", "http:", "https:", "//")), url
    script = page_texts()["admin.js"]
    assert re.findall(r"fetch\(([^,)]+)", script) == ["`api/${path}`"]
    assert "import " not in script


def test_script_does_not_build_html_from_values():
    # 名前やサーバーの文を HTML として扱わない。textContent と要素の作成だけを使う
    script = page_texts()["admin.js"]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                 "setTimeout(\"", "javascript:"):
        assert sink not in script, sink


def test_script_does_not_store_credentials():
    script = page_texts()["admin.js"]
    for store in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert store not in script, store
