"""テスト用の PVE。実際の API と同じ形で、内部情報を含む応答を返す。"""
import asyncio
import json
import struct
from urllib.parse import parse_qs

import httpx

from vm_portal.config import Settings
from vm_portal.console import CONSOLE_NAME, RFB_VERSION, vnc_response
from vm_portal.matrix import load_matrix
from vm_portal.pve import PveClient, PveHaClient

# 応答に現れてはならない値
SECRET_NODE = "secret-node-1"
SECRET_POOL = "secret-pool"
SECRET_STORAGE = "secret-storage"
SECRET_UPID = "UPID:secret-node-1:000ABC:00DEF:6A000000:qmstart:9001:svc@pve!portal-vm:"
CREATE_UPID = "UPID:secret-node-1:000ABC:00DEF:6A000001:qmcreate:9011:svc@pve!portal-vm:"
DELETE_UPID = "UPID:secret-node-1:000ABC:00DEF:6A000002:qmdestroy:9011:svc@pve!portal-vm:"
OPERATION_UPID = "UPID:secret-node-1:000ABC:00DEF:6A000003:qmsnapshot:9001:svc@pve!portal-vm:"
TOKEN_SECRET = "00000000-test-secret-0000"
# ステップ3の VM ごとの経路。tests/security/test_authorization.py の網羅の確認に使う
STEP3_VM_PATHS = {
    "/api/vms/{vmid}/snapshots",
    "/api/vms/{vmid}/snapshots/{snapshot_id}",
    "/api/vms/{vmid}/snapshots/{snapshot_id}/rollback",
    "/api/vms/{vmid}/backups",
    "/api/vms/{vmid}/backups/{backup_id}",
    "/api/vms/{vmid}/backups/{backup_id}/restore",
    "/api/vms/{vmid}/ha",
}
ORIGIN = "https://portal.example.invalid"
TICKET = "TICKET12-rest-of-ticket"
CHALLENGE = bytes(range(16))
# ブラウザが受け取る ServerInit。VM 名は固定の値に置き換わる
SCREEN = struct.pack(">HH", 640, 480) + bytes(range(16))
SERVER_DATA = SCREEN + struct.pack(">I", len(CONSOLE_NAME)) + CONSOLE_NAME
VM_NAME_IN_VNC = b"QEMU (secret-vm-name)"
FRAME = b"SERVER-FRAME"


class FakeVncServer:
    """PVE の vncwebsocket の代わり。実機と同じくセキュリティタイプ 2 だけを受ける。"""

    def __init__(self, ticket, wrong_auth=False):
        self.ticket = ticket
        self.wrong_auth = wrong_auth
        self.state = "version"
        self.outgoing = None
        self.received = []
        self.auth_ok = None
        self.closed = False
        self.sent_server_init = False

    def _queue(self):
        if self.outgoing is None:
            self.outgoing = asyncio.Queue()
            self.outgoing.put_nowait(RFB_VERSION)
        return self.outgoing

    async def recv(self):
        return await self._queue().get()

    async def send(self, data):
        queue = self._queue()
        if self.state == "version":
            self.state = "security"
            queue.put_nowait(bytes([1, 2]))
        elif self.state == "security":
            assert data == b"\x02"
            self.state = "auth"
            queue.put_nowait(CHALLENGE)
        elif self.state == "auth":
            self.auth_ok = data == vnc_response(self.ticket, CHALLENGE) and not self.wrong_auth
            self.state = "relay"
            queue.put_nowait(struct.pack(">I", 0 if self.auth_ok else 1))
        else:
            self.received.append(data)
            if self.sent_server_init:
                queue.put_nowait(FRAME)
            else:
                # QEMU と同じく、実際の VM 名を入れて返す
                self.sent_server_init = True
                queue.put_nowait(SCREEN + struct.pack(">I", len(VM_NAME_IN_VNC)) + VM_NAME_IN_VNC)

    async def close(self):
        self.closed = True


