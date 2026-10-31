"""全操作を「ロール × 自テナント／他テナント」で確認する（REQ-003、REQ-005）。"""
import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount

from tests.fakes import STEP3_VM_PATHS
from vm_portal.app import PUBLIC, SESSION
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix

OWN, OTHER, MISSING = 9001, 9002, 9999
REQUESTS = [
    ("GET", "/api/vms/{vmid}", None, 200),
    ("POST", "/api/vms/{vmid}/power", {"action": "start"}, 202),
]
ALLOWED_PUBLIC = {"/api/login"}
ALLOWED_SESSION = {"/api/logout", "/api/me"}


def api_routes(app):
    """登録窓口を通らない経路が混ざっていれば失敗させる。"""
    found = []
    for route in app.routes:
        if isinstance(route, Mount):
            assert route.name == "static"
        elif hasattr(route, "original_router"):
            found += route.original_router.routes
        else:
            found.append(route)
    assert all(isinstance(route, APIRoute) and route.openapi_extra for route in found)
    return found


def test_every_route_declares_authorization(app):
    capabilities = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml").all_capabilities()
    routes = api_routes(app)
    assert routes
    for route in routes:
        capability = route.openapi_extra["x-capability"]
        if capability == PUBLIC:
            assert route.path in ALLOWED_PUBLIC
        elif capability == SESSION:
            assert route.path in ALLOWED_SESSION
        else:
            assert capability in capabilities, route.path


def test_every_vm_route_is_covered_here(app):
    # ステップ3の経路は tests/security/test_step3_*.py で確認する
    covered = {path for _method, path, _body, _status in REQUESTS} | {"/api/vms"} | STEP3_VM_PATHS
    declared = {
        route.path for route in api_routes(app)
        if route.path.startswith("/api/vms") and not route.path.endswith("/console")
    }
    assert declared == covered


def test_api_documents_are_disabled(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_unknown_api_path_is_not_found(login):
    assert login("alice").get("/api/nodes").status_code == 404


@pytest.mark.parametrize("method,path,body,_status", REQUESTS + [("GET", "/api/vms", None, 200)])
def test_anonymous_is_rejected_without_pve_access(client, fake_pve, method, path, body, _status):
    fake_pve.calls.clear()
    response = client.request(method, path.format(vmid=OWN), json=body)
    assert response.status_code == 401
    assert response.json() == {"error": "unauthenticated"}
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body,_status", REQUESTS + [("GET", "/api/vms", None, 200)])
def test_user_without_role_is_rejected(login, fake_pve, method, path, body, _status):
    alice = login("norole")
    fake_pve.calls.clear()
    response = alice.request(method, path.format(vmid=OWN), json=body)
    assert response.status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body,status", REQUESTS)
def test_own_vm_is_allowed(login, method, path, body, status):
    assert login("alice").request(method, path.format(vmid=OWN), json=body).status_code == status


@pytest.mark.parametrize("method,path,body,_status", REQUESTS)
def test_other_tenant_vm_looks_missing(login, fake_pve, method, path, body, _status):
    alice = login("alice")
    fake_pve.calls.clear()
    other = alice.request(method, path.format(vmid=OTHER), json=body)
    missing = alice.request(method, path.format(vmid=MISSING), json=body)
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    assert fake_pve.calls == []


def test_list_shows_only_own_tenant(login):
    assert [vm["vmid"] for vm in login("alice").get("/api/vms").json()] == [OWN]
    assert [vm["vmid"] for vm in login("bob").get("/api/vms").json()] == [OTHER]


@pytest.mark.parametrize("vmid", [9003, 9004])
def test_containers_and_templates_are_not_vms(login, vmid):
    # 所有権が登録されていても、LXC とテンプレートは扱わない
    alice = login("alice")
    assert vmid not in [vm["vmid"] for vm in alice.get("/api/vms").json()]
    assert alice.get(f"/api/vms/{vmid}").status_code == 404
    assert alice.post(f"/api/vms/{vmid}/power", json={"action": "start"}).status_code == 404


@pytest.mark.parametrize("action", ["start", "shutdown", "reboot", "stop", "reset"])
def test_each_power_action_reaches_the_resolved_node_only(login, fake_pve, action):
    response = login("alice").post(f"/api/vms/{OWN}/power", json={"action": action})
    assert response.status_code == 202
    assert fake_pve.power_calls() == [
        ("POST", f"/nodes/secret-node-1/qemu/{OWN}/status/{action}", "", b""),
    ]


@pytest.mark.parametrize("body", [
    {"action": "suspend"},
    {"action": "start", "node": "other-node"},
    {"action": "start", "migratedfrom": "x"},
    {"action": "start", "stateuri": "x"},
    {"action": "start", "force-cpu": "host"},
    {"action": "start", "machine": "q35"},
    {"action": "start", "targetstorage": "x"},
    {},
])
def test_power_rejects_unlisted_input(login, fake_pve, body):
    alice = login("alice")
    fake_pve.calls.clear()
    assert alice.post(f"/api/vms/{OWN}/power", json=body).status_code == 400
    assert fake_pve.calls == []


@pytest.mark.parametrize("vmid", ["abc", "0", "99", "-1", "1000000000", "9001;rm", "9001%2F..%2F1"])
def test_invalid_vmid_is_rejected(login, fake_pve, vmid):
    alice = login("alice")
    fake_pve.calls.clear()
    assert alice.get(f"/api/vms/{vmid}").status_code in (400, 404)
    assert fake_pve.calls == []


def test_query_parameters_do_not_reach_pve(login, fake_pve):
    alice = login("alice")
    fake_pve.calls.clear()
    alice.post(f"/api/vms/{OWN}/power?node=evil&vmid={OTHER}", json={"action": "start"})
    assert fake_pve.power_calls() == [("POST", f"/nodes/secret-node-1/qemu/{OWN}/status/start", "", b"")]


def test_cross_site_mutation_is_rejected(login, fake_pve):
    alice = login("alice")
    fake_pve.calls.clear()
    response = alice.post(
        f"/api/vms/{OWN}/power", json={"action": "start"}, headers={"Origin": "https://evil.example.invalid"},
    )
    assert response.status_code == 403
    assert fake_pve.calls == []


def test_power_is_audited_with_result(login, db):
    alice = login("alice")
    alice.post(f"/api/vms/{OWN}/power", json={"action": "reset"})
    alice.post(f"/api/vms/{OTHER}/power", json={"action": "stop"})
    entries = [(e["actor"], e["tenant"], e["action"], e["target"], e["result"]) for e in db.audit_entries()]
    assert ("alice", "tenant-a", "vm.power.reset", f"vm:{OWN}", "accepted") in entries
    assert ("alice", "tenant-a", "vm.access", f"vm:{OTHER}", "not_found") in entries


def test_failed_power_is_audited(login, fake_pve, db):
    alice = login("alice")
    fake_pve.fail = True
    assert alice.post(f"/api/vms/{OWN}/power", json={"action": "start"}).status_code == 502
    assert db.audit_entries()[-1]["result"] == "failed"


def test_denied_capability_is_audited(login, db):
    login("norole").post(f"/api/vms/{OWN}/power", json={"action": "start"})
    assert db.audit_entries()[-1]["result"] == "denied"
