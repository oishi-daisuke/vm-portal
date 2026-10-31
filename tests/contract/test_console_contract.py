"""実 PVE へのコンソール接続を確認する。画面のデータが届くところまでを検証する。"""
import asyncio
import struct

import pytest

from vm_portal.console import ByteStream, RfbError, authenticate_upstream

pytestmark = pytest.mark.contract


async def _first_frame(stream):
    await stream.write(b"\x01")  # ClientInit（共有）
    width, height = struct.unpack(">HH", await stream.read(4))
    await stream.read(16)  # ピクセル形式
    name_length = struct.unpack(">I", await stream.read(4))[0]
    await stream.read(name_length)
    await stream.write(b"\x02\0" + struct.pack(">Hi", 1, 0))  # SetEncodings: Raw
    await stream.write(b"\x03\0" + struct.pack(">HHHH", 0, 0, width, height))
    while (await stream.read(1))[0] != 0:  # FramebufferUpdate を待つ
        pass
    await stream.read(1)
    return width, height, struct.unpack(">H", await stream.read(2))[0]


def test_console_auth_and_frame(pve_factory, test_vm):
    async def inner():
        pve = pve_factory()
        try:
            ticket, upstream = await pve.open_console(test_vm)
            stream = ByteStream(upstream.recv, upstream.send)
            await asyncio.wait_for(authenticate_upstream(stream, ticket), 15)
            width, height, rectangles = await asyncio.wait_for(_first_frame(stream), 15)
            await upstream.close()
            assert width > 0 and height > 0 and rectangles > 0
        finally:
            await pve.aclose()
    asyncio.run(inner())


def test_wrong_ticket_is_rejected_by_pve(pve_factory, test_vm):
    async def inner():
        pve = pve_factory()
        try:
            _ticket, upstream = await pve.open_console(test_vm)
            stream = ByteStream(upstream.recv, upstream.send)
            with pytest.raises(RfbError):
                await asyncio.wait_for(authenticate_upstream(stream, "wrong-ticket"), 15)
            await upstream.close()
        finally:
            await pve.aclose()
    asyncio.run(inner())