def fake_uuid(vmid):
    return f"00000000-0000-4000-8000-{vmid:012d}"


class FakePve:
    def __init__(self, version="9.2.25"):
        self.version = version
        self.calls = []
        self.fail = False
        self.consoles = []
        self.console_refused = False
        self.console_wrong_auth = False
        self.vms = {
            9001: {"name": "tenant-a-vm", "status": "stopped"},
            9002: {"name": "tenant-b-vm", "status": "running"},
        }
        self.containers = {9003: {"name": "a-container", "status": "running"}}
        self.templates = {9004: {"name": "a-template", "status": "stopped"}}
        self.uuids = {}
        self.created_at = 0x7000_0000
        self.create_fail = False
        self.create_silently_fails = False
        self.create_stays_locked = False
        self.create_times_out = False
        self.delete_times_out = False
        self.delete_task_fails = False
        self.task_unreachable = False
        self.token_privilege_names = ["VM.Audit", "VM.Console", "VM.PowerMgmt"]
        # VM ごとの ACL。実機と同じく継承なしの 0 を返す
        self.vm_privilege_names = {}
        self.vm_inherited_names = {}
        # 実機と同じく、ACL のない VM は一覧に出ない。None なら全 VM が見える
        self.visible_vmids = None
        self.permissions_error = False
        self.permissions_body = None
        self.permissions_raw = None
        # / の propagate 0 の権限と、VM の NoAccess
        self.root_uninherited_names = []
        self.vm_no_access = set()
        self.ha_resources = {}
        # 管理者が作ったルール。利用者に見せない
        self.ha_rules = {
            "admin-node": {"rule": "admin-node", "type": "node-affinity", "nodes": SECRET_NODE, "resources": "vm:9002"},
            "admin-group": {"rule": "admin-group", "type": "resource-affinity", "affinity": "negative", "resources": "vm:9002,vm:9003"},
        }
        self.ha_fail = False
        self.ha_times_out = False
        self.ha_held = {"Sys.Audit": 0, "Sys.Console": 0}
        self.snapshots = {}
        # リストアの間の PVE の設定。固有値が消え、ロックだけが残る
        self.config_blanked = set()
        self.config_extra = {}
        self.restore_blanks_config = False
        self.backups_hidden = False
        self.vm_delete_refused = False
        self.backups = []
        self.backup_extra_volume = False
        self.volume_delete_fails = False
        self.restored = []
        self.unused_disk = False
        self.backup_serial = 0
        self.operation_fails = False
        self.operation_task_fails = False
        self.operation_stays_running = False
        self.operation_times_out = False

    def _resources(self):
        def entry(vmid, vm, kind="qemu", template=0):
            return {
                "id": f"{kind}/{vmid}", "vmid": vmid, "type": kind, "template": template,
                "node": SECRET_NODE, "pool": SECRET_POOL, "storage": SECRET_STORAGE,
                "tags": "internal-tag", "cpu": 0.5, "mem": 1024, "uptime": 42, **vm,
            }
        resources = (
            [entry(i, vm) for i, vm in self.vms.items()]
            + [entry(i, vm, kind="lxc") for i, vm in self.containers.items()]
            + [entry(i, vm, template=1) for i, vm in self.templates.items()]
        )
        if self.visible_vmids is None:
            return resources
        return [resource for resource in resources if resource["vmid"] in self.visible_vmids]

    def handle(self, request):
        path = request.url.path.removeprefix("/api2/json")
        self.calls.append((request.method, path, request.url.query.decode(), request.content))
        if self.fail:
            return httpx.Response(500, json={"errors": f"internal failure on {SECRET_NODE}"})
        # 実機と同じく、VM 用のトークンは HA の API を呼べない
        if path.startswith("/cluster/ha"):
            return httpx.Response(403, json={"data": None})
        if path == "/version":
            return httpx.Response(200, json={"data": {"version": self.version}})
        if path == "/cluster/resources":
            return httpx.Response(200, json={"data": self._resources()})
        if path == "/access/permissions":
            if self.permissions_error:
                return httpx.Response(500, json={"errors": "failure"})
            if self.permissions_body is not None:
                return httpx.Response(200, json={"data": self.permissions_body})
            if self.permissions_raw is not None:
                return httpx.Response(200, json=self.permissions_raw)
            target = request.url.params.get("path", "/")
            held = {name: 1 for name in self.token_privilege_names}
            if target == "/":
                held |= {name: 0 for name in self.root_uninherited_names}
            else:
                vmid = int(target.removeprefix("/vms/"))
                held |= {name: 0 for name in self.vm_privilege_names.get(vmid, ())}
                held |= {name: 1 for name in self.vm_inherited_names.get(vmid, ())}
                if vmid in self.vm_no_access:
                    held = {}
            return httpx.Response(200, json={"data": {target: held}})
        parts = path.strip("/").split("/")
        if parts[:1] == ["nodes"] and parts[2] == "qemu" and parts[4:5] == ["snapshot"]:
            return self._snapshot(request, int(parts[3]), parts[5:])
        if parts[:1] == ["nodes"] and parts[2:] == ["vzdump"]:
            return self._vzdump(request)
        if parts[:1] == ["nodes"] and parts[2] == "storage" and parts[4:5] == ["content"]:
            return self._content(request, "/".join(parts[5:]))
        if request.method == "POST" and parts[:1] == ["nodes"] and parts[2:] == ["qemu"]:
            return self._create(request)
        if request.method == "DELETE" and parts[:1] == ["nodes"] and parts[2] == "qemu" and len(parts) == 4:
            if self.vm_delete_refused:
                return httpx.Response(500, json={"errors": f"locked on {SECRET_NODE}"})
            if not self.delete_task_fails:
                self.vms.pop(int(parts[3]), None)
                self._purge_ha(int(parts[3]))
            if self.delete_times_out:
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(200, json={"data": DELETE_UPID})
        if parts[:1] == ["nodes"] and parts[2] == "tasks":
            return self._task(parts[3])
        if parts[:1] == ["nodes"] and parts[2] == "qemu" and parts[4:5] == ["status"]:
            vmid = int(parts[3])
            if parts[5] == "current":
                vm = self.vms[vmid]
                return httpx.Response(200, json={"data": {
                    "status": vm["status"], "uptime": 42, "qmpstatus": vm["status"],
                    "node": SECRET_NODE, "pid": 1234, "lock": "backup",
                }})
            return httpx.Response(200, json={"data": SECRET_UPID})
        if parts[:1] == ["nodes"] and parts[2] == "qemu" and parts[4:] == ["config"]:
            vmid = int(parts[3])
            if vmid not in self.vms:
                return httpx.Response(500, json={"errors": f"no config on {SECRET_NODE}"})
            if vmid in self.config_blanked:
                return httpx.Response(200, json={"data": {"lock": "create", "digest": "secret-digest"}})
            lock = {"lock": "create"} if self.create_stays_locked else {}
            return httpx.Response(200, json={"data": {
                **lock, "name": self.vms[vmid]["name"], "memory": 1024,
                **({"unused0": f"{SECRET_STORAGE}:{vmid}/vm-{vmid}-disk-9.qcow2"} if self.unused_disk else {}),
                "meta": f"creation-qemu=11.1.3,ctime={self.created_at}", "scsi0": f"{SECRET_STORAGE}:vm-disk",
                "net0": "virtio,bridge=vmbr-secret", "tags": self.vms[vmid].get("tags", "internal-tag"),
                "smbios1": f"uuid={self.uuids.get(vmid, fake_uuid(vmid))}",
                **self.config_extra,
            }})
        if parts[:1] == ["nodes"] and parts[-1] == "vncproxy":
            return httpx.Response(200, json={"data": {
                "ticket": TICKET, "port": "5900", "user": "svc@pve",
                "upid": SECRET_UPID, "cert": "cert",
            }})
        return httpx.Response(404, json={"data": None})

    def _purge_ha(self, vmid):
        """PVE の purge と同じく、リソースとルールから外す。1 台になったルールは無効のまま残す。"""
        sid = f"vm:{vmid}"
        self.ha_resources.pop(sid, None)
        for rule in self.ha_rules.values():
            members = [item for item in rule["resources"].split(",") if item != sid]
            rule["resources"] = ",".join(members)

    def handle_ha(self, request):
        """portal-ha トークンの窓口。実機と同じく、HA の API と自分の権限しか呼べない。"""
        path = request.url.path.removeprefix("/api2/json")
        self.calls.append((request.method, path, request.url.query.decode(), request.content))
        if path == "/access/permissions":
            return httpx.Response(200, json={"data": {"/": self.ha_held}})
        if not path.startswith("/cluster/ha"):
            return httpx.Response(403, json={"data": None})
        if self.ha_fail:
            return httpx.Response(500, json={"errors": f"internal failure on {SECRET_NODE}"})
        params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        if self.ha_times_out and request.method != "GET":
            raise httpx.ReadTimeout("timeout")
        parts = path.strip("/").split("/")
        if parts[2] == "resources":
            return self._ha_resource(request, parts[3:], params)
        return self._ha_rule(request, parts[3:], params)

    def _ha_resource(self, request, rest, params):
        method = request.method
        if method == "GET":
            items = [
                {"sid": sid, "state": state, "node": SECRET_NODE, "group": "secret-group", "digest": "secret-digest"}
                for sid, state in self.ha_resources.items()
            ]
            return httpx.Response(200, json={"data": items})
        if method == "POST":
            self.ha_resources[params["sid"]] = params["state"]
        else:
            self.ha_resources.pop(rest[0], None)
            # PVE の既定では、全てのルールから VM を外す
            if request.url.params.get("purge", "1") != "0":
                self._purge_ha(int(rest[0].split(":")[1]))
        return httpx.Response(200, json={"data": None})

    def _ha_rule(self, request, rest, params):
        if request.method == "GET":
            wanted = request.url.params.get("type")
            rules = [
                {**rule, "digest": "secret-digest", "order": 1} for rule in self.ha_rules.values()
                if wanted in (None, rule["type"])
            ]
            return httpx.Response(200, json={"data": rules})
        if request.method == "DELETE":
            self.ha_rules.pop(rest[0], None)
        elif request.method == "POST":
            self.ha_rules[params["rule"]] = params
        else:
            self.ha_rules[rest[0]] = {"rule": rest[0], **params}
        return httpx.Response(200, json={"data": None})

    def ha_client(self):
        return PveHaClient(
            "https://pve.example.invalid:8006", "svc-ha@pve!portal-ha", "ha-test-secret",
            transport=httpx.MockTransport(self.handle_ha),
        )

    def _operation(self, apply):
        """タスクを始める操作の共通処理。"""
        if self.operation_fails:
            return httpx.Response(500, json={"errors": f"locked on {SECRET_NODE}"})
        if self.operation_times_out:
            raise httpx.ReadTimeout("timeout")
        if not self.operation_task_fails:
            apply()
        return httpx.Response(200, json={"data": OPERATION_UPID})

    def _snapshot(self, request, vmid, rest):
        names = self.snapshots.setdefault(vmid, [])
        if request.method == "GET":
            items = [
                {"name": name, "snaptime": 1, "description": f"secret on {SECRET_NODE}", "vmstate": 0} for name in names
            ]
            return httpx.Response(200, json={"data": [*items, {"name": "current", "digest": "secret-digest", "running": 0}]})
        if request.method == "POST" and not rest:
            params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
            return self._operation(lambda: names.append(params["snapname"]))
        if request.method == "DELETE":
            return self._operation(lambda: names.remove(rest[0]))
        return self._operation(lambda: None)

    def _new_volume(self, vmid):
        self.backup_serial += 1
        self.backups.append({
            "volid": f"{SECRET_STORAGE}:backup/vzdump-qemu-{vmid}-{self.backup_serial}.vma.zst", "vmid": vmid,
            "size": 1024 * self.backup_serial, "ctime": 0x7000_0000 + self.backup_serial, "format": "vma.zst",
            "subtype": "qemu", "content": "backup", "notes": f"on {SECRET_NODE}",
        })

    def _vzdump(self, request):
        params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}

        def apply():
            self._new_volume(int(params["vmid"]))
            if self.backup_extra_volume:
                self._new_volume(int(params["vmid"]))
        return self._operation(apply)

    def _content(self, request, volume):
        if request.method == "GET":
            vmid = request.url.params.get("vmid")
            items = [] if self.backups_hidden else [b for b in self.backups if vmid is None or str(b["vmid"]) == vmid]
            return httpx.Response(200, json={"data": items})
        if request.method == "DELETE":
            if self.volume_delete_fails or not any(b["volid"] == volume for b in self.backups):
                return httpx.Response(500, json={"errors": f"cannot remove on {SECRET_NODE}"})
            return self._operation(lambda: self.backups.remove(next(b for b in self.backups if b["volid"] == volume)))
        return httpx.Response(404, json={"data": None})

    def _create(self, request):
        if self.create_fail:
            return httpx.Response(500, json={"errors": f"storage full on {SECRET_NODE}"})
        params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        if "archive" in params:
            if self.restore_blanks_config:
                self.config_blanked.add(int(params["vmid"]))
            def restore():
                self.restored.append(params)
                self.snapshots.get(int(params["vmid"]), []).clear()
            return self._operation(restore)
        if not self.create_silently_fails:
            self.vms[int(params["vmid"])] = {"name": params["name"], "status": "stopped"}
        if self.create_times_out:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json={"data": CREATE_UPID})

    def _task(self, upid):
        if self.task_unreachable:
            return httpx.Response(595, json={"errors": "no route"})
        if upid == OPERATION_UPID:
            return httpx.Response(200, json={"data": self._operation_task()})
        running = {"status": "running"}
        stopped = {"status": "stopped", "exitstatus": "OK"}
        failed = {"status": "stopped", "exitstatus": f"unable to create on {SECRET_NODE}"}
        if upid == DELETE_UPID:
            return httpx.Response(200, json={"data": failed if self.delete_task_fails else stopped})
        if self.create_silently_fails:
            return httpx.Response(200, json={"data": failed})
        return httpx.Response(200, json={"data": running if self.create_stays_locked else stopped})

    def _operation_task(self):
        if self.operation_stays_running:
            return {"status": "running"}
        if self.operation_task_fails:
            return {"status": "stopped", "exitstatus": f"failed on {SECRET_NODE}"}
        return {"status": "stopped", "exitstatus": "OK"}

    def client(self):
        client = PveClient(
            "https://pve.example.invalid:8006", "svc@pve!portal-vm", TOKEN_SECRET,
            transport=httpx.MockTransport(self.handle),
        )
        client._connect_websocket = self._connect_console
        return client

    async def _connect_console(self, path):
        if self.console_refused:
            raise OSError("refused")
        server = FakeVncServer(TICKET, wrong_auth=self.console_wrong_auth)
        self.consoles.append((path, server))
        return server

    def power_calls(self):
        return [call for call in self.calls if call[0] == "POST" and "/status/" in call[1]]


def settings_for(tmp_path):
    return Settings(
        pve_api_urls=("https://pve.example.invalid:8006",),
        pve_token_id="svc@pve!portal-vm",
        pve_token_secret=TOKEN_SECRET,
        pve_ca_file="unused",
        origin=ORIGIN,
        db_path=str(tmp_path / "portal.sqlite3"),
        vm_nodes=(SECRET_NODE,),
        vm_storage=SECRET_STORAGE,
        vm_poll_seconds=0.01,
    )


def body_text(response):
    try:
        return json.dumps(response.json())
    except ValueError:
        return response.text


def step1_matrix(settings):
    return load_matrix(settings.matrix_file)
