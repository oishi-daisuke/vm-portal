"""HA とアフィニティの認可、他テナントへの影響、漏えいを確認する（REQ-303 から REQ-306）。"""
import dataclasses
import inspect
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, SECRET_NODE, fake_uuid, settings_for
from tests.security.conftest import ASSIGNED, MISSING, OTHER, OWN, wait_for
from vm_portal import pve as pve_module
from vm_portal.app import create_app
from vm_portal.pve import PveClient, PveHaClient

SECOND = 9013
THIRD = 9014
RULE_ID = "vp0123456789abcdef"
FORBIDDEN = [SECRET_NODE, "secret-group", "secret-digest", "UPID", '"sid"', '"node"', '"group"', '"digest"', '"order"', "admin-node", "admin-group"]
VM_REQUESTS = [
    ("GET", "/api/vms/{vmid}/ha", None),
    ("PUT", "/api/vms/{vmid}/ha", {"enabled": True}),
]
RULE_REQUESTS = [
    ("GET", "/api/affinity-rules", None),
    ("POST", "/api/affinity-rules", {"vmids": [OWN, SECOND], "affinity": "negative"}),
    ("PUT", f"/api/affinity-rules/{RULE_ID}", {"vmids": [OWN, SECOND], "affinity": "negative"}),
    ("DELETE", f"/api/affinity-rules/{RULE_ID}", None),
]


@pytest.fixture
def ha(step3, fake_pve):
    """tenant-a に作成した VM を足す。"""
    for vmid in (SECOND, THIRD):
        fake_pve.vms[vmid] = {"name": f"vm-{vmid}", "status": "stopped"}
        step3.assign_vm(vmid, step3.tenant_id("tenant-a"), fake_uuid(vmid))
        step3._execute("UPDATE vm_ownership SET origin = 'created' WHERE vmid = ?", (vmid,))
    return step3


def enable(user, *vmids):
    for vmid in vmids:
        assert user.put(f"/api/vms/{vmid}/ha", json={"enabled": True}).status_code == 200


def create_rule(user, vmids=(OWN, SECOND), affinity="positive"):
    return user.post("/api/affinity-rules", json={"vmids": list(vmids), "affinity": affinity})


# 認可
@pytest.mark.parametrize("method,path,body", [
    *[(m, p.format(vmid=OWN), b) for m, p, b in VM_REQUESTS], *RULE_REQUESTS,
])
def test_anonymous_is_rejected(client, ha, fake_pve, method, path, body):
    fake_pve.calls.clear()
    assert client.request(method, path, json=body).status_code == 401
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", [
    *[(m, p.format(vmid=OWN), b) for m, p, b in VM_REQUESTS], *RULE_REQUESTS,
])
@pytest.mark.parametrize("user", ["alice", "norole"])
def test_lower_roles_are_rejected(login, ha, fake_pve, user, method, path, body):
    client = login(user)
    fake_pve.calls.clear()
    assert client.request(method, path, json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", [
    *[(m, p.format(vmid=OWN), b) for m, p, b in VM_REQUESTS], *RULE_REQUESTS,
])
@pytest.mark.parametrize("mode", [1, 2])
def test_lower_mode_is_rejected(login, ha, fake_pve, mode, method, path, body):
    ha.set_tenant_mode("tenant-a", mode)
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.request(method, path, json=body).status_code == 403
    assert fake_pve.calls == []


@pytest.mark.parametrize("method,path,body", VM_REQUESTS)
def test_other_tenant_vm_looks_missing(login, ha, fake_pve, method, path, body):
    carol = login("carol")
    fake_pve.calls.clear()
    other = carol.request(method, path.format(vmid=OTHER), json=body)
    missing = carol.request(method, path.format(vmid=MISSING), json=body)
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    assert fake_pve.calls == []
    assert f"vm:{OTHER}" not in fake_pve.ha_resources


