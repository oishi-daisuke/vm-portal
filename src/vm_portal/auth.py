"""パスワードとセッショントークンの処理。"""
import base64
import hashlib
import hmac
import ipaddress
import secrets
import threading
import time

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 128 * SCRYPT_N * SCRYPT_R * 2


def _scrypt(password, salt, n, r, p):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32
    )


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    encode = lambda value: base64.b64encode(value).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${encode(salt)}${encode(digest)}"


def verify_password(password, encoded):
    scheme, n, r, p, salt, digest = encoded.split("$")
    if scheme != "scrypt":
        return False
    actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
    return hmac.compare_digest(actual, base64.b64decode(digest))


# 存在しない利用者でも同じ計算をする。
DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


MAX_FAILED_LOGINS = 5
LOCK_SECONDS = 300
ATTEMPTS_PER_IP = 30
IP_WINDOW_SECONDS = 60
MAX_CONCURRENT_LOGINS = 8

ADMIT = "admit"
LOCKED = "locked"
LIMITED = "limited"


def login_source(ip):
    """ログインの制限の単位を返す。IPv6 は 1 回線に /64 が割り当てられ、その中でアドレスを自由に変えられる。"""
    if ip is None or ipaddress.ip_address(ip).version == 4:
        return ip
    return str(ipaddress.ip_network((ip, 64), strict=False))


class LoginGuard:
    """ログイン試行の制限。イベントループの中で確認と記録を一度に行うため、同時の試行でも超過しない。

    ロックは送信元と利用者名の組に対して行う。第三者は別の送信元の利用者をロックできず、
    分散した推測は送信元ごとの制限と監査ログで抑える。存在しない利用者名も同じように扱う。
    プロキシの配下では PORTAL_TRUSTED_PROXIES の設定が前提になる。設定がないと、全員が同じ送信元になる。
    """

    def __init__(self):
        self._failures = {}
        self._attempts = {}
        self._running = 0
        self._last_prune = 0.0

    def _prune(self, now):
        if now - self._last_prune < IP_WINDOW_SECONDS:
            return
        self._last_prune = now
        self._failures = {
            key: kept for key, times in self._failures.items()
            if (kept := [t for t in times if now - t < LOCK_SECONDS])
        }
        self._attempts = {
            key: kept for key, times in self._attempts.items()
            if (kept := [t for t in times if now - t < IP_WINDOW_SECONDS])
        }

    def admit(self, username, ip):
        now = time.time()
        self._prune(now)
        attempts = [t for t in self._attempts.get(ip, []) if now - t < IP_WINDOW_SECONDS]
        if len(attempts) >= ATTEMPTS_PER_IP or self._running >= MAX_CONCURRENT_LOGINS:
            return LIMITED
        attempts.append(now)
        self._attempts[ip] = attempts
        failures = [t for t in self._failures.get((username, ip), []) if now - t < LOCK_SECONDS]
        if len(failures) >= MAX_FAILED_LOGINS:
            return LOCKED
        # パスワードの検証の前に失敗として数え、同時の試行で上限を超えないようにする
        failures.append(now)
        self._failures[(username, ip)] = failures
        self._running += 1
        return ADMIT

    def finished(self):
        self._running -= 1

    def succeeded(self, username, ip):
        self._failures.pop((username, ip), None)
        # 成功は送信元の回数に数えない。同じ NAT の利用者が巻き込まれないようにする
        if self._attempts.get(ip):
            self._attempts[ip].pop()


MUTATIONS_PER_MINUTE = 60
READS_PER_MINUTE = 600
RECORDED_DENIALS_PER_MINUTE = 60


class ActionLimiter:
    """利用者ごとの変更操作の上限。1 利用者が PVE と監査ログへ与える負荷を抑える。"""

    def __init__(self, limit=MUTATIONS_PER_MINUTE):
        self._limit = limit
        self._times = {}
        self._lock = threading.Lock()

    def allow(self, user_id):
        now = time.time()
        with self._lock:
            times = [t for t in self._times.get(user_id, []) if now - t < 60]
            allowed = len(times) < self._limit
            if allowed:
                times.append(now)
            self._times[user_id] = times
            return allowed
