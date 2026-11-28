"""権限マトリクスを読む。有効な権限は「ロール、テナントのモード、承認済みのステップ」の積とする。"""
from dataclasses import dataclass
from pathlib import Path

import yaml

APPROVED = "approved"
# 管理者用の GUI の操作の承認の状態。ステップとは別に持つ
ADMIN_STATUS = "admin"
TOKEN = "portal-vm"
HA_TOKEN = "portal-ha"
# モード 2 以上は VM の作成に / の権限が必要になる
VM_ACL_HIGHEST_MODE = 1


class MatrixError(Exception):
    pass


@dataclass(frozen=True)
class Matrix:
    pve_minimum: str
    roles: dict[str, frozenset[str]]
    capability_steps: dict[str, int]
    approved_steps: frozenset[int]
    token_privileges: dict[int, frozenset[str]]
    ha_token_privileges: dict[int, frozenset[str]]
    # マトリクスに書かれていなければ、VM ごとの ACL を認めない
    vm_acl_max_mode: int = -1
    # 承認済みのときだけ入る。空なら管理者用の操作の経路はすべて存在しない扱いにする
    admin_operations: frozenset[str] = frozenset()

    def capabilities_for(self, roles, mode):
        """ロールが持つ capability のうち、モード以下のステップのものを返す。"""
        result = set()
        for role in roles:
            result |= self.roles.get(role, frozenset())
        return frozenset(cap for cap in result if self.capability_steps[cap] <= mode)

    def all_capabilities(self):
        return frozenset().union(*self.roles.values())

    def privileges_for_mode(self, mode):
        """モードで必要な PVE トークンの権限。"""
        return _cumulative(self.token_privileges, mode)

    def ha_privileges_for_mode(self, mode):
        """モードで必要な portal-ha トークンの権限。"""
        return _cumulative(self.ha_token_privileges, mode)


def _cumulative(by_step, mode):
    result = set()
    for step, privileges in by_step.items():
        if step <= mode:
            result |= privileges
    return frozenset(result)


def _token_privileges(data, token):
    privileges = data.get("pve_tokens", {}).get(token, {}).get("privileges_by_step", {})
    return {int(step): frozenset(values) for step, values in privileges.items()}


def _vm_acl_max_mode(data):
    value = data.get("pve_tokens", {}).get(TOKEN, {}).get("vm_acl_max_mode", -1)
    # type で比べ、true や "1" を数として受け入れない
    if type(value) is not int or not -1 <= value <= VM_ACL_HIGHEST_MODE:
        raise MatrixError(f"vm_acl_max_mode は -1 から {VM_ACL_HIGHEST_MODE} の整数にしてください: {value!r}")
    return value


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


def _admin_operations(data):
    operations = data.get("admin_operations") or {}
    if not isinstance(operations, dict) or not all(
        isinstance(name, str) and name.startswith("admin.") for name in operations
    ):
        raise MatrixError("admin_operations の名前は admin. で始めてください")
    if data["status"].get(ADMIN_STATUS) != APPROVED:
        return frozenset()
    return frozenset(operations)


def load_matrix(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    status = data["status"]
    capabilities = data["capabilities"]
    approved_steps = frozenset(
        int(key.removeprefix("step"))
        for key, value in status.items()
        if key.startswith("step") and value == APPROVED
    )
    enabled = {name for name, cap in capabilities.items() if cap["step"] in approved_steps}
    roles = {}
    for name in data["roles"]:
        expanded = _expand(name, data["roles"])
        unknown = expanded - set(capabilities)
        if unknown:
            raise MatrixError(f"未定義の capability です: {sorted(unknown)}")
        roles[name] = frozenset(expanded & enabled)
    return Matrix(
        pve_minimum=str(data["pve_minimum"]),
        roles=roles,
        capability_steps={name: cap["step"] for name, cap in capabilities.items()},
        approved_steps=approved_steps,
        token_privileges=_token_privileges(data, TOKEN),
        ha_token_privileges=_token_privileges(data, HA_TOKEN),
        vm_acl_max_mode=_vm_acl_max_mode(data),
        admin_operations=_admin_operations(data),
    )
