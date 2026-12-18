import asyncio
import importlib.util
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from ciai_controller_sdk.communication import (
    CommunicationProviderRegistry as Registry,
    ConnectionManager,
    effective_max_concurrency,
)
from ciai_controller_sdk.file_workflow import FileWorkflow


class Session:
    def __init__(self, config):
        self.config = config
        self.is_connected = False
        self.opens = 0

    async def connect(self):
        self.opens += 1
        self.is_connected = not self.config.get("settings", {}).get("fail")
        return self.is_connected

    async def disconnect(self):
        self.is_connected = False


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Registry.register("test-session", Session, replace=True)

    async def test_validation_before_open(self):
        for config, error in [
            ({"type": "unknown"}, "type"),
            ({"type": "serial", "serialPort": "COM2", "flowControl": "invalid"}, "flowControl"),
            ({"type": "tcp", "host": "localhost", "port": 70000}, "port"),
            ({"type": "http", "baseUrl": "ftp://localhost"}, "baseUrl"),
            ({"type": "process", "executable": sys.executable, "architecture": "bad"}, "architecture"),
            ({"type": "test-session", "retryBackoff": 0}, "retryBackoff"),
        ]:
            with self.assertRaisesRegex(ValueError, error):
                Registry.validate(config)
        with self.assertRaises(ValueError):
            Registry.register("TEST-session", Session)
        for protocol in ["tcp", "serial", "modbus-rtu", "modbus-tcp", "modbus"]:
            self.assertEqual(1, effective_max_concurrency({"type": protocol, "maxConcurrency": 9}))

    async def test_dll_and_optional_and_lazy(self):
        dll = ConnectionManager({"communicationType": "DLL"})
        await dll.initialize()
        self.assertIsNone(dll.get())
        self.assertTrue(dll.is_connected)
        await dll.close()
        service = {"type": "test-session"}
        mgr = ConnectionManager({"connections": {
            "optional": dict(service, required=False, settings={"fail": True}),
            "primary": dict(service, default=True),
            "lazy": dict(service, connectOnStart=False),
        }})
        self.addAsyncCleanup(mgr.close)
        await mgr.initialize()
        self.assertIs(mgr.get(), mgr.get("PRIMARY"))
        self.assertTrue(mgr.is_connected)
        self.assertFalse(mgr.get("optional").is_connected)
        with self.assertRaises(ConnectionError):
            await mgr.execute_connected_read("lazy", lambda c: c.opens)
        self.assertEqual(mgr.get("lazy").opens, 0)
        self.assertEqual(await mgr.execute("lazy", lambda c: c.opens), 1)
        with self.assertRaises(KeyError):
            mgr.get("missing")

    async def test_required_failure_rolls_back(self):
        mgr = ConnectionManager({"connections": {
            "primary": {"type": "test-session"},
            "bad": {"type": "test-session", "settings": {"fail": True}},
        }})
        first = mgr.get()
        with self.assertRaises(ConnectionError):
            await mgr.initialize()
        self.assertEqual(1, first.opens)
        self.assertFalse(first.is_connected)
        self.assertFalse(mgr.is_connected)

    async def test_group_wait_timeout_does_not_create_permits(self):
        config = dict(type="test-session", maxConcurrency=2, resourceGroup="shared",
                      resourceWaitTimeoutMs=60)
        mgr = ConnectionManager({"connections": {"a": config, "b": dict(config, resourceGroup="SHARED")}})
        self.addAsyncCleanup(mgr.close)
        await mgr.initialize()
        release = asyncio.Event()
        started = asyncio.Queue()

        async def run(conn):
            started.put_nowait(conn)
            await release.wait()

        tasks = [asyncio.create_task(mgr.execute("a", run)) for _ in range(2)]
        try:
            for _ in tasks:
                await asyncio.wait_for(started.get(), 1)
            for _ in range(2):
                with self.assertRaises(asyncio.TimeoutError):
                    await mgr.execute("b", lambda c: True)
        finally:
            release.set()
            await asyncio.gather(*tasks)
        self.assertTrue(await mgr.execute("b", lambda c: True))

    async def test_cancelled_worker_keeps_gate_until_vendor_call_returns(self):
        mgr = ConnectionManager({"connections": {"a": dict(type="test-session",
                                                            resourceWaitTimeoutMs=60)}})
        self.addAsyncCleanup(mgr.close)
        await mgr.initialize()
        entered = asyncio.Event()
        finished = threading.Event()
        loop = asyncio.get_running_loop()

        def blocking(session):
            loop.call_soon_threadsafe(entered.set)
            finished.wait(2)

        task = asyncio.create_task(mgr.execute(None, blocking))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await mgr.execute(None, lambda _: True)
        finally:
            finished.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await mgr.execute(None, lambda _: True))

    async def test_invoke_accepts_sync_async_and_awaitable_results(self):
        from ciai_controller_sdk.invoke import invoke
        self.assertEqual(42, await invoke(lambda a, b: a * b, 6, 7))
        self.assertEqual(23, await invoke(asyncio.sleep, 0, 23))
        self.assertEqual(11, await invoke(lambda: asyncio.sleep(0, 11)))

    async def test_explicit_retry_only_and_no_replay_for_connected_read(self):
        mgr = ConnectionManager({"connections": {"a": dict(type="test-session", retryCount=1, retryDelayMs=0)}})
        self.addAsyncCleanup(mgr.close)
        await mgr.initialize()

        def flaky(session):
            if session.opens == 1:
                raise OSError("closed")
            return session.opens

        with self.assertRaises(OSError):
            await mgr.execute_connected_read(None, flaky)
        with self.assertRaises(OSError):
            await mgr.execute(None, flaky)
        self.assertEqual(2, await mgr.execute(None, flaky, idempotent=True))

    async def test_close_during_backoff_never_reopens_connection(self):
        mgr = ConnectionManager({"connections": {"a": dict(type="test-session", retryCount=1,
                                                            retryDelayMs=100)}})
        await mgr.initialize()
        entered = asyncio.Event()

        async def query(session):
            entered.set()
            raise OSError("closed")

        request = asyncio.create_task(mgr.execute(None, query, idempotent=True))
        await asyncio.wait_for(entered.wait(), 1)
        await mgr.close()
        with self.assertRaises(ConnectionError):
            await request
        self.assertEqual(1, mgr.get().opens)
        self.assertFalse(mgr.get().is_connected)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def open_device(self, config):
        mgr = ConnectionManager(config)
        self.addAsyncCleanup(mgr.close)
        await mgr.initialize()
        return mgr.get()

    async def loopback(self, **config):
        client = asyncio.get_running_loop().create_future()
        server = await asyncio.start_server(lambda r, w: client.set_result((r, w)), "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        tcp = await self.open_device({"communicationType": "TCP", "tcp": dict(
            host="127.0.0.1", port=server.sockets[0].getsockname()[1], **config)})
        reader, writer = await asyncio.wait_for(client, 2)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        return tcp, reader, writer

    async def test_tcp_never_interleaves_requests_and_keeps_next_frame(self):
        tcp, reader, writer = await self.loopback()
        first = asyncio.create_task(tcp.send_and_read_until(b"\x00\xff", b"\r\n", 4))
        self.assertEqual(await reader.readexactly(2), b"\x00\xff")
        second = asyncio.create_task(tcp.send_and_read_exact(b"B", 3))
        writer.write(b"OK\r")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.read(1), .05)
        writer.write(b"\n")
        self.assertEqual(await first, b"OK\r\n")
        self.assertEqual(await reader.read(1), b"B")
        writer.write(b"123tail|next|")
        self.assertEqual(await second, b"123")
        self.assertEqual(await tcp.read_until(ord("|")), b"tail|")
        self.assertEqual(await tcp.read_until(b"|"), b"next|")

    async def test_tcp_frame_limit_and_validation(self):
        tcp, reader, writer = await self.loopback()
        with self.assertRaises(ValueError):
            await tcp.send_and_read_until(b"BAD", b"", 1)
        writer.write(b"abcd|")
        with self.assertRaises(ValueError):
            await tcp.send_and_read_until(b"OK", b"|", 4)
        self.assertEqual(await reader.read(), b"OK")
        self.assertFalse(tcp.is_connected)

    async def test_tcp_partial_frame_timeout_invalidates_session(self):
        tcp, _, writer = await self.loopback(readTimeoutMs=60)
        writer.write(b"x")
        with self.assertRaises(asyncio.TimeoutError):
            await tcp.read_exact(2)
        self.assertFalse(tcp.is_connected)

    @unittest.skipUnless(importlib.util.find_spec("serial"), "optional pyserial")
    async def test_serial_binary_and_discard(self):
        port = await self.open_device({"communicationType": "Serial", "serial": {
            "port": "loop://", "discardInputBeforeWrite": True, "timeoutMs": 1000,
        }})
        await port.send(b"stale")
        frames = [b"\x01\x00\r\n", b"\x02\xff\r\n"]
        self.assertEqual(frames, await asyncio.gather(
            *(port.send_and_read_until(frame, b"\r\n") for frame in frames)))
        self.assertEqual(b"bin", await port.send_and_read_exact(b"bin", 3))

    async def test_http_no_probe_headers_methods_and_error(self):
        from aiohttp import ClientResponseError, web

        requests = []

        async def handle(request):
            requests.append((request.method, request.path, request.headers["X-ID"], await request.read()))
            if request.path.endswith("bad"):
                raise web.HTTPForbidden()
            return web.Response(body=b"yes")

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/api/"
        http = await self.open_device({"connections": {
            "h": dict(type="http", baseUrl=url, headers={"X-ID": "default"})}})
        self.assertEqual([], requests)
        self.assertEqual(b"yes", await http.request("PATCH", "/item", b"\xff", {"X-ID": "once"}))
        self.assertEqual("yes", await http.get("item"))
        self.assertEqual("yes", await http.post("item", "{}"))
        self.assertEqual("yes", await http.put("item", "{}"))
        self.assertEqual("yes", await http.delete("item"))
        self.assertEqual(requests[0], ("PATCH", "/api/item", "once", b"\xff"))
        self.assertEqual(requests[1], ("GET", "/api/item", "default", b""))
        self.assertEqual([r[0] for r in requests], ["PATCH", "GET", "POST", "PUT", "DELETE"])
        with self.assertRaises(ClientResponseError) as error:
            await http.get("bad")
        self.assertEqual(403, error.exception.status)
        response = await http.post_raw("bad", "{}")
        self.assertEqual(403, response.status)
        self.assertIn(b"Forbidden", response.body)
        self.assertIn("Content-Type", response.headers)

    async def test_serial_text_encodes_without_bom_or_line_break(self):
        if not importlib.util.find_spec("serial"):
            self.skipTest("optional pyserial")
        port = await self.open_device({"communicationType": "Serial", "serial": {
            "port": "loop://", "encoding": "utf-16", "timeoutMs": 1000,
        }})
        self.assertTrue(await port.send_command("A"))
        self.assertEqual(b"A\x00", await port.receive())
        self.assertEqual("温", await port.send_and_receive_string("温"))

    async def test_real_process_little_endian_crash_and_reconnect(self):
        child = """
import os, sys
inp = sys.stdin.buffer
out = sys.stdout.buffer
print('ready', file=sys.stderr, flush=True)
while True:
    prefix = inp.read(4)
    if not prefix:
        break
    assert prefix == bytes([4,0,0,0])
    data = inp.read(4)
    if data == b'exit':
        sys.exit(2)
    out.write(bytes([5,0,0,0])+data[::-1]+os.environ['SUFFIX'].encode())
    out.flush()
"""
        adapter = await self.open_device({"connections": {"proc": {
            "type": "legacy-process", "executable": sys.executable, "arguments": ["-c", child],
            "environment": {"SUFFIX": "!"}, "shutdownTimeoutMs": 250,
        }}})
        self.assertEqual(await adapter.send_and_receive(b"\x00abc"), b"cba\x00!")
        with self.assertRaises(EOFError):
            await adapter.send_and_receive(b"exit")
        self.assertFalse(adapter.is_connected)
        self.assertIn(b"ready", adapter.stderr_tail)
        await adapter.connect()
        self.assertEqual(await adapter.send_and_receive(b"1234"), b"4321!")

    async def test_process_unresponsive_child_gets_stopped(self):
        adapter = await self.open_device({"connections": {"proc": {
            "type": "process", "executable": sys.executable,
            "arguments": ["-c", "import time; time.sleep(8)"],
            "readTimeoutMs": 60, "shutdownTimeoutMs": 60,
        }}})
        with self.assertRaises(asyncio.TimeoutError):
            await adapter.send_and_receive(b"query")
        self.assertFalse(adapter.is_connected)

    async def test_process_bad_prefix_closes_stream(self):
        adapter = await self.open_device({"connections": {"proc": {
            "type": "process", "executable": sys.executable,
            "arguments": ["-c", "import sys; sys.stdin.buffer.read(5); sys.stdout.buffer.write(bytes([255])*4)"],
        }}})
        with self.assertRaises(ValueError):
            await adapter.send_and_receive(b"x")
        self.assertFalse(adapter.is_connected)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_bounds_atomic_replace_and_stability(self):
        with tempfile.TemporaryDirectory() as folder:
            workflow = FileWorkflow(folder)
            for invalid in ["../out.bin", ".", "", str(Path(folder).parent / "escape")]:
                with self.assertRaises(ValueError):
                    workflow.resolve(invalid)
            await workflow.write_atomic("out/result.bin", b"old")
            await workflow.write_atomic("out/result.bin", b"new")
            path = await workflow.wait_for_stable_file("out/result.bin", 1000, 30)
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(list(path.parent.iterdir()), [path])
            with self.assertRaises(asyncio.TimeoutError):
                await workflow.wait_for_stable_file("missing", 50)
