"""管理者の二要素認証に使う TOTP（RFC 6238、HMAC-SHA1、6 桁、30 秒）。依存関係を増やさないよう標準ライブラリで実装する。"""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from urllib.parse import quote

STEP_SECONDS = 30
DIGITS = 6
# 端末の時計のずれを前後 1 つ分だけ許す
WINDOW = 1
SECRET_BYTES = 20
CODE = re.compile(r"[0-9]{6}")


def new_secret():
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode()


def current_step(now=None):
    return int((time.time() if now is None else now) // STEP_SECONDS)


def code_at(secret, step):
    """RFC 4226 の HOTP。step は RFC 6238 の時間の区切りの番号。"""
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 10**DIGITS:0{DIGITS}d}"


def matching_step(secret, code, last_step, now=None):
    """一致した区切りの番号を返す。一致しないか、前回使った区切り以前なら None を返す。

    使った区切りより後だけを受け付け、盗み見た同じコードを再び使えないようにする。
    すべての候補を比べ、一致の位置で処理時間が変わらないようにする。
    """
    if not CODE.fullmatch(code or ""):
        return None
    step = current_step(now)
    found = None
    for candidate in range(step - WINDOW, step + WINDOW + 1):
        if hmac.compare_digest(code_at(secret, candidate), code) and candidate > last_step:
            found = candidate if found is None else found
    return found


def provisioning_uri(secret, account, issuer="vm-portal"):
    """認証アプリに登録する otpauth URI。CLI でだけ表示する。"""
    label = quote(f"{issuer}:{account}", safe=":")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
