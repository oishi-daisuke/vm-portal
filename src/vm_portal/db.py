"""テナント、利用者、所有権、カタログ、セッション、監査ログの保存先（SQLite）。"""
import secrets
import sqlite3
import time
from dataclasses import dataclass, field

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  mode INTEGER NOT NULL DEFAULT 1,
  vmid_min INTEGER,
  vmid_max INTEGER,
  quota_vms INTEGER NOT NULL DEFAULT 0,
  quota_memory_mb INTEGER NOT NULL DEFAULT 0,
  quota_disk_gb INTEGER NOT NULL DEFAULT 0,
  quota_backup_gb INTEGER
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
  task_upid TEXT,
  restore_failed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_desktops (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  vmid INTEGER NOT NULL UNIQUE REFERENCES vm_ownership(vmid)
);
CREATE TABLE IF NOT EXISTS vm_operations (
  vmid INTEGER PRIMARY KEY REFERENCES vm_ownership(vmid) ON DELETE CASCADE,
  op_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  target_id TEXT,
  node TEXT NOT NULL,
  task_upid TEXT,
  actor TEXT NOT NULL,
  started_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS vm_snapshots (
  id TEXT PRIMARY KEY,
  vmid INTEGER NOT NULL REFERENCES vm_ownership(vmid) ON DELETE CASCADE,
  vm_uuid TEXT NOT NULL,
  snapname TEXT NOT NULL,
  display_name TEXT NOT NULL,
  created_at REAL NOT NULL,
  state TEXT NOT NULL,
  config_digest TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS vm_backups (
  id TEXT PRIMARY KEY,
  vmid INTEGER NOT NULL REFERENCES vm_ownership(vmid),
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  vm_uuid TEXT NOT NULL,
  volid TEXT,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  state TEXT NOT NULL,
  config_digest TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS affinity_rules (
  id TEXT PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  affinity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS affinity_rule_vms (
  rule_id TEXT NOT NULL REFERENCES affinity_rules(id) ON DELETE CASCADE,
  vmid INTEGER NOT NULL UNIQUE REFERENCES vm_ownership(vmid),
  PRIMARY KEY (rule_id, vmid)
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
CREATE TABLE IF NOT EXISTS admins (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  totp_secret TEXT NOT NULL,
  totp_last_step INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS admin_sessions (
  token_hash TEXT PRIMARY KEY,
  admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
  expires_at REAL NOT NULL,
  last_seen REAL NOT NULL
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
    ("tenants", "quota_backup_gb", "INTEGER"),
    ("vm_ownership", "name", "TEXT NOT NULL DEFAULT ''"),
    ("vm_ownership", "origin", "TEXT NOT NULL DEFAULT 'assigned'"),
    ("vm_ownership", "state", "TEXT NOT NULL DEFAULT 'ready'"),
    ("vm_ownership", "node", "TEXT"),
    ("vm_ownership", "memory_mb", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_ownership", "disk_gb", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_ownership", "reservation", "TEXT NOT NULL DEFAULT ''"),
    ("vm_ownership", "task_upid", "TEXT"),
    ("vm_ownership", "restore_failed", "INTEGER NOT NULL DEFAULT 0"),
    ("vm_snapshots", "config_digest", "TEXT NOT NULL DEFAULT ''"),
    ("vm_backups", "config_digest", "TEXT NOT NULL DEFAULT ''"),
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
# VM ごとの処理。vm_operations の主キーが VM ID なので、同じ VM で同時に 1 件だけ動く
SNAPSHOT_CREATE = "snapshot.create"
SNAPSHOT_DELETE = "snapshot.delete"
SNAPSHOT_ROLLBACK = "snapshot.rollback"
BACKUP_RUN = "backup.run"
BACKUP_RESTORE = "backup.restore"
BACKUP_DELETE = "backup.delete"
RESTORING = "restoring"
RESTORE_FAILED = "restore_failed"
GIB = 1024**3


@dataclass(frozen=True)
class Admin:
    id: int
    username: str
    password_hash: str = field(repr=False)
    totp_secret: str = field(repr=False)
    totp_last_step: int
    enabled: bool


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
        conn = sqlite3.connect(self.path, timeout=5)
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

    def set_tenant_backup_quota(self, name, backup_gb):
        return self._change("UPDATE tenants SET quota_backup_gb = ? WHERE name = ?", (backup_gb, name))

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

    def set_user_password(self, username, password_hash):
        """パスワードを変え、その利用者のセッションをすべて切る。"""
        conn = self._connect()
        try:
            with conn:
                changed = conn.execute(
                    "UPDATE users SET password_hash = ? WHERE username = ?", (password_hash, username),
                ).rowcount
                conn.execute(
                    "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = ?)", (username,),
                )
                return changed
        finally:
            conn.close()

    # 管理者用の一覧。内部の名前（ノード、UPID、VM の固有値）とパスワードのハッシュは返さない
    def tenant_overview(self):
        return [dict(row) for row in self._execute(
            "SELECT t.name, t.mode, t.vmid_min, t.vmid_max, t.quota_vms, t.quota_memory_mb, t.quota_disk_gb, "
            "t.quota_backup_gb, "
            "(SELECT count(*) FROM users u WHERE u.tenant_id = t.id) AS users, "
            "(SELECT count(*) FROM vm_ownership o WHERE o.tenant_id = t.id) AS vms "
            "FROM tenants t ORDER BY t.name"
        )]

    def user_overview(self):
        rows = self._execute(
            "SELECT u.username, t.name AS tenant, u.enabled, "
            "(SELECT group_concat(role, char(31)) FROM user_roles r WHERE r.user_id = u.id) AS roles, "
            "EXISTS (SELECT 1 FROM user_desktops d WHERE d.user_id = u.id) AS desktop "
            "FROM users u JOIN tenants t ON t.id = u.tenant_id ORDER BY t.name, u.username"
        )
        return [
            {
                "username": row["username"],
                "tenant": row["tenant"],
                "roles": sorted(row["roles"].split("\x1f")) if row["roles"] else [],
                "enabled": bool(row["enabled"]),
                "desktop": bool(row["desktop"]),
            }
            for row in rows
        ]

    def vm_overview(self):
        rows = self._execute(
            "SELECT o.vmid, t.name AS tenant, o.origin, "
            "EXISTS (SELECT 1 FROM vm_operations p WHERE p.vmid = o.vmid) OR o.state != 'ready' AS busy "
            "FROM vm_ownership o JOIN tenants t ON t.id = o.tenant_id ORDER BY o.vmid"
        )
        return [
            {"vmid": row["vmid"], "tenant": row["tenant"], "origin": row["origin"], "busy": bool(row["busy"])}
            for row in rows
        ]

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

    # 管理者。テナントの利用者とは別の表にし、利用者用の経路から参照しない
    def add_admin(self, username, password_hash, totp_secret):
        self._execute(
            "INSERT INTO admins (username, password_hash, totp_secret) VALUES (?, ?, ?)",
            (username, password_hash, totp_secret),
        )

    def _admin(self, where, value):
        rows = self._execute(f"SELECT * FROM admins WHERE {where} = ?", (value,))
        if not rows:
            return None
        row = rows[0]
        return Admin(
            id=row["id"], username=row["username"], password_hash=row["password_hash"],
            totp_secret=row["totp_secret"], totp_last_step=row["totp_last_step"], enabled=bool(row["enabled"]),
        )

    def admin_by_name(self, username):
        return self._admin("username", username)

    def admins(self):
        return [
            dict(row) for row in self._execute("SELECT username, enabled FROM admins ORDER BY username")
        ]

    def use_totp_step(self, admin_id, step):
        """使った区切りを記録する。同時のログインで同じコードが 2 回通らないよう、条件付きで更新する。"""
        return self._change(
            "UPDATE admins SET totp_last_step = ? WHERE id = ? AND totp_last_step < ?", (step, admin_id, step)
        ) == 1

    def _change_admin(self, username, sql, params):
        """管理者を変更し、その管理者のセッションをすべて切る。"""
        conn = self._connect()
        try:
            with conn:
                changed = conn.execute(sql, params).rowcount
                conn.execute(
                    "DELETE FROM admin_sessions WHERE admin_id = (SELECT id FROM admins WHERE username = ?)",
                    (username,),
                )
                return changed
        finally:
            conn.close()

    def set_admin_enabled(self, username, enabled):
        return self._change_admin(
            username, "UPDATE admins SET enabled = ? WHERE username = ?", (int(enabled), username)
        )

    def set_admin_password(self, username, password_hash):
        return self._change_admin(
            username, "UPDATE admins SET password_hash = ? WHERE username = ?", (password_hash, username)
        )

    def set_admin_totp(self, username, totp_secret):
        return self._change_admin(
            username,
            "UPDATE admins SET totp_secret = ?, totp_last_step = 0 WHERE username = ?",
            (totp_secret, username),
        )

    def delete_admin(self, username):
        return self._change("DELETE FROM admins WHERE username = ?", (username,))

    def add_admin_session(self, token_hash, admin_id, expires_at, now):
        self._execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
        self._execute(
            "INSERT INTO admin_sessions (token_hash, admin_id, expires_at, last_seen) VALUES (?, ?, ?, ?)",
            (token_hash, admin_id, expires_at, now),
        )

    def touch_admin_session(self, token_hash, now, idle_seconds):
        """有効なセッションなら最後の操作の時刻を更新し、管理者を返す。期限切れと放置は削除する。"""
        conn = self._connect()
        try:
            with conn:
                touched = conn.execute(
                    "UPDATE admin_sessions SET last_seen = ? WHERE token_hash = ? AND expires_at > ? AND last_seen > ?",
                    (now, token_hash, now, now - idle_seconds),
                ).rowcount
                if not touched:
                    conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))
                    return None
                row = conn.execute(
                    "SELECT admin_id FROM admin_sessions WHERE token_hash = ?", (token_hash,)
                ).fetchone()
        finally:
            conn.close()
        admin = self._admin("id", row["admin_id"])
        return admin if admin is not None and admin.enabled else None

    def delete_admin_session(self, token_hash):
        self._execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))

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

    def ready_vmids(self, tenant_id=None):
        """PVE にあるはずの VM の ID を返す。作成の途中の VM は除く。tenant_id がなければ全テナントを返す。"""
        where, params = ("", ()) if tenant_id is None else (" AND tenant_id = ?", (tenant_id,))
        rows = self._execute(f"SELECT vmid FROM vm_ownership WHERE state = ?{where} ORDER BY vmid", (READY, *params))
        return [row["vmid"] for row in rows]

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
            "UPDATE vm_ownership SET state = ?, node = ?, task_upid = NULL WHERE vmid = ? AND state = ? "
            "AND NOT EXISTS (SELECT 1 FROM vm_operations WHERE vmid = ?)",
            (DELETING, node, vmid, READY, vmid),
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

    # VM ごとの処理
    def _begin(self, work):
        """1 つの取引で確認して記録する。work は問題の理由か None を返す。"""
        conn = self._connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            problem = "failed"
            try:
                problem = work(conn)
                return problem
            finally:
                conn.execute("COMMIT" if problem is None else "ROLLBACK")
        finally:
            conn.close()

    @staticmethod
    def _claim(conn, vmid, op):
        """VM が使える状態で、他の処理が動いていなければ記録する。"""
        ready = conn.execute("SELECT 1 FROM vm_ownership WHERE vmid = ? AND state = ?", (vmid, READY)).fetchone()
        if not ready:
            return "not_found"
        if conn.execute("SELECT 1 FROM vm_operations WHERE vmid = ?", (vmid,)).fetchone():
            return "busy"
        conn.execute(
            "INSERT INTO vm_operations (vmid, op_id, kind, target_id, node, actor, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (vmid, op["op_id"], op["kind"], op["target_id"], op["node"], op["actor"], op["started_at"]),
        )
        return None

    @staticmethod
    def _new_operation(vmid, kind, target_id, node, actor):
        return {
            "vmid": vmid, "op_id": secrets.token_hex(8), "kind": kind, "target_id": target_id,
            "node": node, "actor": actor, "started_at": time.time(), "task_upid": None,
        }

    def begin_snapshot(self, vmid, vm_uuid, display_name, node, actor, limit, config_digest=""):
        """(問題の理由, 処理, スナップショットの行) を返す。"""
        snapshot_id = secrets.token_hex(8)
        op = self._new_operation(vmid, SNAPSHOT_CREATE, snapshot_id, node, actor)
        snapname = f"vp{snapshot_id}"

        def work(conn):
            problem = self._claim(conn, vmid, op)
            if problem:
                return problem
            used = conn.execute("SELECT count(*) AS n FROM vm_snapshots WHERE vmid = ?", (vmid,)).fetchone()["n"]
            if used >= limit:
                return "snapshot_limit"
            conn.execute(
                "INSERT INTO vm_snapshots (id, vmid, vm_uuid, snapname, display_name, created_at, state, config_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (snapshot_id, vmid, vm_uuid, snapname, display_name, op["started_at"], CREATING, config_digest),
            )
            return None

        return self._begin(work), op, snapname

    def begin_snapshot_change(self, vmid, vm_uuid, snapshot_id, kind, node, actor):
        """既存のスナップショットの削除、ロールバックを記録する。(問題の理由, 処理) を返す。"""
        op = self._new_operation(vmid, kind, snapshot_id, node, actor)

        def work(conn):
            problem = self._claim(conn, vmid, op)
            if problem:
                return problem
            changed = conn.execute(
                "UPDATE vm_snapshots SET state = ? WHERE id = ? AND vmid = ? AND vm_uuid = ? AND state = ?",
                (DELETING if kind == SNAPSHOT_DELETE else READY, snapshot_id, vmid, vm_uuid, READY),
            ).rowcount
            return None if changed else "not_found"

        return self._begin(work), op

    def begin_backup(self, vmid, tenant_id, vm_uuid, node, actor, limit, config_digest=""):
        """(問題の理由, 処理) を返す。サイズは完了後に分かるため、実行中の分は VM のディスク容量で予約する。"""
        backup_id = secrets.token_hex(8)
        op = self._new_operation(vmid, BACKUP_RUN, backup_id, node, actor)

        def work(conn):
            problem = self._claim(conn, vmid, op)
            if problem:
                return problem
            used = conn.execute("SELECT count(*) AS n FROM vm_backups WHERE vmid = ?", (vmid,)).fetchone()["n"]
            if used >= limit:
                return "backup_limit"
            capacity, total = self._backup_capacity(conn, tenant_id)
            reserved = conn.execute(
                "SELECT coalesce(sum(o.disk_gb), 0) AS gb FROM vm_backups b JOIN vm_ownership o ON o.vmid = b.vmid "
                "WHERE b.tenant_id = ? AND b.state = ?",
                (tenant_id, CREATING),
            ).fetchone()["gb"]
            if total + reserved * GIB >= capacity:
                return "backup_capacity"
            conn.execute(
                "INSERT INTO vm_backups (id, vmid, tenant_id, vm_uuid, created_at, state, config_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (backup_id, vmid, tenant_id, vm_uuid, op["started_at"], CREATING, config_digest),
            )
            return None

        return self._begin(work), op

    @staticmethod
    def _backup_capacity(conn, tenant_id):
        """(上限のバイト数, 使用量) を返す。上限の既定はテナントのディスク上限。"""
        tenant = conn.execute(
            "SELECT coalesce(quota_backup_gb, quota_disk_gb) AS gb FROM tenants WHERE id = ?", (tenant_id,)
        ).fetchone()
        used = conn.execute(
            "SELECT coalesce(sum(size_bytes), 0) AS total FROM vm_backups WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        return tenant["gb"] * GIB, used["total"]

    def backup_capacity(self, tenant_id):
        conn = self._connect()
        try:
            limit, used = self._backup_capacity(conn, tenant_id)
            return {"limit_bytes": limit, "used_bytes": used}
        finally:
            conn.close()

    def begin_backup_change(self, vmid, tenant_id, vm_uuid, backup_id, kind, node, actor):
        """既存のバックアップのリストア、削除を記録する。(問題の理由, 処理) を返す。"""
        op = self._new_operation(vmid, kind, backup_id, node, actor)

        def work(conn):
            problem = self._claim(conn, vmid, op)
            if problem:
                return problem
            changed = conn.execute(
                "UPDATE vm_backups SET state = ? WHERE id = ? AND vmid = ? AND tenant_id = ? AND vm_uuid = ? AND state = ?",
                (DELETING if kind == BACKUP_DELETE else READY, backup_id, vmid, tenant_id, vm_uuid, READY),
            ).rowcount
            return None if changed else "not_found"

        return self._begin(work), op

    def set_operation_task(self, op, upid):
        self._execute(
            "UPDATE vm_operations SET task_upid = ? WHERE vmid = ? AND op_id = ?", (upid, op["vmid"], op["op_id"])
        )

    def finish_operation(self, op, succeeded, backup=None):
        """結果を反映する。管理者が先に片付けていれば False を返す。backup は完成したボリューム。"""
        conn = self._connect()
        try:
            with conn:
                removed = conn.execute(
                    "DELETE FROM vm_operations WHERE vmid = ? AND op_id = ?", (op["vmid"], op["op_id"])
                ).rowcount
                if removed:
                    self._apply_result(conn, op, succeeded, backup)
                return bool(removed)
        finally:
            conn.close()

    @staticmethod
    def _apply_result(conn, op, succeeded, backup):
        target_id = op["target_id"]
        match op["kind"]:
            case "snapshot.create":
                if succeeded:
                    conn.execute("UPDATE vm_snapshots SET state = ? WHERE id = ?", (READY, target_id))
                else:
                    conn.execute("DELETE FROM vm_snapshots WHERE id = ?", (target_id,))
            case "snapshot.delete":
                if succeeded:
                    conn.execute("DELETE FROM vm_snapshots WHERE id = ?", (target_id,))
                else:
                    conn.execute("UPDATE vm_snapshots SET state = ? WHERE id = ?", (READY, target_id))
            case "backup.run":
                if succeeded:
                    conn.execute(
                        "UPDATE vm_backups SET state = ?, volid = ?, size_bytes = ?, created_at = ? WHERE id = ?",
                        (READY, backup["volid"], backup["size"], backup["ctime"], target_id),
                    )
                else:
                    conn.execute("DELETE FROM vm_backups WHERE id = ?", (target_id,))
            case "backup.delete":
                if succeeded:
                    conn.execute("DELETE FROM vm_backups WHERE id = ?", (target_id,))
                else:
                    conn.execute("UPDATE vm_backups SET state = ? WHERE id = ?", (READY, target_id))
            case "backup.restore":
                # リストアは VM のスナップショットを消す
                if succeeded:
                    conn.execute("DELETE FROM vm_snapshots WHERE vmid = ?", (op["vmid"],))

    def operation(self, vmid):
        rows = self._execute("SELECT * FROM vm_operations WHERE vmid = ?", (vmid,))
        return dict(rows[0]) if rows else None

    def restoring_vms(self, tenant_id):
        rows = self._execute(
            "SELECT p.vmid FROM vm_operations p JOIN vm_ownership o ON o.vmid = p.vmid "
            "WHERE o.tenant_id = ? AND p.kind = ?",
            (tenant_id, BACKUP_RESTORE),
        )
        return {row["vmid"] for row in rows}

    def unfinished_operations(self):
        rows = self._execute(
            "SELECT p.*, t.name AS tenant FROM vm_operations p "
            "JOIN vm_ownership o ON o.vmid = p.vmid JOIN tenants t ON t.id = o.tenant_id"
        )
        return [dict(row) for row in rows]

    def vm_uuid(self, vmid):
        rows = self._execute("SELECT vm_uuid FROM vm_ownership WHERE vmid = ?", (vmid,))
        return rows[0]["vm_uuid"] if rows else None

    def mark_restore_failed(self, vmid):
        self._execute("UPDATE vm_ownership SET restore_failed = 1 WHERE vmid = ?", (vmid,))

    def clear_restore_failed(self, vmid):
        return self._change("UPDATE vm_ownership SET restore_failed = 0 WHERE vmid = ? AND restore_failed = 1", (vmid,))

    def clear_operation(self, vmid):
        """結果が分からない処理を、管理者の確認のあとで片付ける。依頼は失敗として扱う。"""
        op = self.operation(vmid)
        return self.finish_operation(op, succeeded=False) if op else False

    # スナップショット
    def snapshots(self, vmid, vm_uuid):
        rows = self._execute(
            "SELECT * FROM vm_snapshots WHERE vmid = ? AND vm_uuid = ? ORDER BY created_at, id", (vmid, vm_uuid)
        )
        return [dict(row) for row in rows]

    def snapshot(self, vmid, vm_uuid, snapshot_id):
        rows = self._execute(
            "SELECT * FROM vm_snapshots WHERE id = ? AND vmid = ? AND vm_uuid = ?", (snapshot_id, vmid, vm_uuid)
        )
        return dict(rows[0]) if rows else None

    def forget_snapshots(self, snapshot_ids):
        for snapshot_id in snapshot_ids:
            self._execute("DELETE FROM vm_snapshots WHERE id = ? AND state = ?", (snapshot_id, READY))

    # バックアップ
    def backups(self, vmid, tenant_id, vm_uuid):
        rows = self._execute(
            "SELECT * FROM vm_backups WHERE vmid = ? AND tenant_id = ? AND vm_uuid = ? ORDER BY created_at, id",
            (vmid, tenant_id, vm_uuid),
        )
        return [dict(row) for row in rows]

    def backup(self, vmid, tenant_id, vm_uuid, backup_id):
        rows = self._execute(
            "SELECT * FROM vm_backups WHERE id = ? AND vmid = ? AND tenant_id = ? AND vm_uuid = ?",
            (backup_id, vmid, tenant_id, vm_uuid),
        )
        return dict(rows[0]) if rows else None

    def backups_of_vm(self, vmid):
        """VM の固有値を問わず、VM ID に残るバックアップを返す。管理者の片付けに使う。"""
        return [dict(row) for row in self._execute("SELECT * FROM vm_backups WHERE vmid = ?", (vmid,))]

    def delete_backup(self, backup_id):
        return self._change("DELETE FROM vm_backups WHERE id = ?", (backup_id,))

    def known_backup_volids(self, vmid):
        rows = self._execute("SELECT volid FROM vm_backups WHERE vmid = ? AND volid IS NOT NULL", (vmid,))
        return {row["volid"] for row in rows}

    # アフィニティ。VM ごとに 1 ルールまで（affinity_rule_vms の UNIQUE）
    def _rule_rows(self, where, value):
        rows = self._execute(
            "SELECT r.id, r.tenant_id, r.affinity, m.vmid FROM affinity_rules r "
            f"JOIN affinity_rule_vms m ON m.rule_id = r.id WHERE {where} = ? ORDER BY r.id, m.vmid",
            (value,),
        )
        rules = {}
        for row in rows:
            rule = rules.setdefault(
                row["id"], {"id": row["id"], "tenant_id": row["tenant_id"], "affinity": row["affinity"], "vmids": []},
            )
            rule["vmids"].append(row["vmid"])
        return list(rules.values())

    def rules(self, tenant_id):
        return self._rule_rows("r.tenant_id", tenant_id)

    def rule(self, tenant_id, rule_id):
        found = [rule for rule in self._rule_rows("r.id", rule_id) if rule["tenant_id"] == tenant_id]
        return found[0] if found else None

    def rule_of_vm(self, vmid):
        rows = self._execute("SELECT rule_id FROM affinity_rule_vms WHERE vmid = ?", (vmid,))
        if not rows:
            return None
        return self._rule_rows("r.id", rows[0]["rule_id"])[0]

    def save_rule(self, rule_id, tenant_id, affinity, vmids):
        """ルールを作成するか、内容を置き換える。"""
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO affinity_rules (id, tenant_id, affinity) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET affinity = excluded.affinity",
                    (rule_id, tenant_id, affinity),
                )
                conn.execute("DELETE FROM affinity_rule_vms WHERE rule_id = ?", (rule_id,))
                conn.executemany(
                    "INSERT INTO affinity_rule_vms (rule_id, vmid) VALUES (?, ?)", [(rule_id, vmid) for vmid in vmids],
                )
        finally:
            conn.close()

    def delete_rule(self, rule_id):
        return self._change("DELETE FROM affinity_rules WHERE id = ?", (rule_id,))

    def remove_vm_from_rule(self, vmid):
        return self._change("DELETE FROM affinity_rule_vms WHERE vmid = ?", (vmid,))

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