@pytest.mark.parametrize("method,path,body", VM_REQUESTS)
def test_assigned_vm_is_not_supported(login, ha, fake_pve, method, path, body):
    carol = login("carol")
    fake_pve.calls.clear()
    response = carol.request(method, path.format(vmid=ASSIGNED), json=body)
    assert (response.status_code, response.json()) == (403, {"error": "not_supported"})
    assert fake_pve.calls == []


# HA
def test_enable_keeps_stopped_vm_stopped(login, ha, fake_pve):
    carol = login("carol")
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": True}).json() == {"enabled": True}
    assert fake_pve.ha_resources == {f"vm:{OWN}": "stopped"}
    assert carol.get(f"/api/vms/{OWN}/ha").json() == {"enabled": True}


def test_enable_keeps_running_vm_running(login, ha, fake_pve):
    fake_pve.vms[OWN]["status"] = "running"
    enable(login("carol"), OWN)
    assert fake_pve.ha_resources == {f"vm:{OWN}": "started"}


def test_enable_sends_only_sid_and_state(login, ha, fake_pve):
    carol = login("carol")
    fake_pve.calls.clear()
    enable(carol, OWN)
    posts = [c for c in fake_pve.calls if c[0] == "POST"]
    assert posts == [("POST", "/cluster/ha/resources", "", f"sid=vm%3A{OWN}&state=stopped".encode())]


@pytest.mark.parametrize("body", [
    {}, {"enabled": "yes-please"}, {"enabled": True, "group": "x"}, {"enabled": True, "state": "started"},
    {"enabled": True, "max_relocate": 9}, {"enabled": True, "node": "x"}, {"enabled": True, "failback": 0},
])
def test_ha_rejects_unlisted_input(login, ha, fake_pve, body):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.put(f"/api/vms/{OWN}/ha", json=body).status_code == 400
    assert fake_pve.calls == []


def test_enable_and_disable_are_idempotent(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, OWN)
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False}).status_code == 200
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False}).status_code == 200
    assert fake_pve.ha_resources == {}


def test_read_shows_nothing_about_other_vms(login, ha, fake_pve):
    fake_pve.ha_resources[f"vm:{OTHER}"] = "started"
    assert login("carol").get(f"/api/vms/{OWN}/ha").json() == {"enabled": False}


def test_disable_is_refused_while_in_rule(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    assert create_rule(carol).status_code == 201
    response = carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False})
    assert (response.status_code, response.json()) == (409, {"error": "in_rule"})
    assert f"vm:{OWN}" in fake_pve.ha_resources


def test_reused_vmid_cannot_change_ha(login, ha, fake_pve):
    carol = login("carol")
    fake_pve.uuids[OWN] = "00000000-0000-4000-8000-999999999999"
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": True}).status_code == 404
    assert fake_pve.ha_resources == {}


def test_busy_vm_cannot_change_ha(login, ha, fake_pve):
    carol = login("carol")
    fake_pve.operation_stays_running = True
    assert carol.post(f"/api/vms/{OWN}/backups").status_code == 202
    response = carol.put(f"/api/vms/{OWN}/ha", json={"enabled": True})
    assert (response.status_code, response.json()) == (409, {"error": "busy"})


def test_missing_ha_token_is_reported(tmp_path, ha, fake_pve):
    app = create_app(settings_for(tmp_path), pve=fake_pve.client(), db=ha)
    assert app.state.pve_ha is None
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as carol:
        assert carol.post("/api/login", json={"username": "carol", "password": PASSWORD}).status_code == 200
        response = carol.put(f"/api/vms/{OWN}/ha", json={"enabled": True})
        assert (response.status_code, response.json()) == (503, {"error": "not_configured"})
        assert carol.get("/api/affinity-rules").status_code == 503
        # HA 以外のステップ3は使える
        assert carol.get(f"/api/vms/{OWN}/snapshots").status_code == 200


