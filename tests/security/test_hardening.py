"""攻撃者視点のレビューで再現した問題の回帰テスト。"""
import sqlite3

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from vm_portal import auth
from vm_portal.app import COOKIE, MAX_BODY_BYTES, create_app
from vm_portal.console import MAX_PENDING_GRANTS, RFB_VERSION

OWN, OTHER = 9001, 9002
NEW_UUID = "11111111-1111-4111-8111-111111111111"


# VM ID の再利用
@pytest.mark.parametrize("method,path,body", [
    ("GET", f"/api/vms/{OWN}", None),
    ("POST", f"/api/vms/{OWN}/power", {"action": "stop"}),
    ("POST", f"/api/vms/{OWN}/console", None),
])
def test_reused_vmid_looks_missing_to_previous_tenant(login, fake_pve, method, path, body):
    alice = login("alice")
    fake_pve.vms[OWN]["status"] = "running"
    fake_pve.uuids[OWN] = NEW_UUID
    fake_pve.vms[OWN]["name"] = "another-customer-vm"
    response = alice.request(method, path, json=body)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}
    assert fake_pve.power_calls() == []


def test_reused_vmid_is_not_listed(login, fake_pve):
    alice = login("alice")
    fake_pve.uuids[OWN] = NEW_UUID
    fake_pve.vms[OWN]["name"] = "another-customer-vm"
    response = alice.get("/api/vms")
    assert response.json() == []
    assert "another-customer-vm" not in response.text


def test_reused_vmid_cannot_open_granted_console(login, fake_pve):
    alice = login("alice")
    fake_pve.vms[OWN]["status"] = "running"
    path = alice.post(f"/api/vms/{OWN}/console").json()["path"]
    fake_pve.uuids[OWN] = NEW_UUID
    headers = {"origin": ORIGIN, "cookie": f"{COOKIE}={alice.cookies.get(COOKIE)}"}
    with pytest.raises(WebSocketDisconnect):
        with alice.websocket_connect(path, headers=headers):
            pass
    assert fake_pve.consoles == []


def test_list_name_comes_from_config_not_stale_resources(login, fake_pve):
    alice = login("alice")
    original = fake_pve._resources
    fake_pve._resources = lambda: [{**vm, "name": "previous-vm-name"} for vm in original()]
    assert alice.get("/api/vms").json()[0]["name"] == "tenant-a-vm"


def test_config_is_not_returned_to_users(login):
    response = login("alice").get(f"/api/vms/{OWN}")
    for word in ("smbios1", "uuid", "scsi0", "net0", "vmbr-secret"):
        assert word not in response.text


# 本文の上限
def test_large_body_with_length_is_rejected(client):
    response = client.post("/api/login", content=b"x" * (MAX_BODY_BYTES + 1))
    assert response.status_code == 413
    assert "content-security-policy" in response.headers


def test_large_chunked_body_is_rejected_without_reading_it_all(client):
    sent = []

    def chunks():
        for _ in range(1000):
            sent.append(1)
            yield b"x" * 4096

    response = client.post("/api/login", content=chunks())
    assert response.status_code == 413


def test_invalid_content_length_is_rejected(client):
    response = client.post("/api/login", content=b"{}", headers={"content-length": "abc"})
    assert response.status_code == 413


# ログインの制限
def wrong_login(client, username="alice"):
    return client.post("/api/login", json={"username": username, "password": "wrong-password"})


def test_lock_applies_to_unknown_users_alike(client):
    for username in ("alice", "nobody"):
        for _ in range(auth.MAX_FAILED_LOGINS):
            assert wrong_login(client, username).status_code == 401
        assert wrong_login(client, username).status_code == 401


def test_third_party_cannot_lock_user_from_another_source():
    guard = auth.LoginGuard()
    for _ in range(auth.MAX_FAILED_LOGINS):
        assert guard.admit("alice", "attacker") == auth.ADMIT
        guard.finished()
    assert guard.admit("alice", "attacker") == auth.LOCKED
    assert guard.admit("alice", "owner") == auth.ADMIT


def test_concurrent_guesses_do_not_exceed_limit():
    # 検証の完了を待たずに同時に試行しても、評価される回数は上限を超えない
    guard = auth.LoginGuard()
    verdicts = []
    for batch in range(2):
        running = [guard.admit("alice", f"ip-{batch}") for _ in range(auth.MAX_FAILED_LOGINS + 3)]
        verdicts += running
        for verdict in running:
            if verdict == auth.ADMIT:
                guard.finished()
    assert verdicts.count(auth.ADMIT) == 2 * auth.MAX_FAILED_LOGINS


def test_source_rate_limit_returns_429(client, db):
    responses = [wrong_login(client, f"user-{i}").status_code for i in range(auth.ATTEMPTS_PER_IP + 1)]
    assert responses[-1] == 429
    assert responses[:-1] == [401] * auth.ATTEMPTS_PER_IP
    # 制限された試行は監査ログを増やさない
    assert len(db.audit_entries()) == auth.ATTEMPTS_PER_IP


