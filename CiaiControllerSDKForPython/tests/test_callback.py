"""Real HTTP and disk contracts for callbacks; no physical driver is involved."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from ciai_controller_sdk.callback import CallbackManager


def finish(job="j", **values):
    return {"completion": "finish", "instructionId": job, "nestId": "n1",
            "errorMsg": None, "resultOutput": None, **values}


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.posts = []
        self.responses = []
        self.arrived = asyncio.Event()
        self.block = None

        async def receive(request):
            self.posts.append(await request.json())
            self.arrived.set()
            if self.block:
                await self.block.wait()
            status = self.responses.pop(0) if self.responses else 204
            return web.Response(status=status, headers={"Location": "/finish"})

        app = web.Application()
        app.router.add_post("/finish", receive)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.options = dict(enabled=True, directory=str(self.root),
                            retryDelayMs=100, maxRetryDelayMs=200, maxAttempts=2)
        self.config = dict(enabled=True, url=str(server.make_url("/finish")),
                           timeoutMs=1000, durable=self.options)

    async def start(self, device="d", **kwargs):
        manager = CallbackManager(self.config, device, **kwargs)
        self.addAsyncCleanup(manager.close)
        await manager.start()
        return manager

    async def wait_for_state(self, manager, state, key="j"):
        for _ in range(200):
            for item in manager.snapshot():
                if (item["deliveryId"] or item["instructionId"]) == key and item["state"] == state:
                    return item
            await asyncio.sleep(0.01)
        self.fail(f"Missing {key} / {state}: {manager.snapshot()}")

    async def test_disabled_never_posts_or_creates_storage(self):
        self.config = {"enabled": False, "timeoutMs": 0}
        m = await self.start()
        self.assertTrue(await m.reserve(None))
        self.assertTrue(await m.complete(finish()))
        self.assertTrue(await m.notify(finish(completion="warn")))
        self.assertEqual((self.posts, list(self.root.iterdir())), ([], []))

    async def test_direct_and_reviewed_delivery_preserve_wire_identity(self):
        self.options["enabled"] = False
        m = await self.start()
        self.responses = [503]
        self.assertFalse(await m.complete(finish()))
        reviewed = finish(executionId="exec")
        self.assertEqual(await m.reviewed(reviewed, "ok"), "sent")
        self.assertEqual(await m.reviewed(reviewed, "ok"), "sent")
        await m.complete(finish(executionId="exec", completion="error"))
        self.assertEqual(self.posts, [finish(), reviewed])

    async def test_warning_not_replayed_and_error_retained_after_restart(self):
        self.responses = [500, 503, 202]
        m = await self.start()
        self.assertTrue(await m.reserve("j"))
        self.assertFalse(await m.reserve("j"))
        warn = finish(completion="warn")
        self.assertFalse(await m.notify(warn))
        self.assertEqual(m.snapshot()[0]["state"], "running")
        result = finish(completion="error", errorMsg="设备异常")
        await m.complete(result)
        await asyncio.wait_for(self._failed_attempt(m), 2)
        await m.close()
        restored = await self.start()
        self.assertFalse(await restored.reserve("j"))
        record = await self.wait_for_state(restored, "sent")
        self.assertEqual(record["attempts"], 2)
        self.assertNotIn("payload", record)
        self.assertEqual(self.posts, [warn, result, result])

    async def _failed_attempt(self, manager):
        while not manager.snapshot()[0]["lastError"]:
            await asyncio.sleep(0.005)

    async def test_bounded_retries_and_manual_recovery(self):
        self.responses = [429, 408, 204]
        m = await self.start()
        await m.reserve("j")
        await m.complete(finish())
        record = await self.wait_for_state(m, "failed")
        self.assertEqual(record["attempts"], 2)
        await m.retry_failed("j")
        await self.wait_for_state(m, "sent")
        self.assertEqual(self.posts, [finish()] * 3)

    async def test_no_redirect_or_retry_on_permanent_error(self):
        self.responses = [307, 400]
        m = await self.start()
        await m.reserve("j")
        await m.complete(finish())
        await self.wait_for_state(m, "failed")
        self.assertEqual(len(self.posts), 1)
        await m.retry_failed("j")
        await self.wait_for_state(m, "failed")
        self.assertEqual(len(self.posts), 2)

    async def test_retry_until_acknowledged_ignores_attempt_limit_and_400(self):
        self.options.update(retryUntilAcknowledged=True, maxAttempts=1)
        self.responses = [400, 500, 200]
        m = await self.start()
        await m.reserve("j")
        await m.complete(finish())
        record = await self.wait_for_state(m, "sent")
        self.assertEqual(record["attempts"], 3)
        self.assertEqual(self.posts, [finish()] * 3)
        await m.close()
        restored = await self.start()
        self.assertFalse(await restored.reserve("j"))
        self.assertEqual(restored.snapshot()[0]["state"], "sent")

    async def test_recovery_never_replays_unfinished_work_and_enforces_capacity(self):
        self.options["maxRecords"] = 1
        m = await self.start()
        with self.assertRaises(ValueError):
            await m.reserve(" ")
        await m.reserve("j")
        await m.release_unstarted("j")
        self.assertTrue(await m.reserve("j"))
        await m.close()
        m = await self.start()
        self.assertEqual(m.snapshot()[0]["state"], "uncertain")
        self.assertFalse(await m.reserve("j"))
        with self.assertRaises(RuntimeError):
            await m.retry_failed("j")
        with self.assertRaises(RuntimeError):
            await m.reserve("other")
        self.assertEqual(self.posts, [])

    async def test_storage_is_exclusive_bound_to_target_and_rejects_corruption(self):
        m = await self.start()
        await m.reserve("j")
        with self.assertRaises(RuntimeError):
            await self.start()
        await m.close()
        with self.assertRaises(RuntimeError):
            await self.start("other")
        old_url = self.config["url"]
        self.config["url"] += "/other"
        with self.assertRaises(RuntimeError):
            await self.start()
        self.config["url"] = old_url
        path = next(self.root.glob("*.delivery.json"))
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            await self.start()
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    async def test_delivery_projection_does_not_change_persisted_result(self):
        self.responses = [400]
        m = await self.start(serialize_finish=lambda data: dict(data, errorMsg="hidden"))
        await m.reserve("j")
        result = finish(completion="error", errorMsg="device evidence")
        await m.complete(result)
        await self.wait_for_state(m, "failed")
        self.assertEqual(self.posts[0]["errorMsg"], "hidden")
        await m.close()
        m = await self.start()
        await m.retry_failed("j")
        await self.wait_for_state(m, "sent")
        self.assertEqual(self.posts[1], result)

    async def test_failed_write_wakes_idle_worker_for_recovery(self):
        m = await self.start()
        await m.reserve("j")
        await asyncio.sleep(0.02)
        with patch("os.replace", side_effect=PermissionError()):
            with self.assertRaises(RuntimeError):
                await m.complete(finish())
        await self.wait_for_state(m, "sent")
        self.assertEqual(self.posts, [finish()])

    async def test_disabled_dedup_only_evicts_completed_ids(self):
        self.config = {"enabled": False}
        m = await self.start(idempotency_capacity=1)
        self.assertTrue(await m.reserve("j"))
        self.assertFalse(await m.reserve("j"))
        self.assertTrue(await m.reserve("k"))
        await m.complete(finish("k"))
        self.assertFalse(await m.reserve("k"))
        self.assertFalse(await m.reserve("j"))
        await m.complete(finish("j"))
        self.assertTrue(await m.reserve("k"))
        await m.release_unstarted("k")
        self.assertTrue(await m.reserve("k"))
        self.assertTrue(await m.reserve(None))
        self.assertTrue(await m.reserve(None))
        self.assertTrue(await m.reserve("j", "exec1"))
        self.assertTrue(await m.reserve("j", "exec2"))

    async def test_direct_post_failure_does_not_allow_duplicate_execution(self):
        self.options["enabled"] = False
        self.responses = [503]
        m = await self.start()
        self.assertTrue(await m.reserve("j"))
        self.assertFalse(await m.complete(finish()))
        self.assertFalse(await m.reserve("j"))

    async def test_disk_fault_blocks_admission_but_retains_other_results(self):
        m = await self.start()
        await m.reserve("a")
        await m.reserve("b")
        with patch("os.replace", side_effect=PermissionError()):
            with self.assertRaises(RuntimeError):
                await m.complete(finish("a"))
            self.assertFalse(m.is_storage_healthy)
            with self.assertRaises(RuntimeError):
                await m.reserve("c")
        await m.complete(finish("b"))
        await self.wait_for_state(m, "sent", "a")
        await self.wait_for_state(m, "sent", "b")
        self.assertTrue(m.is_storage_healthy)
        self.assertCountEqual(self.posts, [finish("a"), finish("b")])

    async def test_review_supersedes_pending_error_and_retains_dedup_after_restart(self):
        m = await self.start()
        await m.reserve("j", "exec")
        await m.complete(finish(completion="error", executionId="exec"), "exec")
        corrected = finish(executionId="exec")
        self.assertEqual(await m.reviewed(corrected, "ok"), "pending")
        await self.wait_for_state(m, "sent", "review:ok")
        await m.close()
        m = await self.start()
        self.assertEqual(await m.reviewed(corrected, "ok"), "sent")
        with self.assertRaises(RuntimeError):
            await m.reviewed(dict(corrected, nestId="another"), "ok")
        await self.wait_for_state(m, "superseded", "exec")
        self.assertEqual(self.posts, [corrected])

    async def test_shutdown_cancels_blocked_post_and_replays_only_result(self):
        self.block = asyncio.Event()
        m = await self.start()
        await m.reserve("j")
        await m.complete(finish())
        await asyncio.wait_for(self.arrived.wait(), 1)
        try:
            await asyncio.wait_for(m.close(), 0.5)
        finally:
            self.block.set()
        m = await self.start()
        await self.wait_for_state(m, "sent")
        self.assertEqual(self.posts, [finish(), finish()])