def test_vm_token_cannot_reach_ha_api(fake_pve):
    assert fake_pve.handle_ha is not fake_pve.handle
    assert not hasattr(PveClient, "enable_ha")
    assert not hasattr(PveHaClient, "power")
    assert not hasattr(PveHaClient, "vm_config")


# ルール
def test_rule_lifecycle(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND, THIRD)
    created = create_rule(carol)
    assert created.status_code == 201
    rule_id = created.json()["id"]
    assert created.json() == {"id": rule_id, "vmids": [OWN, SECOND], "affinity": "positive"}
    assert fake_pve.ha_rules[rule_id]["resources"] == f"vm:{OWN},vm:{SECOND}"
    assert fake_pve.ha_rules[rule_id]["type"] == "resource-affinity"
    assert carol.get("/api/affinity-rules").json() == {"items": [created.json()]}

    state = carol.app.state
    state.settings = dataclasses.replace(state.settings, vm_nodes=("node-a", "node-b"))
    updated = carol.put(f"/api/affinity-rules/{rule_id}", json={"vmids": [SECOND, THIRD], "affinity": "negative"})
    assert updated.status_code == 200
    assert fake_pve.ha_rules[rule_id]["affinity"] == "negative"
    assert fake_pve.ha_rules[rule_id]["resources"] == f"vm:{SECOND},vm:{THIRD}"
    # 外した VM は HA を無効にできる
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False}).status_code == 200

    assert carol.delete(f"/api/affinity-rules/{rule_id}").status_code == 204
    assert rule_id not in fake_pve.ha_rules
    assert carol.get("/api/affinity-rules").json() == {"items": []}


def test_rule_cannot_include_other_tenant_vm(login, ha, fake_pve):
    carol, bob = login("carol"), login("bob")
    enable(carol, OWN)
    enable(bob, OTHER)
    fake_pve.calls.clear()
    other = create_rule(carol, (OWN, OTHER))
    missing = create_rule(carol, (OWN, MISSING))
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    assert not [rule for rule in fake_pve.ha_rules if rule.startswith("vp")]


def test_rule_cannot_include_assigned_vm(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN)
    fake_pve.ha_resources[f"vm:{ASSIGNED}"] = "started"
    assert create_rule(carol, (OWN, ASSIGNED)).status_code == 403


def test_rule_needs_ha_on_every_vm(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN)
    response = create_rule(carol)
    assert (response.status_code, response.json()) == (409, {"error": "ha_required"})
    assert not [rule for rule in fake_pve.ha_rules if rule.startswith("vp")]


def test_vm_can_belong_to_one_rule_only(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND, THIRD)
    assert create_rule(carol).status_code == 201
    response = create_rule(carol, (SECOND, THIRD), "positive")
    assert (response.status_code, response.json()) == (409, {"error": "already_in_rule"})


def test_negative_rule_cannot_exceed_node_count(login, ha, fake_pve):
    # settings_for のノードは 1 台
    carol = login("carol")
    enable(carol, OWN, SECOND)
    fake_pve.calls.clear()
    response = create_rule(carol, affinity="negative")
    assert (response.status_code, response.json()) == (400, {"error": "too_many_vms"})
    assert fake_pve.calls == []


