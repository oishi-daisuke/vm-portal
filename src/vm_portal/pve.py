"""PVE API のクライアント。呼び出す API は権限マトリクスにあるものに限る。"""
import hashlib
import json
import logging
import math
import re
import ssl
from urllib.parse import quote, urlencode

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

logger = logging.getLogger("vm_portal")

POWER_ACTIONS = ("start", "shutdown", "reboot", "stop", "reset")
MAX_WEBSOCKET_MESSAGE = 16 * 1024 * 1024
REQUEST_SECONDS = 15
# 切り替え先があるときは、止まったノードで待ち続けないよう短くする
SWITCH_CONNECT_SECONDS = 5
# 接続できなかった依頼は PVE に届いていない。TLS の検証の失敗も含み、トークンは送っていない
NOT_DELIVERED = (httpx.ConnectError, httpx.ConnectTimeout)
# 基盤用の VM に付けるタグ。テナントへ渡さない
INFRA_TAG = "vm-portal-infra"
RESOURCE_AFFINITY = "resource-affinity"
SIZE_IN_GIB = {"": 1 / 1024**3, "K": 1 / 1024**2, "M": 1 / 1024, "G": 1, "T": 1024}


class PveError(Exception):
    """PVE との通信に失敗した。内容は利用者へ返さない。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

    @property
    def definitive(self):
        """PVE が依頼を拒否したと確定できるか。PVE は処理の拒否を 500 までで返す。
        通信の失敗や 501 以降（プロキシ、ノードの不達）は、処理された可能性が残る。"""
        return self.status is not None and self.status <= 500


class VmNotFound(Exception):
    """PVE に VM がない。"""


def vm_identity(config):
    """VM の設定から固有値を取り出す。VM ID と違い、VM を作り直すと変わる。"""
    match = re.search(r"(?:^|,)uuid=([0-9a-fA-F-]+)", str(config.get("smbios1", "")))
    return match.group(1).lower() if match else None


def vm_disk_gb(config):
    """VM の設定からディスク容量の合計を GiB で求める。CD-ROM は数えない。"""
    total = 0.0
    for key, value in config.items():
        if re.fullmatch(r"(scsi|virtio|sata|ide)\d+", key) and "media=cdrom" not in str(value):
            match = re.search(r"(?:^|,)size=(\d+)([KMGT]?)", str(value))
            if match:
                total += int(match.group(1)) * SIZE_IN_GIB[match.group(2)]
    return math.ceil(total)


def vm_memory_mb(config):
    """VM の設定からメモリを求める。memory は数値か current=数値 の形を取る。"""
    match = re.search(r"\d+", str(config.get("memory", 0)))
    return int(match.group()) if match else 0


def has_infra_tag(config):
    return INFRA_TAG in re.split(r"[;,\s]+", str(config.get("tags", "")).lower())


def task_started_at(upid):
    """タスクの開始時刻を返す。UPID の 5 番目の欄は開始時刻の 16 進数。読めなければ None を返す。"""
    fields = str(upid).split(":")
    try:
        return int(fields[4], 16)
    except (IndexError, ValueError):
        return None


def created_by_task(config, upid):
    """VM の作成時刻がタスクの開始より後か。"""
    created = re.search(r"(?:^|,)ctime=(\d+)", str(config.get("meta", "")))
    if not created:
        return False
    started = task_started_at(upid)
    if started is None:
        return True  # 開始時刻を読めない UPID は、他の照合に任せる
    return int(created.group(1)) >= started


def vm_config_digest(config):
    """利用者が巻き戻せる設定の要約。ポータルは作成後に設定を変えないため、違えば管理者が変えている。"""
    networks = {
        key: re.findall(r"(?:bridge|tag)=[^,]+", str(value))
        for key, value in config.items() if re.fullmatch(r"net\d+", key)
    }
    summary = [networks, vm_memory_mb(config), str(config.get("cores", "")), vm_disk_gb(config)]
    return hashlib.sha256(json.dumps(summary, sort_keys=True).encode()).hexdigest()


def has_unused_disk(config):
    """リストアで取り込まれた、VM のものとは限らないディスクがあるか。"""
    return any(re.fullmatch(r"unused\d+", key) for key in config)


def task_succeeded(task):
    return str(task.get("exitstatus", "")).startswith(("OK", "WARNINGS"))


def _version_tuple(version):
    try:
        return tuple(int(part) for part in str(version).split(".")[:2])
    except ValueError as error:
        raise PveError("PVE のバージョンを解釈できません") from error


def supports(version, minimum):
    return _version_tuple(version) >= _version_tuple(minimum)


class PveHttp:
    """PVE API への接続。呼べる API は派生クラスのメソッドに限る。"""

    def __init__(self, base_urls, token_id, token_secret, ca_file=None, transport=None):
        urls = (base_urls,) if isinstance(base_urls, str) else base_urls
        self._urls = tuple(url.rstrip("/") for url in urls)
        self._active = tuple(range(len(self._urls)))
        self._current = 0
        self._auth = f"PVEAPIToken={token_id}={token_secret}"
        self.ssl_context = ssl.create_default_context(cafile=ca_file) if ca_file else None
        self._http = httpx.AsyncClient(
            headers={"Authorization": self._auth},
            timeout=httpx.Timeout(REQUEST_SECONDS, connect=SWITCH_CONNECT_SECONDS if len(self._urls) > 1 else REQUEST_SECONDS),
            follow_redirects=False,
            verify=self.ssl_context or True,
            transport=transport,
        )

    @property
    def base_url(self):
        return self._urls[self._current]

    async def aclose(self):
        await self._http.aclose()

    def keep_endpoints(self, indexes):
        """切り替え先を絞る。バージョンを確かめていない接続先へ依頼を送らないため。"""
        self._active = tuple(indexes)
        self._current = self._active[0]

    @staticmethod
    def _may_resend(method, error):
        """別のノードへ送り直してよいか。変更の依頼は、届いていないと確定できるときだけ送り直す。"""
        if isinstance(error.__cause__, NOT_DELIVERED):
            return True
        return method == "GET" and not error.definitive

    async def _request(self, method, path, **kwargs):
        """接続先を順に試す。切り替えた接続先を使い続ける。"""
        first = self._current
        position = self._active.index(first)
        for index in self._active[position:] + self._active[:position]:
            try:
                data = await self._request_at(index, method, path, **kwargs)
            except PveError as error:
                failure = error
                if not self._may_resend(method, error):
                    raise
                continue
            # 切り替えの前に送った依頼が後から成功しても、位置を戻さない
            if index != first and self._current == first:
                self._current = index
                logger.warning("PVE_API_URL の %d 番目へ切り替えました", index + 1)
            return data
        raise failure

    async def _read_everywhere(self, path, **kwargs):
        """全接続先の応答を返す。孤立したノードはクラスタの古い内容を返すので、ないと判断するときに使う。
        起動時に接続先を絞っていれば、残りのノードが孤立している場合と区別できないので PveError にする。"""
        if len(self._active) < len(self._urls):
            raise PveError("起動時に確かめられなかった接続先があります")
        return [await self._request_at(index, "GET", path, **kwargs) for index in self._active]

    async def _request_at(self, index, method, path, **kwargs):
        try:
            response = await self._http.request(method, f"{self._urls[index]}/api2/json{path}", **kwargs)
        except httpx.HTTPError as error:
            raise PveError(f"{method} {path}: {type(error).__name__}") from error
        if response.status_code >= 400:
            raise PveError(f"{method} {path}: HTTP {response.status_code}", status=response.status_code)
        try:
            return response.json()["data"]
        except (ValueError, KeyError, TypeError) as error:
            raise PveError(f"{method} {path}: 応答を解釈できません") from error


class PveHaClient(PveHttp):
    """portal-ha トークンの窓口。Sys.Console を持つため、VM の操作と分ける。"""

    async def privileges(self):
        """トークンが / に持つ権限を {名前: 継承の有無} で返す。"""
        permissions = await self._request("GET", "/access/permissions", params={"path": "/"})
        return permissions.get("/", {})

    async def ha_vmids(self):
        """HA が有効な VM の ID を返す。"""
        resources = await self._request("GET", "/cluster/ha/resources")
        return {int(item["sid"].split(":")[1]) for item in resources if item.get("sid", "").startswith("vm:")}

    async def enable_ha(self, vmid, state):
        await self._request("POST", "/cluster/ha/resources", data={"sid": f"vm:{vmid}", "state": state})

    async def disable_ha(self, vmid):
        # purge は既定で有効で、管理者のルールからも VM を外してしまう
        await self._request("DELETE", f"/cluster/ha/resources/vm:{vmid}", params={"purge": 0})

    async def affinity_rules(self):
        rules = await self._request("GET", "/cluster/ha/rules", params={"type": RESOURCE_AFFINITY})
        return [rule for rule in rules if rule.get("type") == RESOURCE_AFFINITY]

    async def affinity_rule_ids(self):
        return {rule["rule"] for rule in await self.affinity_rules()}

    async def rule_ids_on_every_endpoint(self):
        """どれかの接続先にあるルールの ID を返す。届かない接続先があれば PveError になる。"""
        replies = await self._read_everywhere("/cluster/ha/rules", params={"type": RESOURCE_AFFINITY})
        return {rule["rule"] for rules in replies for rule in rules if rule.get("type") == RESOURCE_AFFINITY}

    @staticmethod
    def _rule_body(affinity, vmids):
        return {"type": RESOURCE_AFFINITY, "affinity": affinity, "resources": ",".join(f"vm:{vmid}" for vmid in vmids)}

    async def create_rule(self, rule_id, affinity, vmids):
        await self._request("POST", "/cluster/ha/rules", data={"rule": rule_id, **self._rule_body(affinity, vmids)})

    async def update_rule(self, rule_id, affinity, vmids):
        await self._request("PUT", f"/cluster/ha/rules/{rule_id}", data=self._rule_body(affinity, vmids))

    async def delete_rule(self, rule_id):
        await self._request("DELETE", f"/cluster/ha/rules/{rule_id}")


class PveClient(PveHttp):
    async def version(self):
        return (await self._request("GET", "/version"))["version"]

    async def endpoint_versions(self):
        """接続先ごとのバージョンを返す。使えない接続先は None にする。使用中の接続先は変えない。"""
        versions = []
        for index in range(len(self._urls)):
            try:
                versions.append((await self._request_at(index, "GET", "/version"))["version"])
            except (PveError, KeyError, TypeError):
                versions.append(None)
        return versions

    async def list_vms(self):
        """QEMU の VM だけを返す。LXC とテンプレートは扱わない。"""
        resources = await self._request("GET", "/cluster/resources", params={"type": "vm"})
        return [
            resource for resource in resources
            if resource.get("type") == "qemu" and not resource.get("template")
        ]

    async def all_vmids(self):
        """種類を問わず、クラスタで使われている VM ID を返す。"""
        resources = await self._request("GET", "/cluster/resources", params={"type": "vm"})
        return {resource.get("vmid") for resource in resources}

    async def vmids_on_every_endpoint(self):
        """どれかの接続先にある VM ID を返す。届かない接続先があれば PveError になる。"""
        replies = await self._read_everywhere("/cluster/resources", params={"type": "vm"})
        return {resource.get("vmid") for resources in replies for resource in resources}

    async def _held_at(self, path):
        """トークン自身がパスに持つ権限を {名前: 下位へ継承されるか} で返す。想定外の応答は権限なしとする。"""
        permissions = await self._request("GET", "/access/permissions", params={"path": path})
        held = permissions.get(path) if isinstance(permissions, dict) else None
        return held if isinstance(held, dict) else {}

    async def token_privileges(self):
        """トークン自身が / に持ち、下位へ継承される権限を返す。"""
        # 値が 0 の権限は下位のパスへ継承されない
        return frozenset(name for name, inherited in (await self._held_at("/")).items() if inherited)

    async def vm_token_privileges(self, vmid):
        """トークン自身が VM に持つ権限を {名前: 下位へ継承されるか} で返す。上位から継承した分も含む。"""
        return await self._held_at(f"/vms/{vmid}")

    async def iso_exists(self, node, volid):
        storage = volid.split(":", 1)[0]
        content = await self._request("GET", f"/nodes/{node}/storage/{storage}/content", params={"content": "iso"})
        return any(item.get("volid") == volid for item in content)

    async def create_vm(self, node, params):
        """作成を依頼し、タスクの UPID を返す。"""
        return await self._request("POST", f"/nodes/{node}/qemu", data=params)

    async def delete_vm(self, vmid, node):
        """削除を依頼し、タスクの UPID を返す。"""
        return await self._request(
            "DELETE", f"/nodes/{node}/qemu/{vmid}", params={"purge": 1, "destroy-unreferenced-disks": 0},
        )

    async def list_snapshots(self, vmid, node):
        return await self._request("GET", f"/nodes/{node}/qemu/{vmid}/snapshot")

    async def create_snapshot(self, vmid, node, snapname):
        """メモリは保存しない。タスクの UPID を返す。"""
        return await self._request("POST", f"/nodes/{node}/qemu/{vmid}/snapshot", data={"snapname": snapname})

    async def delete_snapshot(self, vmid, node, snapname):
        return await self._request("DELETE", f"/nodes/{node}/qemu/{vmid}/snapshot/{snapname}")

    async def rollback_snapshot(self, vmid, node, snapname):
        return await self._request("POST", f"/nodes/{node}/qemu/{vmid}/snapshot/{snapname}/rollback")

    async def list_backups(self, vmid, node, storage):
        return await self._request(
            "GET", f"/nodes/{node}/storage/{storage}/content", params={"content": "backup", "vmid": vmid},
        )

    async def run_backup(self, vmid, node, storage):
        """ここに挙げた値だけを渡す。タスクの UPID を返す。"""
        return await self._request("POST", f"/nodes/{node}/vzdump", data={
            "vmid": vmid, "storage": storage, "mode": "snapshot", "compress": "zstd", "remove": 0,
        })

    async def restore_backup(self, vmid, node, volid):
        """停止中の同じ VM へ上書きする。タスクの UPID を返す。"""
        return await self._request("POST", f"/nodes/{node}/qemu", data={"vmid": vmid, "archive": volid, "force": 1})

    async def delete_volume(self, node, volid):
        storage = volid.split(":", 1)[0]
        return await self._request("DELETE", f"/nodes/{node}/storage/{storage}/content/{quote(volid, safe='')}")

    async def task_status(self, node, upid):
        return await self._request("GET", f"/nodes/{node}/tasks/{quote(upid, safe='')}/status")

    async def node_of(self, vmid):
        return await self._node_of(vmid)

    async def _node_of(self, vmid):
        for vm in await self.list_vms():
            if vm.get("vmid") == vmid:
                return vm["node"]
        raise VmNotFound(vmid)

    async def vm_config(self, vmid, node=None):
        node = node or await self._node_of(vmid)
        return await self._request("GET", f"/nodes/{node}/qemu/{vmid}/config")

    async def vm_status(self, vmid, node=None):
        node = node or await self._node_of(vmid)
        return await self._request("GET", f"/nodes/{node}/qemu/{vmid}/status/current")

    async def power(self, vmid, action):
        if action not in POWER_ACTIONS:
            raise ValueError(action)
        node = await self._node_of(vmid)
        await self._request("POST", f"/nodes/{node}/qemu/{vmid}/status/{action}")

    async def open_console(self, vmid):
        """VNC の WebSocket を開き、(チケット, 接続) を返す。チケットは VNC 認証にだけ使う。"""
        node = await self._node_of(vmid)
        data = await self._request(
            "POST", f"/nodes/{node}/qemu/{vmid}/vncproxy", data={"websocket": 1},
        )
        query = urlencode({"port": data["port"], "vncticket": data["ticket"]})
        path = f"/api2/json/nodes/{node}/qemu/{vmid}/vncwebsocket?{query}"
        try:
            return data["ticket"], await self._connect_websocket(path)
        except (OSError, TimeoutError, WebSocketException) as error:
            raise PveError(f"vncwebsocket: {type(error).__name__}") from error

    async def _connect_websocket(self, path):
        url = self.base_url.replace("https://", "wss://", 1) + path
        return await connect(
            url,
            ssl=self.ssl_context,
            subprotocols=["binary"],
            additional_headers={"Authorization": self._auth},
            max_size=MAX_WEBSOCKET_MESSAGE,
            open_timeout=15,
        )
