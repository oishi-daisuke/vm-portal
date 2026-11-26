"""サービスの起動時に nftables の規則を読み込む。ExecStartPre から root で動くので、標準ライブラリだけを使う。"""
import ipaddress
import os
import subprocess

from .config import ADMIN_GUI_SEPARATE, PORTAL_PORT, REPO_ROOT, parse_admin_gui, parse_trusted_proxies

BASE_RULES = REPO_ROOT / "deploy" / "vm-portal.nft"
# 管理者用のポートの、送信元ごとの同時接続の上限
ADMIN_CONNECTIONS = 16


def _by_version(networks):
    return {
        version: [network for network in networks if ipaddress.ip_network(network).version == version]
        for version in (4, 6)
    }


def admin_rules(port, sources):
    """管理者用のポートは、許可した送信元だけを通し、ほかを落とす。"""
    lines = []
    for version, members in _by_version(sources).items():
        family = "ip" if version == 4 else "ip6"
        address = f"ipv{version}_addr"
        lines += [
            f"add set inet vm_portal admin_sources_v{version} {{ type {address}; flags interval; }}",
            f"add set inet vm_portal admin_connections_v{version} {{ type {address}; size 256; flags dynamic; }}",
        ]
        if members:
            lines.append(f"add element inet vm_portal admin_sources_v{version} {{ {', '.join(members)} }}")
        lines += [
            f"add rule inet vm_portal input tcp dport {port} {family} saddr @admin_sources_v{version} ct state new "
            f"add @admin_connections_v{version} {{ {family} saddr ct count over {ADMIN_CONNECTIONS} }} drop",
            f"add rule inet vm_portal input tcp dport {port} {family} saddr @admin_sources_v{version} accept",
        ]
    lines.append(f"add rule inet vm_portal input tcp dport {port} drop")
    return lines


def rules(proxies, admin=None):
    """基本の規則に、プロキシの範囲と、範囲の外を落とす規則を足す。プロキシがなければ基本の規則だけにする。

    admin は、管理者用のポートと送信元の組。separate-listener のときだけ渡す。
    """
    text = BASE_RULES.read_text(encoding="utf-8")
    lines = []
    if proxies:
        for version, members in _by_version(proxies).items():
            if members:
                lines.append(f"add element inet vm_portal proxies_v{version} {{ {', '.join(members)} }}")
        lines.append(f"add rule inet vm_portal input tcp dport {PORTAL_PORT} drop")
    if admin is not None:
        lines += admin_rules(*admin)
    if not lines:
        return text
    return text + "\n".join(lines) + "\n"


def main(env=None):
    env = os.environ if env is None else env
    proxies = parse_trusted_proxies(env.get("PORTAL_TRUSTED_PROXIES", ""))
    admin = parse_admin_gui(env)
    listener = None
    if admin["admin_gui"] == ADMIN_GUI_SEPARATE:
        listener = (admin["admin_listen_port"], admin["admin_allowed_sources"])
    # 標準入力で一度に渡し、途中まで適用された状態を作らない
    subprocess.run(["/usr/sbin/nft", "-f", "-"], input=rules(proxies, listener).encode(), check=True)


if __name__ == "__main__":
    main()
