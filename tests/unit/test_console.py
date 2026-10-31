import asyncio
import time

import pytest

from tests.fakes import CHALLENGE, TICKET, FakeVncServer
from vm_portal.console import (
    RFB_VERSION,
    ByteStream,
    ConsoleGrants,
    RfbError,
    authenticate_upstream,
    des_encrypt,
    greet_browser,
    vnc_key,
    vnc_response,
)


def test_des_matches_published_test_vector():
    # FIPS 81 の例題: 鍵 0123456789ABCDEF、平文 "Now is t"
    assert des_encrypt(bytes.fromhex("0123456789ABCDEF"), b"Now is t").hex() == "3fa40e8a984d4815"


def test_vnc_key_reverses_bits_and_uses_first_eight_bytes():
    assert vnc_key("a")[0] == 0x86
    assert vnc_key("a")[1:] == bytes(7)
    assert vnc_key("12345678-ignored") == vnc_key("12345678")


def test_vnc_response_encrypts_each_block():
    assert len(vnc_response(TICKET, CHALLENGE)) == 16


def scripted(incoming):
    """送受信を記録するだけの相手。"""
    sent = []
    queue = list(incoming)

    async def receive():
        return queue.pop(0)

    async def send(data):
        sent.append(data)
    return ByteStream(receive, send), sent


def test_byte_stream_joins_and_splits_messages():
    stream, _ = scripted([b"ab", b"cde"])

    async def run():
        assert await stream.read(3) == b"abc"
        assert stream.take_buffered() == b"de"
        assert stream.take_buffered() == b""
    asyncio.run(run())


def test_authenticate_upstream_succeeds():
    async def run():
        server = FakeVncServer(TICKET)
        await authenticate_upstream(ByteStream(server.recv, server.send), TICKET)
        assert server.auth_ok is True
    asyncio.run(run())


def test_authenticate_upstream_rejects_failed_auth():
    async def run():
        server = FakeVncServer(TICKET)
        with pytest.raises(RfbError):
            await authenticate_upstream(ByteStream(server.recv, server.send), "wrong-ticket")
    asyncio.run(run())


@pytest.mark.parametrize("incoming", [
    [b"RFB 003.003\n"],
    [RFB_VERSION, b"\x00"],
    [RFB_VERSION, b"\x01\x01"],
])
def test_authenticate_upstream_rejects_unexpected_server(incoming):
    async def run():
        stream, _ = scripted(incoming)
        with pytest.raises(RfbError):
            await authenticate_upstream(stream, TICKET)
    asyncio.run(run())


def test_greet_browser_offers_only_none():
    async def run():
        stream, sent = scripted([RFB_VERSION, b"\x01"])
        await greet_browser(stream)
        assert sent == [RFB_VERSION, bytes([1, 1]), bytes(4)]
    asyncio.run(run())


@pytest.mark.parametrize("incoming", [[b"RFB 003.003\n"], [RFB_VERSION, b"\x02"]])
def test_greet_browser_rejects_other_clients(incoming):
    async def run():
        stream, _ = scripted(incoming)
        with pytest.raises(RfbError):
            await greet_browser(stream)
    asyncio.run(run())


def test_grant_is_single_use():
    grants = ConsoleGrants(30)
    token = grants.issue("session", 9001)
    assert grants.redeem(token).vmid == 9001
    assert grants.redeem(token) is None
    assert grants.redeem("unknown") is None


def test_grant_expires(monkeypatch):
    grants = ConsoleGrants(30)
    token = grants.issue("session", 9001)
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + 31)
    assert grants.redeem(token) is None
