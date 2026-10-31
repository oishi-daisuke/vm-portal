"""VNC コンソールの中継。VNC 認証をポータルが済ませ、チケットをブラウザへ渡さない。"""
import asyncio
import struct
import time
from dataclasses import dataclass

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives.ciphers import Cipher, modes

from . import auth

RFB_VERSION = b"RFB 003.008\n"
SECURITY_NONE = 1
SECURITY_VNC = 2
HANDSHAKE_SECONDS = 15
MAX_PENDING_GRANTS = 5
# QEMU は ServerInit に VM 名を入れる。ブラウザへは固定の名前を渡す
CONSOLE_NAME = b"Console"
MAX_SERVER_NAME = 64 * 1024


class RfbError(Exception):
    """VNC のハンドシェイクに失敗した。"""


def des_encrypt(key, data):
    # 3 つの鍵を同じにすると単一 DES と同じ結果になる
    encryptor = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def vnc_key(password):
    """VNC 認証の鍵は、パスワードの先頭8バイトを各バイトでビット反転したもの。"""
    raw = password.encode()[:8].ljust(8, b"\0")
    return bytes(int(f"{byte:08b}"[::-1], 2) for byte in raw)


def vnc_response(ticket, challenge):
    return des_encrypt(vnc_key(ticket), challenge)


class ByteStream:
    """メッセージ単位の送受信を、バイト単位の読み書きとして扱う。"""

    def __init__(self, receive, send):
        self._receive = receive
        self._send = send
        self._buffer = b""

    async def read(self, size):
        while len(self._buffer) < size:
            message = await self._receive()
            self._buffer += message.encode() if isinstance(message, str) else message
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    async def write(self, data):
        await self._send(data)

    def take_buffered(self):
        data, self._buffer = self._buffer, b""
        return data


async def authenticate_upstream(stream, ticket):
    """PVE に対して VNC 認証を行う。"""
    version = await stream.read(len(RFB_VERSION))
    if version != RFB_VERSION:
        raise RfbError("対応していない RFB のバージョンです")
    await stream.write(RFB_VERSION)
    count = (await stream.read(1))[0]
    if count == 0:
        raise RfbError("サーバーが接続を拒否しました")
    if SECURITY_VNC not in await stream.read(count):
        raise RfbError("VNC 認証に対応していません")
    await stream.write(bytes([SECURITY_VNC]))
    challenge = await stream.read(16)
    await stream.write(vnc_response(ticket, challenge))
    result = struct.unpack(">I", await stream.read(4))[0]
    if result != 0:
        raise RfbError("VNC 認証に失敗しました")


async def greet_browser(stream):
    """ブラウザには認証なしとして見せる。認証はポータルで済んでいる。"""
    await stream.write(RFB_VERSION)
    if await stream.read(len(RFB_VERSION)) != RFB_VERSION:
        raise RfbError("対応していない RFB のバージョンです")
    await stream.write(bytes([1, SECURITY_NONE]))
    if (await stream.read(1))[0] != SECURITY_NONE:
        raise RfbError("対応していないセキュリティタイプです")
    await stream.write(struct.pack(">I", 0))


async def forward_server_init(upstream, send_to_browser):
    """ServerInit の VM 名だけを置き換えて渡す。画面の大きさとピクセル形式はそのまま。"""
    screen = await upstream.read(20)
    name_length = struct.unpack(">I", await upstream.read(4))[0]
    if name_length > MAX_SERVER_NAME:
        raise RfbError("ServerInit の名前が長すぎます")
    await upstream.read(name_length)
    await send_to_browser(screen + struct.pack(">I", len(CONSOLE_NAME)) + CONSOLE_NAME)


@dataclass(frozen=True)
class ConsoleGrant:
    session_hash: str
    vmid: int
    expires_at: float


class ConsoleGrants:
    """短命で単回利用のコンソール接続権。接続時に検証し、必ず使い切る。"""

    def __init__(self, ttl_seconds):
        self._ttl = ttl_seconds
        self._grants = {}

    def issue(self, session_hash, vmid):
        now = time.time()
        self._grants = {key: grant for key, grant in self._grants.items() if grant.expires_at > now}
        if sum(grant.session_hash == session_hash for grant in self._grants.values()) >= MAX_PENDING_GRANTS:
            return None
        token = auth.new_token()
        self._grants[auth.token_hash(token)] = ConsoleGrant(session_hash, vmid, now + self._ttl)
        return token

    def redeem(self, token):
        grant = self._grants.pop(auth.token_hash(token), None)
        if grant is None or grant.expires_at <= time.time():
            return None
        return grant


async def relay(browser, upstream, before_browser, max_seconds, still_allowed, recheck_seconds):
    """双方向に中継する。上限時間の経過、切断、権限の喪失のいずれかで終わる。"""

    async def to_upstream():
        while True:
            await upstream.write(await browser.read_message())

    async def to_browser():
        await before_browser()
        while True:
            await browser.write(await upstream.read_message())

    async def watch():
        while True:
            await asyncio.sleep(recheck_seconds)
            if not still_allowed():
                return

    tasks = [asyncio.create_task(job()) for job in (to_upstream, to_browser, watch)]
    try:
        await asyncio.wait(tasks, timeout=max_seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class MessagePipe:
    """中継用の窓口。読み残しがあれば先に渡す。"""

    def __init__(self, stream, receive, send):
        self._stream = stream
        self._receive = receive
        self.write = send

    async def read_message(self):
        data = self._stream.take_buffered()
        if data:
            return data
        message = await self._receive()
        return message.encode() if isinstance(message, str) else message