def test_negative_rule_within_node_count(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    state = carol.app.state
    state.settings = dataclasses.replace(state.settings, vm_nodes=("node-a", "node-b"))
    created = create_rule(carol, affinity="negative")
    assert created.status_code == 201
    assert fake_pve.ha_rules[created.json()["id"]]["affinity"] == "negative"


@pytest.mark.parametrize("body", [
    {},
    {"vmids": [OWN], "affinity": "negative"},
    {"vmids": [OWN, OWN], "affinity": "positive"},
    {"vmids": [OWN, SECOND], "affinity": "maybe"},
    {"vmids": [OWN, SECOND]},
    {"vmids": [OWN, 1], "affinity": "positive"},
    {"vmids": [OWN, SECOND], "affinity": "positive", "nodes": "x"},
    {"vmids": [OWN, SECOND], "affinity": "positive", "type": "node-affinity"},
    {"vmids": [OWN, SECOND], "affinity": "positive", "rule": "evil"},
    {"vmids": [OWN, SECOND], "affinity": "positive", "disable": 1},
    {"vmids": [OWN, SECOND], "affinity": "positive", "comment": "x"},
    {"vmids": list(range(9000, 9009)), "affinity": "positive"},
])
def test_rule_rejects_unlisted_input(login, ha, fake_pve, body):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.post("/api/affinity-rules", json=body).status_code == 400
    assert fake_pve.calls == []


def test_other_tenant_rule_looks_missing(login, ha, fake_pve):
    carol, bob = login("carol"), login("bob")
    enable(carol, OWN, SECOND)
    rule_id = create_rule(carol).json()["id"]
    assert bob.get("/api/affinity-rules").json() == {"items": []}
    fake_pve.calls.clear()
    other = bob.delete(f"/api/affinity-rules/{rule_id}")
    missing = bob.delete(f"/api/affinity-rules/{RULE_ID}")
    assert other.status_code == 404
    assert (other.status_code, other.content) == (missing.status_code, missing.content)
    body = {"vmids": [OTHER, OWN], "affinity": "positive"}
    assert bob.put(f"/api/affinity-rules/{rule_id}", json=body).status_code == 404
    assert fake_pve.calls == []
    assert rule_id in fake_pve.ha_rules


@pytest.mark.parametrize("rule_id", ["admin-node", "admin-group", "vp123", "VP0123456789ABCDEF"])
def test_admin_rule_cannot_be_targeted(login, ha, fake_pve, rule_id):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.delete(f"/api/affinity-rules/{rule_id}").status_code in (400, 404)
    assert carol.put(f"/api/affinity-rules/{rule_id}", json={"vmids": [OWN, SECOND], "affinity": "positive"}).status_code in (400, 404)
    assert fake_pve.calls == []
    assert {"admin-node", "admin-group"} <= set(fake_pve.ha_rules)


def test_rule_removed_outside_portal_is_forgotten(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    rule_id = create_rule(carol).json()["id"]
    del fake_pve.ha_rules[rule_id]
    assert carol.get("/api/affinity-rules").json() == {"items": []}
    # 記録が残っていると HA を無効にできなくなる
    assert carol.put(f"/api/vms/{OWN}/ha", json={"enabled": False}).status_code == 200


def test_refused_rule_leaves_no_record(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    original = fake_pve.handle_ha

    def refuse(request):
        if request.method == "POST" and request.url.path.endswith("/rules"):
            return pve_module.httpx.Response(500, json={"errors": "conflict"})
        return original(request)
    ha_client = pve_module.PveHaClient(
        "https://pve.example.invalid:8006", "svc-ha@pve!portal-ha", "secret", transport=pve_module.httpx.MockTransport(refuse),
    )
    carol.app.state.pve_ha = ha_client
    assert create_rule(carol).status_code == 502
    assert carol.get("/api/affinity-rules").json() == {"items": []}
    assert ha.rule_of_vm(OWN) is None


def test_unknown_rule_result_recovers_on_next_check(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    fake_pve.ha_times_out = True
    assert create_rule(carol).status_code == 502
    fake_pve.ha_times_out = False
    # PVE になければ記録から外れ、VM は他のルールに入れる
    assert carol.get("/api/affinity-rules").json() == {"items": []}
    assert create_rule(carol).status_code == 201


# VM の削除
def test_deleting_vm_removes_two_member_rule(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    rule_id = create_rule(carol).json()["id"]
    assert carol.delete(f"/api/vms/{OWN}").status_code == 202
    assert wait_for(lambda: ha.owned_vm(ha.tenant_id("tenant-a"), OWN) is None)
    assert rule_id not in fake_pve.ha_rules
    assert ha.rule_of_vm(SECOND) is None
    assert f"vm:{OWN}" not in fake_pve.ha_resources


def test_deleting_vm_keeps_rule_with_remaining_members(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND, THIRD)
    rule_id = create_rule(carol, (OWN, SECOND, THIRD), "positive").json()["id"]
    assert carol.delete(f"/api/vms/{OWN}").status_code == 202
    assert wait_for(lambda: ha.owned_vm(ha.tenant_id("tenant-a"), OWN) is None)
    assert ha.rule_of_vm(SECOND)["vmids"] == [SECOND, THIRD]
    assert fake_pve.ha_rules[rule_id]["resources"] == f"vm:{SECOND},vm:{THIRD}"


def test_rule_delete_failure_does_not_block_vm_delete(login, ha, fake_pve):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    assert create_rule(carol).status_code == 201
    fake_pve.ha_fail = True
    assert carol.delete(f"/api/vms/{OWN}").status_code == 202
    assert wait_for(lambda: ha.owned_vm(ha.tenant_id("tenant-a"), OWN) is None)
    assert ha.rule_of_vm(SECOND) is None
    assert any(e["action"] == "vm.affinity.delete" and e["result"] == "failed" for e in ha.audit_entries())


# 見せないもの（REQ-305、REQ-306）
def test_responses_hide_internal_values(login, ha, fake_pve):
    carol = login("carol")
    fake_pve.ha_resources[f"vm:{OTHER}"] = "started"
    responses = [carol.put(f"/api/vms/{OWN}/ha", json={"enabled": True})]
    responses.append(carol.put(f"/api/vms/{SECOND}/ha", json={"enabled": True}))
    responses.append(carol.get(f"/api/vms/{OWN}/ha"))
    responses.append(create_rule(carol, affinity="positive"))
    responses.append(carol.get("/api/affinity-rules"))
    fake_pve.ha_fail = True
    responses.append(carol.get(f"/api/vms/{OWN}/ha"))
    for response in responses:
        text = response.text + json.dumps(dict(response.headers))
        for word in FORBIDDEN:
            assert word not in text, word


def test_list_contains_only_portal_rules(login, ha):
    # 管理者のルールと node-affinity は見えない
    assert login("carol").get("/api/affinity-rules").json() == {"items": []}


def test_ha_client_has_no_forbidden_api():
    source = inspect.getsource(pve_module)
    for word in ("migrate", "relocate", "arm-ha", "/cluster/ha/groups", "/cluster/options", "/cluster/backup",
                 "termproxy", "vncshell", "spiceshell", "file-restore", "prunebackups", "extractconfig"):
        assert word not in source, word


@pytest.mark.parametrize("path", [
    "/api/nodes", "/api/vms/9011/migrate", "/api/vms/9011/ha/migrate", "/api/vms/9011/ha/relocate",
    "/api/cluster/options", "/api/affinity-rules/node",
])
def test_no_route_for_placement(login, ha, fake_pve, path):
    carol = login("carol")
    fake_pve.calls.clear()
    assert carol.post(path, json={"target": "x"}).status_code in (400, 404, 405)
    assert fake_pve.calls == []


def test_operations_are_audited(login, ha):
    carol = login("carol")
    enable(carol, OWN, SECOND)
    rule_id = create_rule(carol).json()["id"]
    carol.delete(f"/api/affinity-rules/{rule_id}")
    entries = [(e["actor"], e["action"], e["target"], e["result"]) for e in ha.audit_entries()]
    assert ("carol", "vm.ha.enable", f"vm:{OWN}", "ok") in entries
    assert ("carol", "vm.affinity.create", f"rule:{rule_id}", "ok") in entries
    assert ("carol", "vm.affinity.delete", f"rule:{rule_id}", "ok") in entries
