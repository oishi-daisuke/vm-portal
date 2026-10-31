"""テスト用の PVE。実際の API と同じ形で、内部情報を含む応答を返す。"""
import json

import httpx

from vm_portal.config import Settings
from vm_portal.matrix import load_matrix
from vm_portal.pve import PveClient

# 応答に現れてはならない値
SECRET_NODE = "secret-node-1"
SECRET_POOL = "secret-pool"
SECRET_STORAGE = "secret-storage"
SECRET_UPID = "UPID:secret-node-1:000ABC:00DEF:6A000000:qmstart:9001:svc@pve!portal-vm:"
TOKEN_SECRET = "00000000-test-secret-0000"
ORIGIN = "https://portal.example.invalid"


class FakePve:
    def __init__(self, version="9.2.25"):
        self.version = version
        self.calls = []
        self.fail = False
        self.vms = {
            9001: {"name": "tenant-a-vm", "status": "stopped"},
            9002: {"name": "tenant-b-vm", "status": "running"},
        }
        self.containers = {9003: {"name": "a-container", "status": "running"}}
        self.templates = {9004: {"name": "a-template", "status": "stopped"}}

    def _resources(self):
        def entry(vmid, vm, kind="qemu", template=0):
            return {
                "id": f"{kind}/{vmid}", "vmid": vmid, "type": kind, "template": template,
                "node": SECRET_NODE, "pool": SECRET_POOL, "storage": SECRET_STORAGE,
                "tags": "internal-tag", "cpu": 0.5, "mem": 1024, "uptime": 42, **vm,
            }
        return (
            [entry(i, vm) for i, vm in self.vms.items()]
            + [entry(i, vm, kind="lxc") for i, vm in self.containers.items()]
            + [entry(i, vm, template=1) for i, vm in self.templates.items()]
        )

    def handle(self, request):
        path = request.url.path.removeprefix("/api2/json")
        self.calls.append((request.method, path, request.url.query.decode(), request.content))
        if self.fail:
            return httpx.Response(500, json={"errors": f"internal failure on {SECRET_NODE}"})
        if path == "/version":
            return httpx.Response(200, json={"data": {"version": self.version}})
        if path == "/cluster/resources":
            return httpx.Response(200, json={"data": self._resources()})
        parts = path.strip("/").split("/")
        if parts[:1] == ["nodes"] and parts[2] == "qemu" and parts[4:5] == ["status"]:
            vmid = int(parts[3])
            if parts[5] == "current":
                vm = self.vms[vmid]
                return httpx.Response(200, json={"data": {
                    "status": vm["status"], "uptime": 42, "qmpstatus": vm["status"],
                    "node": SECRET_NODE, "pid": 1234, "lock": "backup",
                }})
            return httpx.Response(200, json={"data": SECRET_UPID})
        if parts[:1] == ["nodes"] and parts[-1] == "vncproxy":
            return httpx.Response(200, json={"data": {
                "ticket": "TICKET12-rest-of-ticket", "port": "5900", "user": "svc@pve",
                "upid": SECRET_UPID, "cert": "cert",
            }})
        return httpx.Response(404, json={"data": None})

    def client(self):
        return PveClient(
            "https://pve.example.invalid:8006", "svc@pve!portal-vm", TOKEN_SECRET,
            transport=httpx.MockTransport(self.handle),
        )

    def power_calls(self):
        return [call for call in self.calls if call[0] == "POST" and "/status/" in call[1]]


def settings_for(tmp_path):
    return Settings(
        pve_api_url="https://pve.example.invalid:8006",
        pve_token_id="svc@pve!portal-vm",
        pve_token_secret=TOKEN_SECRET,
        pve_ca_file="unused",
        origin=ORIGIN,
        db_path=str(tmp_path / "portal.sqlite3"),
    )


def body_text(response):
    try:
        return json.dumps(response.json())
    except ValueError:
        return response.text


def step1_matrix(settings):
    return load_matrix(settings.matrix_file)
