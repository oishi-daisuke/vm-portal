"""リバースプロキシの配下での接続元の扱い（REQ-010）。"""
from dataclasses import replace

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from vm_portal import auth
from vm_portal.__main__ import proxy_options
from vm_portal.app import CONSOLE_PATH, COOKIE, create_app

PROXY = "192.0.2.10"
OUTSIDE = "198.51.100.20"
CLIENT = "203.0.113.5"
OTHER_CLIENT = "203.0.113.6"
TRUSTED = ("192.0.2.0/24",)


@pytest.fixture
def connect(tmp_path, fake_pve, db):
    """uvicorn と同じ設定でミドルウェアを通し、指定した送信元から接続する。"""
    clients = []

    def _connect(peer=PROXY, trusted=TRUSTED, origin=ORIGIN):
        settings = replace(settings_for(tmp_path), trusted_proxies=trusted, origin=origin)
        app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
        config = uvicorn.Config(app, log_config=None, **proxy_options(settings))
        config.load()
        client = TestClient(config.loaded_app, base_url=origin, headers={"Origin": origin}, client=(peer, 40000))
        client.__enter__()
        clients.append(client)
        return client

    yield _connect
    for client in clients:
        client.__exit__(None, None, None)


def login(client, forwarded, username="alice", password="wrong-password"):
    headers = {"X-Forwarded-For": forwarded} if forwarded is not None else {}
    return client.post("/api/login", json={"username": username, "password": password}, headers=headers)


def last_source(db):
    return db.audit_entries()[-1]["source_ip"]


# 接続元の取得
def test_forwarded_client_is_recorded_from_trusted_proxy(connect, db):
    assert login(connect(), CLIENT, password=PASSWORD).status_code == 200
    assert last_source(db) == CLIENT


def test_spoofed_entries_before_the_proxy_are_ignored(connect, db):
    # プロキシが右端に追記する。利用者が送った値は左に残るだけ
    login(connect(), f"{OTHER_CLIENT}, {CLIENT}")
    assert last_source(db) == CLIENT


def test_chain_of_trusted_proxies_is_skipped(connect, db):
    login(connect(), f"{CLIENT}, 192.0.2.11")
    assert last_source(db) == CLIENT


def test_header_from_untrusted_peer_is_ignored(connect, db):
    login(connect(peer=OUTSIDE), CLIENT)
    assert last_source(db) == OUTSIDE


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", PROXY])
def test_header_is_ignored_without_trusted_proxies(connect, db, peer):
    # uvicorn は設定がなければループバックを信頼する。ポータルでは無効にする
    login(connect(peer=peer, trusted=()), CLIENT)
    assert last_source(db) == peer


def test_environment_cannot_widen_trust(connect, db, monkeypatch):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    login(connect(peer=OUTSIDE), CLIENT)
    assert last_source(db) == OUTSIDE
    login(connect(peer=OUTSIDE, trusted=()), CLIENT)
    assert last_source(db) == OUTSIDE


def test_proxy_address_is_used_when_header_is_missing(connect, db):
    login(connect(), None)
    assert last_source(db) == PROXY


@pytest.mark.parametrize("value", ["not-an-address", "x" * 4000, "<script>", "fe80::1%" + "x" * 200])
def test_malformed_forwarded_value_is_not_stored(connect, db, value):
    assert login(connect(), value).status_code == 401
    assert last_source(db) is None


def test_ipv6_spelling_is_normalized(connect, db):
    login(connect(), "2001:DB8:0:0:0:0:0:1")
    assert last_source(db) == "2001:db8::1"


def test_port_in_forwarded_value_is_dropped(connect, db):
    login(connect(), f"{CLIENT}:51000")
    assert last_source(db) == CLIENT


def test_ipv4_mapped_address_is_recorded_as_ipv4(connect, db):
    login(connect(), f"::ffff:{CLIENT}")
    assert last_source(db) == CLIENT


