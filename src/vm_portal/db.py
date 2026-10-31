"""テナント、利用者、所有権、カタログ、セッション、監査ログの保存先（SQLite）。"""
import secrets
import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  mode INTEGER NOT NULL DEFAULT 1,
  vmid_min INTEGER,
  vmid_max INTEGER,
  quota_vms INTEGER NOT NULL DEFAULT 0,
  quota_memory_mb INTEGER NOT NULL DEFAULT 0,
  quota_disk_gb INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS user_roles (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  PRIMARY KEY (user_id, role)
);
CREATE TABLE IF NOT EXISTS vm_ownership (
  vmid INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  vm_uuid TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'assigned',
  state TEXT NOT NULL DEFAULT 'ready',
  node TEXT,
  memory_mb INTEGER NOT NULL DEFAULT 0,
  disk_gb INTEGER NOT NULL DEFAULT 0,
  reservation TEXT NOT NULL DEFAULT '',
  task_upid TEXT
);
CREATE TABLE IF NOT EXISTS user_desktops (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  vmid INTEGER NOT NULL UNIQUE REFERENCES vm_ownership(vmid)
);
CREATE TABLE IF NOT EXISTS iso_catalog (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  volid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS networks (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  bridge TEXT NOT NULL,
  tag INTEGER
);
CREATE TABLE IF NOT EXISTS tenant_networks (
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  network_id TEXT NOT NULL REFERENCES networks(id),
  PRIMARY KEY (tenant_id, network_id)
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY,
  at REAL NOT NULL,
  actor TEXT NOT NULL,
  tenant TEXT,
  action TEXT NOT NULL,
  target TEXT,
  result TEXT NOT NULL,
  source_ip TEXT
);
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

# 古い DB に足りない列。既存のテナントはモード 1 のまま、クォータ 0 で作成を許さない。
ADDED_COLUMNS = [
    ("tenants", "mode", "INTEGER NOT NULL DEFAULT 1"),
    ("tenants", "vmid_min", "INTEGER"),
    ("tenants", "vmid_max", "INTEGER"),
    ("tenants", "quota_vms", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "quota_memory_mb", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "quota_disk_gb", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_ownership", "name", "TEXT NOT NULL DEFAULT ''"),
    ("vm_ownership", "origin", "TEXT NOT NULL DEFAULT 'assigned'"),
    ("vm_ownership", "state", "TEXT NOT NULL DEFAULT 'ready'"),
    ("vm_ownership", "node", "TEXT"),
    ("vm_ownership", "memory_mb", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_ownership", "disk_gb", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_ownership", "reservation", "TEXT NOT NULL DEFAULT ''"),
    ("vm_ownership", "task_upid", "TEXT"),
]

OWNERSHIP_SELECT = (
    "SELECT o.*, d.user_id AS desktop_user_id FROM vm_ownership o "
    "LEFT JOIN user_desktops d ON d.vmid = o.vmid"
)

READY = "ready"
CREATING = "creating"
DELETING = "deleting"
ASSIGNED = "assigned"
CREATED = "created"


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str
    tenant_id: int
    tenant: str
    tenant_mode: int
    enabled: bool
    roles: frozenset[str]


class Database:
    def __init__(self, path):
        self.path = path
        conn = self._connect()
        try:
            with conn:
                for table, column, definition in ADDED_COLUMNS:
                    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                    if existing and column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _execute(self, sql, params=()):
        conn = self._connect()
        try:
            with conn:
                return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _change(self, sql, params=()):
        """変更した行数を返す。"""
        conn = self._connect()
        try:
            with conn:
                return conn.execute(sql, params).rowcount
        finally:
            conn.close()

    # テナント
    def add_tenant(self, name):
        self._execute("INSERT INTO tenants (name) VALUES (?)", (name,))

    def tenant_id(self, name):
        rows = self._execute("SELECT id FROM tenants WHERE name = ?", (name,))
        return rows[0]["id"] if rows else None

    def delete_tenant(self, name):
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "DELETE FROM tenant_networks WHERE tenant_id = (SELECT id FROM tenants WHERE name = ?)",
                    (name,),
                )
                return conn.execute("DELETE FROM tenants WHERE name = ?", (name,)).rowcount
        finally:
            conn.close()

    def tenants(self):
        return [dict(row) for row in self._execute("SELECT * FROM tenants ORDER BY name")]

    def set_tenant_mode(self, name, mode):
        return self._change("UPDATE tenants SET mode = ? WHERE name = ?", (mode, name))

    def set_all_tenant_modes(self, mode):
        return self._change("UPDATE tenants SET mode = ?", (mode,))

    def set_tenant_range(self, name, vmid_min, vmid_max):
        return self._change(
            "UPDATE tenants SET vmid_min = ?, vmid_max = ? WHERE name = ?", (vmid_min, vmid_max, name)
        )

    def range_overlaps(self, name, vmid_min, vmid_max):
        rows = self._execute(
            "SELECT 1 FROM tenants WHERE name != ? AND vmid_min <= ? AND vmid_max >= ?",
            (name, vmid_max, vmid_min),
        )
        return bool(rows)

    def set_tenant_quota(self, name, vms, memory_mb, disk_gb):
        return self._change(
            "UPDATE tenants SET quota_vms = ?, quota_memory_mb = ?, quota_disk_gb = ? WHERE name = ?",
            (vms, memory_mb, disk_gb, name),
        )

    def tenant_limits(self, tenant_id):
        """テナントの VM ID の範囲、上限、使用量を返す。作成中の VM も使用量に数える。"""
        tenant = self._execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,))[0]
        used = self._execute(
            "SELECT count(*) AS vms, coalesce(sum(memory_mb), 0) AS memory, "
            "coalesce(sum(disk_gb), 0) AS disk FROM vm_ownership WHERE tenant_id = ?",
            (tenant_id,),
        )[0]
        return {
            "vmid_min": tenant["vmid_min"],
            "vmid_max": tenant["vmid_max"],
            "vms": {"limit": tenant["quota_vms"], "used": used["vms"]},
            "memory_mb": {"limit": tenant["quota_memory_mb"], "used": used["memory"]},
            "disk_gb": {"limit": tenant["quota_disk_gb"], "used": used["disk"]},
        }

    # 利用者
    def add_user(self, username, password_hash, tenant_id, roles):
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO users (username, password_hash, tenant_id) VALUES (?, ?, ?)",
                    (username, password_hash, tenant_id),
                )
                conn.executemany(
                    "INSERT INTO user_roles (user_id, role) VALUES (?, ?)",
                    [(cursor.lastrowid, role) for role in roles],
                )
        finally:
            conn.close()

    def set_user_roles(self, username, roles):
        conn = self._connect()
        try:
            with conn:
                row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
                if row is None:
                    return 0
                conn.execute("DELETE FROM user_roles WHERE user_id = ?", (row["id"],))
                conn.executemany(
                    "INSERT INTO user_roles (user_id, role) VALUES (?, ?)",
                    [(row["id"], role) for role in roles],
                )
                return 1
        finally:
            conn.close()

    def delete_user(self, username):
        return self._change("DELETE FROM users WHERE username = ?", (username,))

    def set_user_enabled(self, username, enabled):
        changed = self._change("UPDATE users SET enabled = ? WHERE username = ?", (int(enabled), username))
        if not enabled:
            self._execute(
                "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = ?)",
                (username,),
            )
        return changed

    def _user(self, where, value):
        # 利用者の有無で DB の操作回数が変わらないよう、1 回の問い合わせで取得する
        rows = self._execute(
            "SELECT u.*, t.name AS tenant, t.mode AS tenant_mode, "
            "(SELECT group_concat(role, char(31)) FROM user_roles r WHERE r.user_id = u.id) AS roles "
            "FROM users u JOIN tenants t ON t.id = u.tenant_id "
            f"WHERE {where} = ?",
            (value,),
        )
        if not rows:
            return None
        row = rows[0]
        return User(
            id=row["id"],
            username=row["username"],
            password_hash=row["password_hash"],
            tenant_id=row["tenant_id"],
            tenant=row["tenant"],
            tenant_mode=row["tenant_mode"],
            enabled=bool(row["enabled"]),
            roles=frozenset(row["roles"].split("\x1f")) if row["roles"] else frozenset(),
        )

    def user_by_name(self, username):
        return self._user("u.username", username)

    # セッション
    def add_session(self, token_hash, user_id, expires_at):
        self._execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        self._execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash, user_id, expires_at),
        )

    def session_user(self, token_hash):
        rows = self._execute(
            "SELECT user_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, time.time()),
        )
        if not rows:
            return None
        return self._user("u.id", rows[0]["user_id"])

    def delete_session(self, token_hash):
        self._execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # 所有権
    def assign_vm(self, vmid, tenant_id, vm_uuid, memory_mb=0, disk_gb=0):
        self._execute(
            "INSERT INTO vm_ownership (vmid, tenant_id, vm_uuid, memory_mb, disk_gb) VALUES (?, ?, ?, ?, ?)",
            (vmid, tenant_id, vm_uuid, memory_mb, disk_gb),
        )

    def unassign_vm(self, vmid):
        return self._change("DELETE FROM vm_ownership WHERE vmid = ?", (vmid,))

    def owned_vms(self, tenant_id):
        """{VM ID: 所有権の行} を返す。"""
        rows = self._execute(f"{OWNERSHIP_SELECT} WHERE o.tenant_id = ?", (tenant_id,))
        return {row["vmid"]: dict(row) for row in rows}

    def owned_vm(self, tenant_id, vmid):
        """テナントが所有する VM の行を返す。所有していなければ None を返す。"""
        rows = self._execute(f"{OWNERSHIP_SELECT} WHERE o.tenant_id = ? AND o.vmid = ?", (tenant_id, vmid))
        return dict(rows[0]) if rows else None

    def owned_vm_uuid(self, tenant_id, vmid):
        row = self.owned_vm(tenant_id, vmid)
        return row["vm_uuid"] if row else None

    def reserve_vm(self, tenant_id, vmid, name, node, memory_mb, disk_gb):
        """VM ID とクォータを一度の取引で確認して予約する。問題があれば理由を返す。"""
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                tenant = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
                if tenant["vmid_min"] is None or not tenant["vmid_min"] <= vmid <= tenant["vmid_max"]:
                    return "vmid_out_of_range"
                if conn.execute("SELECT 1 FROM vm_ownership WHERE vmid = ?", (vmid,)).fetchone():
                    return "vmid_in_use"
                used = conn.execute(
                    "SELECT count(*) AS vms, coalesce(sum(memory_mb), 0) AS memory, "
                    "coalesce(sum(disk_gb), 0) AS disk FROM vm_ownership WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchone()
                if (
                    used["vms"] + 1 > tenant["quota_vms"]
                    or used["memory"] + memory_mb > tenant["quota_memory_mb"]
                    or used["disk"] + disk_gb > tenant["quota_disk_gb"]
                ):
                    return "quota_exceeded"
                conn.execute(
                    "INSERT INTO vm_ownership "
                    "(vmid, tenant_id, vm_uuid, name, origin, state, node, memory_mb, disk_gb, reservation) "
                    "VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?)",
                    (vmid, tenant_id, name, CREATED, CREATING, node, memory_mb, disk_gb, secrets.token_hex(8)),
                )
                return None
            finally:
                conn.execute("COMMIT")
        finally:
            conn.close()

    # 裏で動く処理は予約の識別子で行を確かめる。管理者が解除して作り直した行を巻き込まない
    def set_task(self, vmid, reservation, upid):
        self._execute(
            "UPDATE vm_ownership SET task_upid = ? WHERE vmid = ? AND reservation = ?", (upid, vmid, reservation)
        )

    def finish_create(self, vmid, reservation, vm_uuid):
        return self._change(
            "UPDATE vm_ownership SET vm_uuid = ?, state = ?, task_upid = NULL "
            "WHERE vmid = ? AND state = ? AND reservation = ?",
            (vm_uuid, READY, vmid, CREATING, reservation),
        )

    def release(self, vmid, reservation):
        return self._change("DELETE FROM vm_ownership WHERE vmid = ? AND reservation = ?", (vmid, reservation))

    def mark_deleting(self, vmid, node):
        return self._change(
            "UPDATE vm_ownership SET state = ?, node = ?, task_upid = NULL WHERE vmid = ? AND state = ?",
            (DELETING, node, vmid, READY),
        )

    def cancel_deleting(self, vmid, reservation):
        self._execute(
            "UPDATE vm_ownership SET state = ?, task_upid = NULL WHERE vmid = ? AND state = ? AND reservation = ?",
            (READY, vmid, DELETING, reservation),
        )

    def unfinished_vms(self):
        """作成中、削除中のまま残っている行を返す。再起動後に確認を再開するために使う。"""
        rows = self._execute(
            "SELECT o.*, t.name AS tenant FROM vm_ownership o JOIN tenants t ON t.id = o.tenant_id "
            "WHERE o.state != ?",
            (READY,),
        )
        return [dict(row) for row in rows]

    # デスクトップ
    def bind_desktop(self, user_id, vmid):
        self._execute("INSERT INTO user_desktops (user_id, vmid) VALUES (?, ?)", (user_id, vmid))

    def unbind_desktop(self, user_id):
        return self._change("DELETE FROM user_desktops WHERE user_id = ?", (user_id,))

    def desktop_vmid(self, user_id):
        rows = self._execute("SELECT vmid FROM user_desktops WHERE user_id = ?", (user_id,))
        return rows[0]["vmid"] if rows else None

    # カタログ
    def add_iso(self, iso_id, display_name, volid):
        self._execute(
            "INSERT INTO iso_catalog (id, display_name, volid) VALUES (?, ?, ?)", (iso_id, display_name, volid)
        )

    def delete_iso(self, iso_id):
        return self._change("DELETE FROM iso_catalog WHERE id = ?", (iso_id,))

    def isos(self):
        return [dict(row) for row in self._execute("SELECT * FROM iso_catalog ORDER BY display_name")]

    def iso(self, iso_id):
        rows = self._execute("SELECT * FROM iso_catalog WHERE id = ?", (iso_id,))
        return dict(rows[0]) if rows else None

    def add_network(self, network_id, display_name, bridge, tag):
        self._execute(
            "INSERT INTO networks (id, display_name, bridge, tag) VALUES (?, ?, ?, ?)",
            (network_id, display_name, bridge, tag),
        )

    def delete_network(self, network_id):
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM tenant_networks WHERE network_id = ?", (network_id,))
                return conn.execute("DELETE FROM networks WHERE id = ?", (network_id,)).rowcount
        finally:
            conn.close()

    def allow_network(self, tenant_id, network_id):
        self._execute("INSERT INTO tenant_networks (tenant_id, network_id) VALUES (?, ?)", (tenant_id, network_id))

    def deny_network(self, tenant_id, network_id):
        return self._change(
            "DELETE FROM tenant_networks WHERE tenant_id = ? AND network_id = ?", (tenant_id, network_id)
        )

    def tenant_networks(self, tenant_id):
        rows = self._execute(
            "SELECT n.* FROM networks n JOIN tenant_networks t ON t.network_id = n.id "
            "WHERE t.tenant_id = ? ORDER BY n.display_name",
            (tenant_id,),
        )
        return [dict(row) for row in rows]

    def tenant_network(self, tenant_id, network_id):
        rows = self._execute(
            "SELECT n.* FROM networks n JOIN tenant_networks t ON t.network_id = n.id "
            "WHERE t.tenant_id = ? AND n.id = ?",
            (tenant_id, network_id),
        )
        return dict(rows[0]) if rows else None

    # 監査ログ
    def audit(self, actor, action, result, tenant=None, target=None, source_ip=None):
        self._execute(
            "INSERT INTO audit_log (at, actor, tenant, action, target, result, source_ip) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), actor, tenant, action, target, result, source_ip),
        )

    def audit_entries(self):
        return [dict(row) for row in self._execute("SELECT * FROM audit_log ORDER BY id")]
