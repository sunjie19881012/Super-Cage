"""Keep Claude's MCP session open while replacing a disconnected SSH transport."""

import asyncio
import json
import os
import sys
from contextlib import suppress


FRAME_LIMIT = 4 * 1024 * 1024
HANDSHAKE_TIMEOUT = 10


def encode(message):
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def requests(message):
    return message if isinstance(message, list) else [message]


def request_id(message):
    value = message.get("id") if isinstance(message, dict) else None
    return value if type(value) in (int, str) else None


def output(message):
    sys.stdout.buffer.write(encode(message))
    sys.stdout.buffer.flush()


def unavailable(message, sent):
    errors = [
        {"jsonrpc": "2.0", "id": request_id(request), "error": {
            "code": -32052 if sent else -32051,
            "message": ("指挥中心连接中断，操作可能已提交。写操作请先核对回执。"
                        if sent else "指挥中心连接暂不可用，本次请求未发送。"),
        }}
        for request in requests(message) if request_id(request) is not None
    ]
    if errors:
        output(errors if isinstance(message, list) else errors[0])


class Peer:
    def __init__(self, process):
        self.process = process
        self.pending = {}

    async def send(self, frame):
        self.process.stdin.write(frame)
        await asyncio.wait_for(self.process.stdin.drain(), HANDSHAKE_TIMEOUT)

    async def close(self):
        self.process.stdin.close()
        if self.process.returncode is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 2)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()


class Relay:
    def __init__(self, command, origin):
        self.command = command
        self.origin = origin
        self.peer = None
        self.initialize = None
        self.protocol = None
        self.initialized = None
        self.readers = set()

    async def connect(self, first_initialize=None):
        process = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=FRAME_LIMIT,
        )
        peer = Peer(process)
        try:
            await peer.send(f"CAGE-ORIGIN {self.origin}\n".encode())
            initialize = self.initialize if self.initialize is not None else first_initialize
            if initialize is not None:
                await peer.send(encode(initialize))
                frame = await asyncio.wait_for(process.stdout.readline(), HANDSHAKE_TIMEOUT)
                if not frame:
                    raise EOFError("SSH closed before the initialize reply")
                reply = json.loads(frame)
                result = reply.get("result") if isinstance(reply, dict) else None
                protocol = result.get("protocolVersion") if isinstance(result, dict) else None
                if (request_id(reply) != request_id(initialize) or not isinstance(protocol, str)
                        or self.protocol is not None and protocol != self.protocol):
                    raise ValueError("native bridge negotiation failed")
                if self.initialized is not None:
                    await peer.send(encode(self.initialized))
                if first_initialize is not None:
                    self.initialize, self.protocol = initialize, protocol
                    output(reply)
        except (OSError, asyncio.TimeoutError, EOFError, ValueError) as error:
            print(f"native-bridge SSH handshake failed ({type(error).__name__})", file=sys.stderr)
            await peer.close()
            return None
        self.peer = peer
        reader = asyncio.create_task(self.receive(peer))
        self.readers.add(reader)
        reader.add_done_callback(self.readers.discard)
        return peer

    def disconnect(self, peer):
        if self.peer is peer:
            self.peer = None
        # A batch has one reply frame. Emit only one error frame for it.
        pending = {id(message): message for message in peer.pending.values()}
        peer.pending.clear()
        for message in pending.values():
            unavailable(message, sent=True)

    async def receive(self, peer):
        try:
            while frame := await peer.process.stdout.readline():
                message = json.loads(frame)
                if self.peer is not peer:
                    return
                lost_initialization = False
                for response in requests(message):
                    pending = peer.pending.pop(request_id(response), None)
                    error = response.get("error") if isinstance(response, dict) else None
                    if pending is not None and isinstance(error, dict) and error.get("code") == -32002:
                        lost_initialization = True
                output(message)
                if lost_initialization:
                    return
        except (OSError, ValueError):
            pass
        finally:
            self.disconnect(peer)
            await peer.close()

    async def forward(self, message):
        if not isinstance(message, (dict, list)):
            output({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}})
            return

        if self.initialize is not None and isinstance(message, dict) and message.get("method") == "notifications/initialized":
            self.initialized = message
        ids = [request_id(request) for request in requests(message)]
        ids = [value for value in ids if value is not None]
        first_initialize = message if isinstance(message, dict) and message.get("method") == "initialize" else None
        if first_initialize is None and self.initialized is None:
            unavailable(message, sent=False)
            return
        peer = self.peer
        if peer is None:
            if not ids:
                return
            if self.initialize is None and first_initialize is None:
                unavailable(message, sent=False)
                return
            # Negotiation can be retried safely. Never retry a forwarded tool call.
            for _ in range(2 if first_initialize is not None else 1):
                try:
                    peer = await self.connect(first_initialize)
                except OSError as error:
                    print(f"native-bridge SSH could not start ({type(error).__name__})", file=sys.stderr)
                if peer is not None:
                    break
            if peer is None:
                unavailable(message, sent=False)
                return
            if first_initialize is not None:
                return

        peer.pending.update(dict.fromkeys(ids, message))
        try:
            await peer.send(encode(message))
        except (OSError, asyncio.TimeoutError):
            # Once written to the pipe, delivery is uncertain. Never replay the frame.
            self.disconnect(peer)
            await peer.close()

    async def run(self):
        stream = asyncio.StreamReader(limit=FRAME_LIMIT)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stream), sys.stdin.buffer,
        )
        try:
            while frame := await stream.readline():
                try:
                    message = json.loads(frame)
                except ValueError:
                    output({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                await self.forward(message)
        finally:
            transport.close()
            if self.peer is not None:
                self.peer.pending.clear()
                await self.peer.close()
            await asyncio.gather(*self.readers)


if __name__ == "__main__":
    origin = os.environ.pop("CAGE_BRIDGE_ORIGIN", "")
    if not origin or any(character.isspace() for character in origin) or len(sys.argv) < 2:
        sys.exit(1)
    asyncio.run(Relay(sys.argv[1:], origin).run())
