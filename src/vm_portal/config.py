"""環境変数から設定を読む。"""
import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
MIN_PROXY_PREFIX = {4: 16, 6: 48}
IPV4_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
API_URL = re.compile(r"https://(?P<host>[A-Za-z0-9][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[0-9]{1,5}))?/?")
LIMIT_HOURS = re.compile(r"[1-9]|1[0-9]|2[0-4]")
DEFAULT_LIMIT_HOURS = 12


class ConfigError(Exception):
    pass


def _required(env, name):
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"環境変数 {name} がありません")
    return value


def _origin_host(host):
    if ":" in host:
        return f"[{ipaddress.IPv6Address(host).compressed}]"
    if not re.fullmatch(r"[a-z0-9._-]+", host):
        raise ValueError(host)
    return host


def _origin(value, name="PORTAL_ORIGIN"):
    """ブラウザが送る Origin と同じ形にする。違うと変更操作がすべて 403 になる。値は CSP にも出力する。"""
    try:
        parts = urlsplit(value)
        if (
            parts.scheme != "https" or "@" in parts.netloc or "%" in parts.netloc
            or parts.path not in ("", "/") or parts.query or parts.fragment
        ):
            raise ValueError(value)
        host, port = _origin_host(parts.hostname or ""), parts.port
    except ValueError:
        raise ConfigError(f"{name} は https://ホスト[:ポート] の形式にしてください") from None
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


def _api_url(value):
    # 値はトークンの送り先で、シェルで読む portal.env にも入る。文字列全体を許可リストで見る
    match = API_URL.fullmatch(value)
    try:
        if not match:
            raise ValueError(value)
        if match["host"].startswith("["):
            ipaddress.IPv6Address(match["host"][1:-1])
        elif re.fullmatch(r"[0-9.]+", match["host"]):
            ipaddress.IPv4Address(match["host"])
        if match["port"] and not 0 < int(match["port"]) <= 65535:
            raise ValueError(value)
    except ValueError:
        raise ConfigError(
            "PVE_API_URL は https://ホスト[:ポート] を空白なしのカンマで区切って指定してください"
        ) from None
    return value.rstrip("/")


def parse_api_urls(value):
    """PVE API の接続先を読む。どの接続先にもトークンを送るので、同じクラスタのノードだけを書く。"""
    urls = tuple(dict.fromkeys(_api_url(item) for item in value.strip().split(",") if item))
    if not urls:
        raise ConfigError("環境変数 PVE_API_URL がありません")
    return urls


def _trusted_network(item):
    # % のスコープ ID と空白は、nftables の入力とシェルで読む portal.env に入れない
    if "%" in item or re.search(r"\s", item):
        raise ValueError(item)
    network = ipaddress.ip_network(item)
    if network.prefixlen < MIN_PROXY_PREFIX[network.version]:
        raise ValueError(item)
    if network.version == 6 and network.subnet_of(IPV4_MAPPED):
        raise ValueError(item)
    return network


def parse_trusted_proxies(value):
    """転送ヘッダーを信頼する範囲を読む。広く信頼すると、その範囲の誰でも接続元を偽れる。"""
    try:
        networks = [_trusted_network(item) for item in value.strip().split(",") if item]
    except ValueError:
        raise ConfigError(
            "PORTAL_TRUSTED_PROXIES は IP アドレスか CIDR を空白なしのカンマで区切ってください。"
            "範囲は IPv4 で /16、IPv6 で /48 までです"
        ) from None
    # 重なる範囲があると nftables が拒否するので、まとめる
    return tuple(
        str(network)
        for version in (4, 6)
        for network in ipaddress.collapse_addresses(n for n in networks if n.version == version)
    )


def _limit_hours(env, name):
    # 値はシェルで読む portal.env にも入る
    value = env.get(name, "").strip()
    if not value:
        return DEFAULT_LIMIT_HOURS
    if not LIMIT_HOURS.fullmatch(value):
        raise ConfigError(f"{name} は 1 から 24 の整数で指定してください")
    return int(value)


ADMIN_GUI_OFF = "off"
ADMIN_GUI_SAME_ORIGIN = "same-origin"
ADMIN_GUI_SEPARATE = "separate-listener"
ADMIN_GUI_VALUES = (ADMIN_GUI_OFF, ADMIN_GUI_SAME_ORIGIN, ADMIN_GUI_SEPARATE)
# 利用者用のポート。deploy/vm-portal.nft と __main__.py と同じ値にする
PORTAL_PORT = 8443
# サービスは特権を持たずに動くので、1024 未満のポートでは待ち受けられない
ADMIN_LISTEN = re.compile(r"(?P<host>[0-9.]+|\[[0-9A-Fa-f:.]+\]):(?P<port>[0-9]{4,5})")
ADMIN_PORT_MIN = 1024


def _admin_listen(value):
    match = ADMIN_LISTEN.fullmatch(value)
    try:
        if not match:
            raise ValueError(value)
        host = ipaddress.ip_address(match["host"].strip("[]"))
        # IPv6 だけを角括弧で囲む
        if (host.version == 6) != match["host"].startswith("[") or (host.version == 6 and host.ipv4_mapped):
            raise ValueError(value)
        port = int(match["port"])
        if not ADMIN_PORT_MIN <= port <= 65535 or port == PORTAL_PORT:
            raise ValueError(value)
    except ValueError:
        raise ConfigError(
            "PORTAL_ADMIN_LISTEN は IP アドレス:ポート（IPv6 は [アドレス]:ポート）で指定してください。"
            f"ポートは {ADMIN_PORT_MIN} から 65535 で、{PORTAL_PORT} 以外にしてください"
        ) from None
    return str(host), port


