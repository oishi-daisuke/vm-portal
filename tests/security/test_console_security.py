"""コンソールの認可と、チケットを渡さないことを確認する（REQ-103、REQ-104）。"""
import dataclasses
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, SECRET_NODE, SERVER_DATA, TICKET, settings_for
from vm_portal.app import COOKIE, create_app
from vm_portal.console import RFB_VERSION

OWN, OTHER, MISSING = 9001, 9002, 9999


def grant(user, vmid=OWN):
    response = user.post(f"/api/vms/{vmid}/console")
    assert response.status_code == 201
    return response.json()["path"]


def open_socket(user, path, origin=ORIGIN):
    headers = {"origin": origin, "cookie": f"{COOKIE}={user.cookies.get(COOKIE)}"}
    return user.websocket_connect(path, headers=headers, subprotocols=["binary"])


def assert_denied(user, path, origin=ORIGIN):
    with pytest.raises(WebSocketDisconnect):
        with open_socket(user, path, origin):
            pass


def handshake(socket):
    assert socket.receive_bytes() == RFB_VERSION
    socket.send_bytes(RFB_VERSION)
    assert socket.receive_bytes() == bytes([1, 1])  # 認証なしだけを見せる
    socket.send_bytes(b"\x01")
    assert socket.receive_bytes() == bytes(4)


@pytest.fixture
def running(fake_pve):
    fake_pve.vms[OWN]["status"] = "running"


def test_grant_requires_login(client, fake_pve):
    fake_pve.calls.clear()
    assert client.post(f"/api/vms/{OWN}/console").status_code == 401
    assert fake_pve.calls == []


def test_grant_requires_capability(login, fake_pve):
    user = login("norole")
    fake_pve.calls.clear()
    assert user.post(f"/api/vms/{OWN}/console").status_code == 403
    assert fake_pve.calls == []


def test_other_tenant_vm_looks_missing(login, fake_pve, running):
    alice = login("alice")
    fake_pve.calls.clear()
    other = alice.post(f"/api/vms/{OTHER}/console")
    missing = alice.post(f"/api/vms/{MISSING}/console")
    assert other.status_code == missing.status_code == 404
    assert other.content == missing.content
    assert fake_pve.calls == []


@pytest.mark.parametrize("vmid", [9003, 9004])
def test_containers_and_templates_have_no_console(login, vmid):
    assert login("alice").post(f"/api/vms/{vmid}/console").status_code == 404


def test_stopped_vm_has_no_console(login):
    assert login("alice").post(f"/api/vms/{OWN}/console").status_code == 409


def test_grant_response_contains_only_opaque_path(login, running):
    response = login("alice").post(f"/api/vms/{OWN}/console")
    body = response.json()
    assert list(body) == ["path"]
    assert body["path"].startswith("/ws/console/")
    for word in (TICKET, "TICKET12", SECRET_NODE, "5900", "UPID", "vncticket"):
        assert word not in response.text


def test_console_relays_without_exposing_ticket(login, fake_pve, running, db):
    alice = login("alice")
    with open_socket(alice, grant(alice)) as socket:
        handshake(socket)
        socket.send_bytes(b"\x01")  # ClientInit
        assert socket.receive_bytes() == SERVER_DATA
    path, server = fake_pve.consoles[0]
    # 上流の認証はポータルが正しいチケットで済ませ、ブラウザの通信は認証後だけ届く
    assert server.auth_ok is True
    assert server.received == [b"\x01"]
    assert server.closed is True
    assert f"/qemu/{OWN}/vncwebsocket" in path and "vncticket=" in path
    results = [(e["action"], e["result"]) for e in db.audit_entries()]
    assert ("vm.console.grant", "ok") in results
    assert ("vm.console.connect", "ok") in results


def test_token_is_single_use(login, running):
    alice = login("alice")
    path = grant(alice)
    with open_socket(alice, path) as socket:
        handshake(socket)
    assert_denied(alice, path)


