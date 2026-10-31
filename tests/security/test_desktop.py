"""デスクトップ（モード 0）の認可と漏えいを確認する（REQ-011 から REQ-014）。"""
import pytest
from starlette.websockets import WebSocketDisconnect

from tests.fakes import ORIGIN, SECRET_NODE, SECRET_UPID, TICKET
from vm_portal.app import COOKIE
from vm_portal.console import RFB_VERSION

DESKTOP = 9001
OTHER_VM = 9003
NEW_UUID = "11111111-1111-4111-8111-111111111111"
PATH = "/api/desktop/console"
OTHER_ROUTES = [
    ("GET", "/api/vms", None),
    ("GET", f"/api/vms/{DESKTOP}", None),
    ("POST", f"/api/vms/{DESKTOP}/power", {"action": "stop"}),
    ("POST", f"/api/vms/{DESKTOP}/console", None),
    ("DELETE", f"/api/vms/{DESKTOP}", None),
    ("POST", "/api/vms", {"vmid": 9011, "name": "x", "iso_id": "a", "disks": [{"size_gb": 1}], "memory_mb": 256, "network_id": "n"}),
    ("GET", "/api/catalog/isos", None),
    ("GET", "/api/catalog/networks", None),
]


@pytest.fixture
def desktop_db(db, password_hash):
    tenant = db.tenant_id("tenant-a")
    db.set_tenant_mode("tenant-a", 0)
    db.add_user("dana", password_hash, tenant, ["desktop-user"])
    db.add_user("erin", password_hash, tenant, ["desktop-user"])
    db.bind_desktop(db.user_by_name("dana").id, DESKTOP)
    return db


@pytest.fixture
def dana(login, desktop_db, fake_pve):
    fake_pve.vms[DESKTOP]["status"] = "running"
    return login("dana")


def starts(fake_pve):
    return [call for call in fake_pve.power_calls() if call[1].endswith("/status/start")]


def open_socket(user, path, origin=ORIGIN):
    headers = {"origin": origin, "cookie": f"{COOKIE}={user.cookies.get(COOKIE)}"}
    return user.websocket_connect(path, headers=headers, subprotocols=["binary"])


# 権限
def test_capabilities_are_desktop_only(dana):
    assert dana.get("/api/me").json()["capabilities"] == ["desktop.console"]


def test_me_shows_no_vm_information(dana):
    text = dana.get("/api/me").text
    for word in (str(DESKTOP), "tenant-a-vm", "limits", SECRET_NODE):
        assert word not in text


@pytest.mark.parametrize("method,path,body", OTHER_ROUTES)
def test_other_routes_are_forbidden_in_mode_0(dana, fake_pve, method, path, body):
    fake_pve.calls.clear()
    assert dana.request(method, path, json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("username", ["alice", "carol", "norole"])
def test_higher_roles_get_nothing_in_mode_0(login, desktop_db, fake_pve, username):
    user = login(username)
    assert user.get("/api/me").json()["capabilities"] == []
    fake_pve.calls.clear()
    assert user.post(PATH).status_code == 403
    assert user.get("/api/vms").status_code == 403
    assert fake_pve.calls == []


def test_anonymous_is_rejected(client, desktop_db, fake_pve):
    fake_pve.calls.clear()
    assert client.post(PATH).status_code == 401
    assert fake_pve.calls == []


# 接続先はアカウントの紐付けだけで決まる
def test_running_desktop_returns_only_opaque_path(dana):
    response = dana.post(PATH)
    assert response.status_code == 201
    assert list(response.json()) == ["path"]
    for word in (str(DESKTOP), "tenant-a-vm", SECRET_NODE, SECRET_UPID, TICKET, "vncticket"):
        assert word not in response.text


@pytest.mark.parametrize("query,body", [
    (f"?vmid={OTHER_VM}", None), ("", {"vmid": OTHER_VM}), ("", {"vm": OTHER_VM, "node": "x"}),
])
def test_vm_cannot_be_chosen_by_input(dana, fake_pve, query, body):
    fake_pve.vms[OTHER_VM] = {"name": "other", "status": "running"}
    response = dana.post(f"{PATH}{query}", json=body)
    assert response.status_code == 201
    with open_socket(dana, response.json()["path"]) as socket:
        assert socket.receive_bytes() == RFB_VERSION
    assert f"/qemu/{DESKTOP}/vncwebsocket" in fake_pve.consoles[0][0]


def test_unbound_user_gets_not_found_without_pve_access(login, desktop_db, fake_pve):
    erin = login("erin")
    fake_pve.calls.clear()
    response = erin.post(PATH)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}
    assert fake_pve.calls == []


def test_desktop_connects_without_exposing_ticket(dana, fake_pve):
    with open_socket(dana, dana.post(PATH).json()["path"]) as socket:
        assert socket.receive_bytes() == RFB_VERSION
        socket.send_bytes(RFB_VERSION)
        assert socket.receive_bytes() == bytes([1, 1])
        socket.send_bytes(b"\x01")
        assert socket.receive_bytes() == bytes(4)
    assert fake_pve.consoles[0][1].auth_ok is True