def _admin_network(item):
    # nftables の入力とシェルで読む portal.env に入るので、スコープ ID と空白を入れない
    if "%" in item or re.search(r"\s", item):
        raise ValueError(item)
    network = ipaddress.ip_network(item)
    if network.version == 6 and network.subnet_of(IPV4_MAPPED):
        raise ValueError(item)
    return network


def parse_admin_sources(value):
    """管理者用のポートに接続を許す送信元を読む。空は許さない。"""
    try:
        networks = [_admin_network(item) for item in value.strip().split(",") if item]
    except ValueError:
        networks = []
    if not networks:
        raise ConfigError(
            "PORTAL_ADMIN_ALLOWED_SOURCES は IP アドレスか CIDR を空白なしのカンマで区切って指定してください"
        )
    # 重なる範囲があると nftables が拒否するので、まとめる
    return tuple(
        str(network)
        for version in (4, 6)
        for network in ipaddress.collapse_addresses(n for n in networks if n.version == version)
    )


def parse_admin_gui(env):
    """管理者用の GUI の設定を読む。値はシェルで読む portal.env にも入る。

    separate-listener のときだけ、待ち受けるアドレス、送信元、Origin を読む。どれかがなければ起動しない。
    """
    value = env.get("PORTAL_ADMIN_GUI", "").strip() or ADMIN_GUI_OFF
    if value not in ADMIN_GUI_VALUES:
        raise ConfigError("PORTAL_ADMIN_GUI は " + "、".join(ADMIN_GUI_VALUES) + " のどれかにしてください")
    if value != ADMIN_GUI_SEPARATE:
        return {"admin_gui": value}
    missing = [
        name for name in ("PORTAL_ADMIN_LISTEN", "PORTAL_ADMIN_ALLOWED_SOURCES", "PORTAL_ADMIN_ORIGIN")
        if not env.get(name, "").strip()
    ]
    if missing:
        raise ConfigError(f"PORTAL_ADMIN_GUI が {ADMIN_GUI_SEPARATE} のときは、{'、'.join(missing)} を指定してください")
    host, port = _admin_listen(env["PORTAL_ADMIN_LISTEN"].strip())
    return {
        "admin_gui": value,
        "admin_listen_host": host,
        "admin_listen_port": port,
        "admin_allowed_sources": parse_admin_sources(env["PORTAL_ADMIN_ALLOWED_SOURCES"]),
        "admin_origin": _origin(env["PORTAL_ADMIN_ORIGIN"].strip(), "PORTAL_ADMIN_ORIGIN"),
    }


@dataclass(frozen=True)
class Settings:
    pve_api_urls: tuple[str, ...]
    pve_token_id: str
    pve_token_secret: str = field(repr=False)
    pve_ca_file: str
    origin: str
    db_path: str
    matrix_file: str = str(REPO_ROOT / "docs" / "permission-matrix.yaml")
    session_hours: int = DEFAULT_LIMIT_HOURS
    console_token_seconds: int = 30
    console_max_seconds: int = DEFAULT_LIMIT_HOURS * 3600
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
    admin_gui: str = ADMIN_GUI_OFF
    # separate-listener のときだけ使う
    admin_listen_host: str = ""
    admin_listen_port: int = 0
    admin_allowed_sources: tuple[str, ...] = ()
    admin_origin: str = ""

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        origin = _origin(_required(env, "PORTAL_ORIGIN"))
        admin = parse_admin_gui(env)
        # Origin が同じだと、利用者用の画面のスクリプトから管理者用の API を呼べる
        if admin.get("admin_origin") == origin:
            raise ConfigError("PORTAL_ADMIN_ORIGIN は PORTAL_ORIGIN と別の値にしてください")
        return cls(
            pve_api_urls=parse_api_urls(_required(env, "PVE_API_URL")),
            pve_token_id=_required(env, "PVE_TOKEN_ID"),
            pve_token_secret=_required(env, "PVE_TOKEN_SECRET"),
            pve_ca_file=_required(env, "PVE_CA_FILE"),
            origin=origin,
            db_path=_required(env, "PORTAL_DB"),
            matrix_file=env.get("PORTAL_MATRIX_FILE") or cls.matrix_file,
            session_hours=_limit_hours(env, "PORTAL_SESSION_HOURS"),
            console_max_seconds=_limit_hours(env, "PORTAL_CONSOLE_HOURS") * 3600,
            vm_nodes=tuple(node.strip() for node in env.get("PORTAL_VM_NODES", "").split(",") if node.strip()),
            vm_storage=env.get("PORTAL_VM_STORAGE", "").strip(),
            backup_storage=env.get("PORTAL_BACKUP_STORAGE", "").strip() or env.get("PORTAL_VM_STORAGE", "").strip(),
            pve_ha_token_id=env.get("PVE_HA_TOKEN_ID", "").strip(),
            pve_ha_token_secret=env.get("PVE_HA_TOKEN_SECRET", "").strip(),
            trusted_proxies=parse_trusted_proxies(env.get("PORTAL_TRUSTED_PROXIES", "")),
            **admin,
        )