def test_ipv4_mapped_spelling_shares_rate_limit(connect):
    client = connect()
    for i in range(auth.ATTEMPTS_PER_IP):
        assert login(client, CLIENT, username=f"user-{i}").status_code == 401
    assert login(client, f"::ffff:{CLIENT}", username="next").status_code == 429


# ログインの制限
def test_lock_is_per_client_behind_the_proxy(connect):
    client = connect()
    for _ in range(auth.MAX_FAILED_LOGINS):
        assert login(client, CLIENT).status_code == 401
    assert login(client, CLIENT, password=PASSWORD).status_code == 401
    assert login(client, OTHER_CLIENT, password=PASSWORD).status_code == 200


def test_rate_limit_is_per_client_behind_the_proxy(connect):
    client = connect()
    for i in range(auth.ATTEMPTS_PER_IP):
        assert login(client, CLIENT, username=f"user-{i}").status_code == 401
    assert login(client, CLIENT, username="next").status_code == 429
    assert login(client, OTHER_CLIENT, username="next").status_code == 401


def test_ipv6_rotation_within_64_shares_rate_limit(connect):
    client = connect()
    for i in range(1, auth.ATTEMPTS_PER_IP + 1):
        assert login(client, f"2001:db8:0:1::{i:x}", username=f"user-{i}").status_code == 401
    assert login(client, "2001:db8:0:1::ffff", username="next").status_code == 429
    assert login(client, "2001:db8:0:2::1", username="next").status_code == 401


def test_ipv6_rotation_within_64_shares_lock(connect, db):
    client = connect()
    for i in range(1, auth.MAX_FAILED_LOGINS + 1):
        assert login(client, f"2001:db8:0:1::{i:x}").status_code == 401
    assert login(client, "2001:db8:0:1::ffff", password=PASSWORD).status_code == 401
    assert login(client, "2001:db8:0:2::1", password=PASSWORD).status_code == 200
    # 監査ログには /64 ではなくアドレスを残す
    assert last_source(db) == "2001:db8:0:2::1"


def test_untrusted_peer_cannot_escape_rate_limit_with_header(connect):
    client = connect(peer=OUTSIDE)
    for i in range(auth.ATTEMPTS_PER_IP):
        assert login(client, f"203.0.113.{i + 1}", username=f"user-{i}").status_code == 401
    assert login(client, "203.0.113.200", username="next").status_code == 429


def test_malformed_values_share_one_rate_limit(connect):
    # 値を変えても、それぞれが別の送信元にはならない
    client = connect()
    for i in range(auth.ATTEMPTS_PER_IP):
        assert login(client, f"bad-{i}", username=f"user-{i}").status_code == 401
    assert login(client, "bad-next", username="next").status_code == 429
    assert login(client, CLIENT, username="next").status_code == 401


# コンソール
def test_console_denial_records_forwarded_client(connect, db):
    client = connect()
    assert login(client, CLIENT, password=PASSWORD).status_code == 200
    headers = {
        "origin": ORIGIN, "cookie": f"{COOKIE}={client.cookies.get(COOKIE)}", "x-forwarded-for": OTHER_CLIENT,
    }
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"{CONSOLE_PATH}invalid-token", headers=headers, subprotocols=["binary"]):
            pass
    entry = db.audit_entries()[-1]
    assert (entry["action"], entry["result"]) == ("vm.console.connect", "denied")
    assert entry["source_ip"] == OTHER_CLIENT


# Origin
def test_login_uses_configured_public_origin(connect):
    public = "https://public.example.invalid"
    client = connect(origin=public)
    assert login(client, CLIENT, password=PASSWORD).status_code == 200
    assert client.get("/api/me").status_code == 200
    # ポータル自身のアドレスを Origin にした変更操作は通さない
    response = client.post("/api/logout", headers={"Origin": "https://192.0.2.99:8443"})
    assert response.status_code == 403
