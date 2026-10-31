"""テナント、利用者、所有権、セッション、監査ログの保存先（SQLite）。"""
import sqlite3
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  tenant_id INTEGER NOT NULL REFERENCES tenants(id),
  enabled INTEGER NOT NULL DEFAULT 1,
  failed_logins INTEGER NOT NULL DEFAULT 0,
  locked_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_roles (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  PRIMARY KEY (user_id, role)
);
CREATE TABLE IF NOT EXISTS vm_ownership (
  vmid INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenants(id)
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

MAX_FAILED_LOGINS = 5
LOCK_SECONDS = 300


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str
    tenant_id: int
    tenant: str
    enabled: bool
    locked_until: float
    roles: frozenset[str]


class Database:
    def __init__(self, path):
        self.path = path
        with self._connect() as conn:
            conn.executescript(SCHEMA)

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

    # テナントと利用者
    def add_tenant(self, name):
        self._execute("INSERT INTO tenants (name) VALUES (?)", (name,))

    def tenant_id(self, name):
        rows = self._execute("SELECT id FROM tenants WHERE name = ?", (name,))
        return rows[0]["id"] if rows else None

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

    def delete_user(self, username):
        self._execute("DELETE FROM users WHERE username = ?", (username,))

    def delete_tenant(self, name):
        self._execute("DELETE FROM tenants WHERE name = ?", (name,))

    def set_user_enabled(self, username, enabled):
        self._execute("UPDATE users SET enabled = ? WHERE username = ?", (int(enabled), username))
        if not enabled:
            self._execute(
                "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = ?)",
                (username,),
            )

    def _user(self, where, value):
        rows = self._execute(
            "SELECT u.*, t.name AS tenant FROM users u JOIN tenants t ON t.id = u.tenant_id "
            f"WHERE {where} = ?",
            (value,),
        )
        if not rows:
            return None
        row = rows[0]
        roles = self._execute("SELECT role FROM user_roles WHERE user_id = ?", (row["id"],))
        return User(
            id=row["id"],
            username=row["username"],
            password_hash=row["password_hash"],
            tenant_id=row["tenant_id"],
            tenant=row["tenant"],
            enabled=bool(row["enabled"]),
            locked_until=row["locked_until"],
            roles=frozenset(r["role"] for r in roles),
        )

    def user_by_name(self, username):
        return self._user("u.username", username)

    def record_login_failure(self, user_id):
        self._execute(
            "UPDATE users SET failed_logins = failed_logins + 1 WHERE id = ?", (user_id,)
        )
        self._execute(
            "UPDATE users SET locked_until = ?, failed_logins = 0 "
            "WHERE id = ? AND failed_logins >= ?",
            (time.time() + LOCK_SECONDS, user_id, MAX_FAILED_LOGINS),
        )

    def record_login_success(self, user_id):
        self._execute(
            "UPDATE users SET failed_logins = 0, locked_until = 0 WHERE id = ?", (user_id,)
        )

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
    def assign_vm(self, vmid, tenant_id):
        self._execute("INSERT INTO vm_ownership (vmid, tenant_id) VALUES (?, ?)", (vmid, tenant_id))

    def unassign_vm(self, vmid):
        self._execute("DELETE FROM vm_ownership WHERE vmid = ?", (vmid,))

    def owned_vmids(self, tenant_id):
        rows = self._execute("SELECT vmid FROM vm_ownership WHERE tenant_id = ?", (tenant_id,))
        return {row["vmid"] for row in rows}

    def owns_vm(self, tenant_id, vmid):
        rows = self._execute(
            "SELECT 1 FROM vm_ownership WHERE tenant_id = ? AND vmid = ?", (tenant_id, vmid)
        )
        return bool(rows)

    # 監査ログ
    def audit(self, actor, action, result, tenant=None, target=None, source_ip=None):
        self._execute(
            "INSERT INTO audit_log (at, actor, tenant, action, target, result, source_ip) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), actor, tenant, action, target, result, source_ip),
        )

    def audit_entries(self):
        return [dict(row) for row in self._execute("SELECT * FROM audit_log ORDER BY id")]