def test_concurrent_login_limit():
    guard = auth.LoginGuard()
    for i in range(auth.MAX_CONCURRENT_LOGINS):
        assert guard.admit(f"user-{i}", f"ip-{i}") == auth.ADMIT
    assert guard.admit("next", "ip-next") == auth.LIMITED
    guard.finished()
    assert guard.admit("next", "ip-next") == auth.ADMIT


def test_failed_login_touches_database_equally(app, client, db, monkeypatch):
    calls = []
    original = db._execute
    monkeypatch.setattr(db, "_execute", lambda *args: (calls.append(args[0]), original(*args))[1])
    wrong_login(client, "alice")
    known = list(calls)
    calls.clear()
    wrong_login(client, "nobody")
    assert len(calls) == len(known)


def test_unknown_username_is_not_recorded(client, db):
    # 利用者名の欄に誤ってパスワードを入れても、ログに残らない
    client.post("/api/login", json={"username": "MySecretPassw0rd!", "password": "wrong-password"})
    assert "MySecretPassw0rd!" not in str(db.audit_entries())
    assert db.audit_entries()[-1]["actor"] == "unknown"


# セッション
def test_login_invalidates_previous_session_of_same_browser(client):
    first = client.post("/api/login", json={"username": "alice", "password": PASSWORD}).cookies[COOKIE]
    client.post("/api/login", json={"username": "bob", "password": PASSWORD})
    client.cookies.set(COOKIE, first)
    assert client.get("/api/me").status_code == 401


# 監査
def test_power_is_not_executed_when_audit_fails(login, fake_pve, db, monkeypatch):
    alice = login("alice")

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "audit", fail)
    response = alice.post(f"/api/vms/{OWN}/power", json={"action": "stop"})
    assert response.status_code == 503
    assert fake_pve.power_calls() == []


def test_power_records_request_before_result(login, db):
    login("alice").post(f"/api/vms/{OWN}/power", json={"action": "reset"})
    results = [e["result"] for e in db.audit_entries() if e["action"] == "vm.power.reset"]
    assert results == ["requested", "accepted"]


@pytest.mark.parametrize("path", ["/ws/console/unknown", "/ws/other"])
def test_anonymous_websocket_does_not_grow_audit_log(client, db, path):
    before = len(db.audit_entries())
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(path, headers={"origin": ORIGIN}):
            pass
    assert len(db.audit_entries()) == before


def test_console_disconnect_and_handshake_failure_are_audited(login, fake_pve, db):
    alice = login("alice")
    fake_pve.vms[OWN]["status"] = "running"
    headers = {"origin": ORIGIN, "cookie": f"{COOKIE}={alice.cookies.get(COOKIE)}"}

    path = alice.post(f"/api/vms/{OWN}/console").json()["path"]
    with alice.websocket_connect(path, headers=headers, subprotocols=["binary"]) as socket:
        assert socket.receive_bytes() == RFB_VERSION
        socket.send_bytes(b"RFB 003.003\n")
        with pytest.raises(WebSocketDisconnect):
            socket.receive_bytes()
    assert db.audit_entries()[-1]["result"] == "failed"

    path = alice.post(f"/api/vms/{OWN}/console").json()["path"]
    with alice.websocket_connect(path, headers=headers, subprotocols=["binary"]) as socket:
        socket.receive_bytes()
        socket.send_bytes(RFB_VERSION)
        socket.receive_bytes()
        socket.send_bytes(b"\x01")
        socket.receive_bytes()
    actions = [(e["action"], e["result"]) for e in db.audit_entries()]
    assert ("vm.console.disconnect", "ok") in actions


# コンソールの上限
def test_pending_console_grants_are_limited(login, fake_pve):
    alice = login("alice")
    fake_pve.vms[OWN]["status"] = "running"
    codes = [alice.post(f"/api/vms/{OWN}/console").status_code for _ in range(MAX_PENDING_GRANTS + 1)]
    assert codes == [201] * MAX_PENDING_GRANTS + [429]


def test_concurrent_consoles_are_limited(login, fake_pve, app, db):
    alice = login("alice")
    fake_pve.vms[OWN]["status"] = "running"
    limit = app.state.settings.console_max_connections
    headers = {"origin": ORIGIN, "cookie": f"{COOKIE}={alice.cookies.get(COOKIE)}"}
    app.state.console_connections[db.user_by_name("alice").id] = limit
    path = alice.post(f"/api/vms/{OWN}/console").json()["path"]
    with pytest.raises(WebSocketDisconnect):
        with alice.websocket_connect(path, headers=headers):
            pass
    assert fake_pve.consoles == []


# エラー応答
def test_unexpected_error_has_security_headers_and_no_detail(tmp_path, fake_pve, db, monkeypatch):
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db)

    def boom(*_args):
        raise ValueError("internal detail")

    monkeypatch.setattr(db, "user_by_name", boom)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}, raise_server_exceptions=False) as test_client:
        response = test_client.post("/api/login", json={"username": "alice", "password": PASSWORD})
    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    assert "content-security-policy" in response.headers