def test_failed_attempt_burns_token(login, running):
    alice = login("alice")
    path = grant(alice)
    assert_denied(alice, path, origin="https://evil.example.invalid")
    assert_denied(alice, path)


def test_expired_token_is_denied(login, running, app):
    alice = login("alice")
    app.state.console_grants._ttl = -1
    assert_denied(alice, grant(alice))


@pytest.mark.parametrize("origin", ["https://evil.example.invalid", "null", ""])
def test_wrong_origin_is_denied(login, fake_pve, running, origin, db):
    alice = login("alice")
    assert_denied(alice, grant(alice), origin=origin)
    assert fake_pve.consoles == []
    assert db.audit_entries()[-1]["result"] == "denied"


def test_token_of_another_user_is_denied(login, fake_pve, running):
    alice, bob = login("alice"), login("bob")
    assert_denied(bob, grant(alice))
    assert fake_pve.consoles == []


def test_token_of_another_session_is_denied(login, running):
    first, second = login("alice"), login("alice")
    assert_denied(second, grant(first))


def test_no_session_is_denied(login, app, fake_pve, running):
    path = grant(login("alice"))
    with TestClient(app, base_url=ORIGIN) as anonymous:
        with pytest.raises(WebSocketDisconnect):
            with anonymous.websocket_connect(path, headers={"origin": ORIGIN}):
                pass
    assert fake_pve.consoles == []


def test_logged_out_session_is_denied(login, fake_pve, running):
    alice = login("alice")
    path = grant(alice)
    token = alice.cookies.get(COOKIE)
    alice.post("/api/logout")
    alice.cookies.set(COOKIE, token)
    assert_denied(alice, path)
    assert fake_pve.consoles == []


def test_ownership_is_checked_again_at_connect(login, db, fake_pve, running):
    alice = login("alice")
    path = grant(alice)
    db.unassign_vm(OWN)
    assert_denied(alice, path)
    assert fake_pve.consoles == []


@pytest.mark.parametrize("path", ["/ws/console/unknown", "/ws/console/", "/ws/other", "/api/vms", "/"])
def test_other_websocket_paths_are_denied(login, fake_pve, path):
    assert_denied(login("alice"), path)
    assert fake_pve.consoles == []


def test_upstream_failure_closes_without_detail(login, fake_pve, running, db):
    alice = login("alice")
    path = grant(alice)
    fake_pve.console_refused = True
    assert_denied(alice, path)
    assert db.audit_entries()[-1]["result"] == "failed"


def test_upstream_auth_failure_closes_upstream(login, fake_pve, running, db):
    alice = login("alice")
    path = grant(alice)
    fake_pve.console_wrong_auth = True
    assert_denied(alice, path)
    assert fake_pve.consoles[0][1].closed is True
    assert db.audit_entries()[-1]["result"] == "failed"


def test_browser_cannot_pick_another_security_type(login, fake_pve, running):
    alice = login("alice")
    with open_socket(alice, grant(alice)) as socket:
        assert socket.receive_bytes() == RFB_VERSION
        socket.send_bytes(RFB_VERSION)
        assert socket.receive_bytes() == bytes([1, 1])
        socket.send_bytes(b"\x02")
        with pytest.raises(WebSocketDisconnect):
            socket.receive_bytes()
    assert fake_pve.consoles[0][1].received == []


def test_session_loss_ends_running_console(tmp_path, fake_pve, db, password_hash):
    settings = dataclasses.replace(settings_for(tmp_path), console_recheck_seconds=0.05)
    app = create_app(settings, pve=fake_pve.client(), db=db)
    fake_pve.vms[OWN]["status"] = "running"
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as alice:
        alice.post("/api/login", json={"username": "alice", "password": PASSWORD})
        with open_socket(alice, grant(alice)) as socket:
            handshake(socket)
            db.set_user_enabled("alice", False)
            deadline = time.time() + 5
            with pytest.raises(WebSocketDisconnect):
                while time.time() < deadline:
                    socket.receive_bytes()
    assert fake_pve.consoles[0][1].closed is True
