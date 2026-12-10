import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


RELAY = Path(__file__).with_name("bridge_mcp_relay.py")
REMOTE = """
import json
import os
import sys
from pathlib import Path

assert sys.stdin.readline().strip() == "CAGE-ORIGIN fixture-origin"
assert "CAGE_BRIDGE_ORIGIN" not in os.environ
trace_path = Path(sys.argv[1])
was_connected = bool(trace_path.stat().st_size)
with trace_path.open("a") as trace:
    initialized = False
    for frame in sys.stdin:
        request = json.loads(frame)
        method = request["method"]
        args = request.get("params", {})
        trace.write(method + " " + args.get("name", "") + "\\n")
        trace.flush()
        if method == "initialize":
            if not was_connected and os.environ.get("FIXTURE_DROP_FIRST_HANDSHAKE") == "1":
                break
            result = {"protocolVersion": "2025-11-25"}
        elif method == "notifications/initialized":
            initialized = True
            continue
        elif args.get("name") == "write":
            break
        else:
            assert initialized
            result = {"ok": True}
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


class BridgeMCPRelayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with tempfile.NamedTemporaryFile(prefix="cage-relay-trace-", delete=False) as trace:
            self.trace = Path(trace.name)
        self.addCleanup(self.trace.unlink, missing_ok=True)

    async def start_relay(self, **env):
        self.relay = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-u", str(RELAY), sys.executable, "-I", "-u", "-c",
            REMOTE, str(self.trace),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            env=dict(os.environ, CAGE_BRIDGE_ORIGIN="fixture-origin", **env),
        )

    async def asyncTearDown(self):
        if not hasattr(self, "relay"):
            return
        self.relay.stdin.close()
        try:
            await asyncio.wait_for(self.relay.wait(), 3)
        finally:
            if self.relay.returncode is None:
                self.relay.kill()
                await self.relay.wait()
        self.assertEqual(self.relay.returncode, 0)

    async def send(self, method, msg_id=None, **params):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if msg_id is not None:
            message["id"] = msg_id
        self.relay.stdin.write(json.dumps(message).encode() + b"\n")
        await self.relay.stdin.drain()

    async def receive(self, msg_id):
        frame = await asyncio.wait_for(self.relay.stdout.readline(), 3)
        reply = json.loads(frame)
        self.assertEqual(reply["id"], msg_id)
        return reply

    async def test_disconnect_signals_uncertain_write_then_next_call_reconnects(self):
        await self.start_relay()
        await self.send("initialize", 1, protocolVersion="2025-11-25")
        self.assertEqual((await self.receive(1))["result"]["protocolVersion"], "2025-11-25")
        await self.send("notifications/initialized")
        await self.send("tools/call", 2, name="write")
        self.assertEqual((await self.receive(2))["error"]["code"], -32052)

        await self.send("tools/call", 3, name="read")
        self.assertEqual((await self.receive(3))["result"], {"ok": True})
        self.assertEqual(self.trace.read_text().splitlines(), [
            "initialize ", "notifications/initialized ", "tools/call write",
            "initialize ", "notifications/initialized ", "tools/call read",
        ])

    async def test_initial_ssh_failure_reports_error_and_can_initialize_again(self):
        await self.start_relay(FIXTURE_DROP_FIRST_HANDSHAKE="1")
        await self.send("initialize", 1, protocolVersion="2025-11-25")
        self.assertEqual((await self.receive(1))["error"]["code"], -32051)
        await self.send("initialize", 2, protocolVersion="2025-11-25")
        self.assertEqual((await self.receive(2))["result"]["protocolVersion"], "2025-11-25")
        await self.send("notifications/initialized")
        await self.send("tools/call", 3, name="read")
        self.assertEqual((await self.receive(3))["result"], {"ok": True})


if __name__ == "__main__":
    unittest.main()
