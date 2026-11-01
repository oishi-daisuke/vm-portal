"""サービスの起動時に nftables の規則を読み込む。ExecStartPre から root で動くので、標準ライブラリだけを使う。"""
import ipaddress
import os
import subprocess

from .config import REPO_ROOT, parse_trusted_proxies

BASE_RULES = REPO_ROOT / "deploy" / "vm-portal.nft"


def rules(proxies):
    """基本の規則に、プロキシの範囲と、範囲の外を落とす規則を足す。プロキシがなければ基本の規則だけにする。"""
    text = BASE_RULES.read_text(encoding="utf-8")
    if not proxies:
        return text
    lines = []
    for version, name in ((4, "proxies_v4"), (6, "proxies_v6")):
        members = [proxy for proxy in proxies if ipaddress.ip_network(proxy).version == version]
        if members:
            lines.append(f"add element inet vm_portal {name} {{ {', '.join(members)} }}")
    lines.append("add rule inet vm_portal input tcp dport 8443 drop")
    return text + "\n".join(lines) + "\n"


def main(env=None):
    env = os.environ if env is None else env
    proxies = parse_trusted_proxies(env.get("PORTAL_TRUSTED_PROXIES", ""))
    # 標準入力で一度に渡し、途中まで適用された状態を作らない
    subprocess.run(["/usr/sbin/nft", "-f", "-"], input=rules(proxies).encode(), check=True)


if __name__ == "__main__":
    main()