def test_token_of_another_desktop_user_is_denied(dana, login, desktop_db, fake_pve):
    path = dana.post(PATH).json()["path"]
    erin = login("erin")
    with pytest.raises(WebSocketDisconnect):
        with open_socket(erin, path):
            pass
    assert fake_pve.consoles == []


def test_unbinding_denies_pending_token(dana, desktop_db, fake_pve):
    path = dana.post(PATH).json()["path"]
    desktop_db.unbind_desktop(desktop_db.user_by_name("dana").id)
    with pytest.raises(WebSocketDisconnect):
        with open_socket(dana, path):
            pass
    assert fake_pve.consoles == []
    assert dana.post(PATH).status_code == 404


def test_reused_vmid_does_not_connect_or_start(dana, fake_pve):
    fake_pve.uuids[DESKTOP] = NEW_UUID
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    assert dana.post(PATH).status_code == 404
    assert starts(fake_pve) == []


# 自動起動
def test_stopped_desktop_is_started_once_and_can_connect_later(dana, fake_pve, desktop_db):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    first = dana.post(PATH)
    assert first.status_code == 202
    assert first.json() == {"state": "starting"}
    assert dana.post(PATH).status_code == 202
    assert starts(fake_pve) == [("POST", f"/nodes/{SECRET_NODE}/qemu/{DESKTOP}/status/start", "", b"")]
    fake_pve.vms[DESKTOP]["status"] = "running"
    assert dana.post(PATH).status_code == 201
    results = [(e["action"], e["result"]) for e in desktop_db.audit_entries()]
    assert ("desktop.start", "requested") in results
    assert ("desktop.start", "accepted") in results
    assert ("desktop.console.grant", "ok") in results


def test_start_is_retried_after_wait(dana, fake_pve, app):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    dana.post(PATH)
    app.state.desktop_starts[DESKTOP] = 0
    dana.post(PATH)
    assert len(starts(fake_pve)) == 2


def test_only_start_is_used_for_power(dana, fake_pve):
    fake_pve.vms[DESKTOP]["status"] = "paused"
    assert dana.post(PATH).status_code == 202
    assert fake_pve.power_calls() == []


def test_start_failure_hides_detail_and_allows_retry(dana, fake_pve, desktop_db, app):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    original = app.state.pve.power

    async def failing(_vmid, _action):
        from vm_portal.pve import PveError
        raise PveError(f"failed on {SECRET_NODE}", status=500)

    app.state.pve.power = failing
    response = dana.post(PATH)
    assert response.status_code == 502
    assert response.json() == {"error": "upstream_unavailable"}
    assert desktop_db.audit_entries()[-1]["result"] == "failed"
    app.state.pve.power = original
    assert dana.post(PATH).status_code == 202


# 他のモードでの紐付け
def test_bound_vm_is_hidden_from_other_users_in_higher_mode(login, desktop_db, fake_pve):
    desktop_db.set_tenant_mode("tenant-a", 1)
    alice = login("alice")
    assert DESKTOP not in [vm["vmid"] for vm in alice.get("/api/vms").json()]
    fake_pve.calls.clear()
    assert alice.get(f"/api/vms/{DESKTOP}").status_code == 404
    assert alice.post(f"/api/vms/{DESKTOP}/power", json={"action": "stop"}).status_code == 404
    assert alice.post(f"/api/vms/{DESKTOP}/console").status_code == 404
    assert fake_pve.calls == []


def test_other_users_console_token_stops_working_when_vm_is_bound(login, db, fake_pve, password_hash):
    fake_pve.vms[DESKTOP]["status"] = "running"
    alice = login("alice")
    path = alice.post(f"/api/vms/{DESKTOP}/console").json()["path"]
    db.add_user("dana", password_hash, db.tenant_id("tenant-a"), ["desktop-user"])
    db.bind_desktop(db.user_by_name("dana").id, DESKTOP)
    with pytest.raises(WebSocketDisconnect):
        with open_socket(alice, path):
            pass
    assert fake_pve.consoles == []


def test_owner_keeps_desktop_when_mode_is_raised(dana, desktop_db):
    desktop_db.set_tenant_mode("tenant-a", 1)
    assert dana.get("/api/me").json()["capabilities"] == ["desktop.console"]
    assert dana.post(PATH).status_code == 201


def test_user_with_both_roles_follows_mode(login, desktop_db, fake_pve):
    desktop_db.set_user_roles("dana", ["desktop-user", "step3-manager"])
    fake_pve.vms[DESKTOP]["status"] = "running"
    dana = login("dana")
    assert dana.get("/api/me").json()["capabilities"] == ["desktop.console"]
    desktop_db.set_tenant_mode("tenant-a", 1)
    assert "vm.list" in dana.get("/api/me").json()["capabilities"]
    # 自分に紐付いた VM は、一覧でも操作できる
    assert DESKTOP in [vm["vmid"] for vm in dana.get("/api/vms").json()]
