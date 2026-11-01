"""環境変数から設定を読む。"""
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]


class ConfigError(Exception):
    pass


def _required(env, name):
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"環境変数 {name} がありません")
    return value


def _origin(value):
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.path not in ("", "/"):
        raise ConfigError("PORTAL_ORIGIN は https://ホスト[:ポート] の形式にしてください")
    # ブラウザが送る Origin と同じ形にする。違うと変更操作がすべて 403 になる
    return f"{parts.scheme}://{parts.netloc.lower().removesuffix(':443')}"


def _https_url(value):
    if urlsplit(value).scheme != "https":
        raise ConfigError("PVE_API_URL は https:// で指定してください")
    return value.rstrip("/")


def parse_trusted_proxies(value):
    """転送ヘッダーを信頼する範囲を読む。全体を信頼すると、誰でも接続元を偽れる。"""
    networks = []
    for item in filter(None, (part.strip() for part in value.split(","))):
        try:
            network = ipaddress.ip_network(item)
        except ValueError:
            raise ConfigError("PORTAL_TRUSTED_PROXIES は IP アドレスか CIDR をカンマで区切って指定してください") from None
        if network.prefixlen == 0:
            raise ConfigError("PORTAL_TRUSTED_PROXIES にすべてのアドレスを含む範囲は指定できません")
        networks.append(str(network))
    return tuple(networks)


@dataclass(frozen=True)
class Settings:
    pve_api_url: str
    pve_token_id: str
    pve_token_secret: str = field(repr=False)
    pve_ca_file: str
    origin: str
    db_path: str
    matrix_file: str = str(REPO_ROOT / "docs" / "permission-matrix.yaml")
    session_hours: int = 8
    console_token_seconds: int = 30
    console_max_seconds: int = 4 * 3600
    console_recheck_seconds: float = 5
    console_max_connections: int = 3
    vm_nodes: tuple[str, ...] = ()
    vm_storage: str = ""
    backup_storage: str = ""
    vm_cores: int = 2
    vm_task_seconds: float = 600
    vm_poll_seconds: float = 2
    vm_operation_seconds: float = 6 * 3600
    pve_ha_token_id: str = ""
    pve_ha_token_secret: str = field(default="", repr=False)
    trusted_proxies: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(
            pve_api_url=_https_url(_required(env, "PVE_API_URL")),
            pve_token_id=_required(env, "PVE_TOKEN_ID"),
            pve_token_secret=_required(env, "PVE_TOKEN_SECRET"),
            pve_ca_file=_required(env, "PVE_CA_FILE"),
            origin=_origin(_required(env, "PORTAL_ORIGIN")),
            db_path=_required(env, "PORTAL_DB"),
            matrix_file=env.get("PORTAL_MATRIX_FILE") or cls.matrix_file,
            vm_nodes=tuple(node.strip() for node in env.get("PORTAL_VM_NODES", "").split(",") if node.strip()),
            vm_storage=env.get("PORTAL_VM_STORAGE", "").strip(),
            backup_storage=env.get("PORTAL_BACKUP_STORAGE", "").strip() or env.get("PORTAL_VM_STORAGE", "").strip(),
            pve_ha_token_id=env.get("PVE_HA_TOKEN_ID", "").strip(),
            pve_ha_token_secret=env.get("PVE_HA_TOKEN_SECRET", "").strip(),
            trusted_proxies=parse_trusted_proxies(env.get("PORTAL_TRUSTED_PROXIES", "")),
        )
