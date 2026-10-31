"""応答に PVE の内部情報が現れないことを確認する（REQ-104）。"""
import json

import pytest

from tests.fakes import SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, TOKEN_SECRET

OWN, OTHER = 9001, 9002
FORBIDDEN = [
    SECRET_NODE, SECRET_POOL, SECRET_STORAGE, SECRET_UPID, TOKEN_SECRET,
    "UPID", "internal-tag", "svc@pve", "portal-vm", "PVEAPIToken", "pve.example.invalid",
    "qmpstatus", '"node"', '"pool"', '"storage"', '"pid"', '"lock"', '"cpu"', '"mem"', '"tags"',
]


def assert_clean(response):
    text = response.text + json.dumps(dict(response.headers))
    for word in FORBIDDEN:
        assert word not in text, word


def test_list_contains_only_public_fields(login):
    response = login("alice").get("/api/vms")
    assert response.json() == [{"vmid": OWN, "name": "tenant-a-vm", "status": "stopped"}]
    assert_clean(response)


def test_status_contains_only_public_fields(login):
    response = login("alice").get(f"/api/vms/{OWN}")
    assert response.json() == {"status": "stopped", "uptime": 42}
    assert_clean(response)


@pytest.mark.parametrize("action", ["start", "shutdown", "reboot", "stop", "reset"])
def test_power_hides_task_id(login, action):
    response = login("alice").post(f"/api/vms/{OWN}/power", json={"action": action})
    assert response.json() == {"accepted": True}
    assert_clean(response)


def test_unknown_status_is_not_passed_through(login, fake_pve):
    fake_pve.vms[OWN]["status"] = f"weird-{SECRET_NODE}"
    alice = login("alice")
    assert alice.get("/api/vms").json()[0]["status"] == "unknown"
    assert alice.get(f"/api/vms/{OWN}").json()["status"] == "unknown"


@pytest.mark.parametrize("request_args", [
    ("GET", "/api/vms", None),
    ("GET", f"/api/vms/{OWN}", None),
    ("POST", f"/api/vms/{OWN}/power", {"action": "start"}),
])
def test_pve_failure_hides_details(login, fake_pve, request_args):
    alice = login("alice")
    fake_pve.fail = True
    method, path, body = request_args
    response = alice.request(method, path, json=body)
    assert response.status_code == 502
    assert response.json() == {"error": "upstream_unavailable"}
    assert_clean(response)


def test_me_and_errors_are_clean(login, client):
    alice = login("alice")
    for response in (
        alice.get("/api/me"),
        alice.get(f"/api/vms/{OTHER}"),
        alice.get("/api/nodes"),
        client.get("/api/vms"),
        alice.post(f"/api/vms/{OWN}/power", json={"action": "x"}),
    ):
        assert_clean(response)


def test_audit_log_keeps_no_pve_internals(login, db):
    login("alice").post(f"/api/vms/{OWN}/power", json={"action": "start"})
    text = json.dumps(db.audit_entries())
    assert SECRET_NODE not in text and "UPID" not in text
