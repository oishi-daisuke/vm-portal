"""テナントのモードによる提供形態の切り替えを確認する（REQ-009）。"""
import pytest

from tests.conftest import PASSWORD
from vm_portal.app import COOKIE
from vm_portal.config import REPO_ROOT
from vm_portal.matrix import load_matrix

STEP1 = {"vm.list", "vm.status", "vm.power", "vm.console"}
STEP2 = {"vm.create", "vm.delete", "catalog.iso", "catalog.network"}
MATRIX = load_matrix(REPO_ROOT / "docs" / "permission-matrix.yaml")
STEP2_REQUESTS = [
    ("POST", "/api/vms", {
        "vmid": 9011, "name": "vm", "iso_id": "debian", "disks": [{"size_gb": 1}], "memory_mb": 512, "network_id": "lan",
    }),
    ("DELETE", "/api/vms/9011", None),
    ("GET", "/api/catalog/isos", None),
    ("GET", "/api/catalog/networks", None),
]


def caps(user):
    return set(user.get("/api/me").json()["capabilities"])


@pytest.mark.parametrize("role,mode,expected", [
    ("step1-operator", 1, STEP1),
    ("step1-operator", 2, STEP1),
    ("step1-operator", 3, STEP1),
    ("step2-creator", 1, STEP1),
    ("step2-creator", 2, STEP1 | STEP2),
    ("step3-manager", 1, STEP1),
    ("step3-manager", 2, STEP1 | STEP2),
])
def test_effective_capabilities_are_role_and_mode(role, mode, expected):
    assert MATRIX.capabilities_for([role], mode) == expected


def test_unapproved_step_is_never_enabled():
    assert not {cap for cap in MATRIX.capabilities_for(["step3-manager"], 3) if MATRIX.capability_steps[cap] == 3 and 3 not in MATRIX.approved_steps}


def test_new_tenant_starts_at_mode_1(db):
    db.add_tenant("new-tenant")
    assert next(t for t in db.tenants() if t["name"] == "new-tenant")["mode"] == 1


@pytest.mark.parametrize("method,path,body", STEP2_REQUESTS)
def test_mode_1_blocks_step2_for_every_role(login, fake_pve, method, path, body):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.request(method, path, json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", STEP2_REQUESTS)
def test_mode_2_does_not_help_step1_role(login, db, fake_pve, method, path, body):
    db.set_tenant_mode("tenant-a", 2)
    alice = login("alice")
    fake_pve.calls.clear()
    assert alice.request(method, path, json=body).status_code == 403
    assert fake_pve.calls == []


def test_mode_change_applies_to_existing_session(login, db):
    carol = login("carol")
    assert caps(carol) == STEP1
    db.set_tenant_mode("tenant-a", 2)
    assert caps(carol) == STEP1 | STEP2
    assert carol.get("/api/catalog/isos").status_code == 200
    db.set_tenant_mode("tenant-a", 1)
    assert caps(carol) == STEP1
    assert carol.get("/api/catalog/isos").status_code == 403


def test_mode_of_other_tenant_does_not_apply(login, db):
    db.set_tenant_mode("tenant-b", 2)
    assert caps(login("carol")) == STEP1


def test_lowering_mode_keeps_step1_on_existing_vm(login, db, fake_pve):
    db.set_tenant_mode("tenant-a", 2)
    carol = login("carol")
    db.set_tenant_mode("tenant-a", 1)
    assert [vm["vmid"] for vm in carol.get("/api/vms").json()] == [9001]
    assert carol.post("/api/vms/9001/power", json={"action": "start"}).status_code == 202


def test_login_response_reflects_mode(client, db):
    db.set_tenant_mode("tenant-a", 2)
    body = client.post("/api/login", json={"username": "carol", "password": PASSWORD}).json()
    assert set(body["capabilities"]) == STEP1 | STEP2
    assert COOKIE in client.cookies


def test_mode_is_not_changeable_through_api(login, fake_pve):
    carol = login("carol")
    for method, path in (("POST", "/api/mode"), ("PUT", "/api/tenant"), ("POST", "/api/me")):
        assert carol.request(method, path, json={"mode": 3}).status_code in (404, 405)
    assert caps(carol) == STEP1
