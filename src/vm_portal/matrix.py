"""権限マトリクスを読み、承認済みのステップの capability だけを有効にする。"""
from dataclasses import dataclass
from pathlib import Path

import yaml

APPROVED = "approved"


class MatrixError(Exception):
    pass


@dataclass(frozen=True)
class Matrix:
    pve_minimum: str
    roles: dict[str, frozenset[str]]

    def capabilities_for(self, roles):
        result = set()
        for role in roles:
            result |= self.roles.get(role, frozenset())
        return frozenset(result)

    def all_capabilities(self):
        return frozenset().union(*self.roles.values())


def _expand(name, roles, seen=()):
    if name in seen:
        raise MatrixError(f"ロールの includes が循環しています: {name}")
    if name not in roles:
        raise MatrixError(f"未定義のロールです: {name}")
    role = roles[name]
    result = set(role.get("capabilities", []))
    for parent in role.get("includes", []):
        result |= _expand(parent, roles, (*seen, name))
    return result


def load_matrix(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    status = data["status"]
    capabilities = data["capabilities"]
    enabled = {
        name for name, cap in capabilities.items()
        if status.get(f"step{cap['step']}") == APPROVED
    }
    roles = {}
    for name in data["roles"]:
        expanded = _expand(name, data["roles"])
        unknown = expanded - set(capabilities)
        if unknown:
            raise MatrixError(f"未定義の capability です: {sorted(unknown)}")
        roles[name] = frozenset(expanded & enabled)
    return Matrix(pve_minimum=str(data["pve_minimum"]), roles=roles)
