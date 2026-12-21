"""OneBot/QQ adapter over a real local WebSocket (stdlib asyncio server)."""

import asyncio
import base64
import hashlib
import json
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mist_isle.adapters.qq import QQAdapter  # noqa: E402


async def ws_server(handler):
    async def read_http(reader):
        data = b""
        while b"\r\n\r\n" not in data:
            data += await reader.read(4096)
        head, rest = data.split(b"\r\n\r\n", 1)
        headers = {}
        for line in head.split(b"\r\n")[1:]:
            k, v = line.split(b":", 1)
            headers[k.decode().strip().lower()] = v.decode().strip()
        return headers, rest

    async def accept(reader, writer):
        headers, rest = await read_http(reader)
        key = headers["sec-websocket-key"]
        accept_key = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_key}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        await handler(reader, writer, rest)

    return await asyncio.start_server(accept, "127.0.0.1", 0)


class Conn:
    def __init__(self, reader, writer, rest=b""):
        self.reader, self.writer, self.buf = reader, writer, bytearray(rest)

    async def read_frame(self):
        while len(self.buf) < 2:
            self.buf += await self.reader.read(4096)
        b0, b1 = self.buf[0], self.buf[1]
        n = b1 & 0x7F
        idx = 2
        if n == 126:
            while len(self.buf) < 4:
                self.buf += await self.reader.read(4096)
            n = struct.unpack(">H", bytes(self.buf[2:4]))[0]
            idx = 4
        elif n == 127:
            while len(self.buf) < 10:
                self.buf += await self.reader.read(4096)
            n = struct.unpack(">Q", bytes(self.buf[2:10]))[0]
            idx = 10
        mask = None
        if b1 & 0x80:
            while len(self.buf) < idx + 4:
                self.buf += await self.reader.read(4096)
            mask = bytes(self.buf[idx : idx + 4])
            idx += 4
        while len(self.buf) < idx + n:
            self.buf += await self.reader.read(4096)
        payload = bytes(self.buf[idx : idx + n])
        del self.buf[: idx + n]
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return b0 & 0x0F, payload

    async def recv_json(self):
        while True:
            op, payload = await self.read_frame()
            if op == 1:
                return json.loads(payload.decode())

    async def send_json(self, obj):
        # Server -> client frames are unmasked (RFC 6455 section 5.1).
        data = json.dumps(obj).encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(127)
            hdr += struct.pack(">Q", n)
        self.writer.write(bytes(hdr) + data)
        await self.writer.drain()


class QQTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.got = []
        self.sent = []
        self.headers = []

        async def handler(reader, writer, rest):
            c = Conn(reader, writer, rest)
            # capture auth header by peeking is hard here; verify via token echo instead
            await c.send_json(
                {"post_type": "meta_event", "meta_event_type": "lifecycle", "self_id": 999}
            )
            while True:
                try:
                    frame = await c.recv_json()
                except Exception:
                    break
                self.sent.append(frame)
                mid = 7000 + len(self.sent)
                await c.send_json(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"message_id": mid},
                        "echo": frame.get("echo"),
                    }
                )

        self.server = await ws_server(handler)
        port = self.server.sockets[0].getsockname()[1]
        self.cfg = {
            "ws_url": f"ws://127.0.0.1:{port}",
            "owner_qq": "111",
            "private_qq": ["222"],
            "groups_enabled": True,
            "group_ids": ["333"],
            "autonomous_group_ids": ["444"],
        }
        self.adapter = QQAdapter(self.cfg, self.got.append, "111")
        await self.adapter.start()
        await asyncio.sleep(0.2)

    async def asyncTearDown(self):
        await self.adapter.stop()
        self.server.close()

    async def test_send_confirms_with_message_id(self):
        mid = await self.adapter.send_text("direct", "111", "你好")
        self.assertEqual(mid, "7001")
        self.assertEqual(self.sent[0]["action"], "send_private_msg")
        self.assertEqual(self.sent[0]["params"]["user_id"], 111)

    async def test_send_group_with_at(self):
        await self.adapter.send_text("group", "444", "嗨", at_user="555")
        msg = self.sent[0]["params"]["message"]
        self.assertEqual(msg[0], {"type": "at", "data": {"qq": "555"}})
        self.assertEqual(self.sent[0]["action"], "send_group_msg")

    def test_access_rules(self):
        a = self.adapter
        self.assertIsNone(a._private_role("999"))
        self.assertEqual(a._private_role("111"), "owner")
        self.assertEqual(a._private_role("222"), "chat")
        self.assertEqual(a._group_mode("333"), "ordinary")
        self.assertEqual(a._group_mode("444"), "free")
        self.assertIsNone(a._group_mode("555"))

    async def test_image_base64(self):
        path = os.path.join(os.path.dirname(__file__), "..", "mist_isle", "__init__.py")
        await self.adapter.send_image("direct", "111", path)
        data = self.sent[0]["params"]["message"][0]["data"]["file"]
        self.assertTrue(data.startswith("base64://"))


if __name__ == "__main__":
    unittest.main()
