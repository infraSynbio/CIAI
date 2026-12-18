"""Asynchronous Finish delivery. The outbox stores results, never device commands."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

_log = logging.getLogger(__name__)


class CallbackManager:
    """Own one callback session and (optionally) one exclusive durable outbox."""

    def __init__(self, config: dict, device_id: str, *, idempotency_capacity=10000, serialize_finish=None):
        self.enabled = config.get("enabled", False)
        self._url = config.get("url", "")
        self._timeout = config.get("timeoutMs", 30000) / 1000
        self._serialize = serialize_finish
        self._capacity = idempotency_capacity
        if self._capacity < 1:
            raise ValueError("idempotency_capacity must be positive")
        self._running = set()
        self._completed = OrderedDict()
        self._reviews = {}
        self._reviewed_executions = set()
        self._gate = asyncio.Lock()
        self._session = None
        self._worker = None
        self._wake = asyncio.Event()
        self._started = False
        options = config.get("durable", {})
        self.durable = options.get("enabled", False)
        if self.enabled:
            url = urlsplit(self._url)
            if url.scheme not in ("http", "https") or not url.hostname or self._timeout <= 0:
                raise ValueError("callback requires HTTP(S) url and positive timeoutMs")
        if self.durable and (not self.enabled or not _identifier(device_id)):
            raise ValueError("callback.durable requires callback.enabled and device.deviceId")
        self._store = _Outbox(options, device_id, self._url, self._wake.set) if self.durable else None

    async def start(self):
        if self._started:
            return
        if self.durable:
            self._store.open()
        try:
            if self.enabled:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=self._timeout),
                    cookie_jar=aiohttp.DummyCookieJar(),
                )
            self._started = True
            if self.durable:
                self._worker = asyncio.create_task(self._deliver(), name="ciai-callback")
        except BaseException:
            if self.durable:
                self._store.close()
            raise

    async def close(self):
        if not self._started:
            return
        self._started = False
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        if self._session:
            await self._session.close()
        if self.durable:
            self._store.close()

    @property
    def is_storage_healthy(self) -> bool:
        return self._started and (not self.durable or self._store.healthy)

    def snapshot(self) -> list[dict]:
        """Delivery metadata without payloads or callback URLs."""
        if not self.durable:
            return []
        return [{k: v for k, v in record.items() if k not in ("payload", "digest")}
                for record in self._store.records.values()]

    def _check(self):
        if not self.is_storage_healthy:
            raise RuntimeError("Callback manager stopped or storage unavailable")

    async def reserve(self, instruction_id, delivery_id=None) -> bool:
        self._check()
        key = instruction_id if delivery_id is None else delivery_id
        if not self.durable:
            if _identifier(key):
                if key in self._running or key in self._completed:
                    return False
                self._running.add(key)
            return True
        if not _identifier(instruction_id) or not _identifier(key):
            raise ValueError("Durable callback requires a nonempty instructionId and delivery key")
        if key in self._store.records:
            return False
        self._store.add(_record(instruction_id, delivery_id))
        return True

    async def release_unstarted(self, instruction_id, delivery_id=None):
        self._check()
        key = instruction_id if delivery_id is None else delivery_id
        if self.durable:
            r = self._store.records.get(key)
            if r and r["instructionId"] == instruction_id and r["state"] == "running":
                self._store.release(key)
        else:
            self._running.discard(key)

    async def complete(self, finish: dict, delivery_id=None) -> bool:
        """Return POST success in direct mode or durable acceptance in outbox mode."""
        if finish.get("completion") not in ("finish", "error"):
            raise ValueError("Only finish/error results may complete an instruction")
        job = finish.get("instructionId")
        if not self.durable:
            key = job if delivery_id is None else delivery_id
            try:
                if not self.enabled:
                    return True
                async with self._gate:
                    self._check()
                    if finish.get("executionId") in self._reviewed_executions:
                        return True
                    return await self.notify(finish)
            finally:
                # A lost ACK is not permission to execute the command again.
                if key in self._running:
                    self._running.remove(key)
                    self._completed[key] = None
                    if len(self._completed) > self._capacity:
                        self._completed.popitem(last=False)
        # An unrelated disk failure must not discard an already running task's result.
        if not self._started:
            raise RuntimeError("Callback manager stopped")
        r = self._store.records.get(job if delivery_id is None else delivery_id)
        if (not r or r["instructionId"] != job or r["state"] not in ("running", "superseded")
                or r["payload"] is not None
                or delivery_id is not None and finish.get("executionId") != delivery_id):
            raise RuntimeError("No matching unfinished callback reservation")
        r["payload"] = _json(finish)
        if r["state"] == "running":
            r["state"] = "pending"
        self._store.save(r)
        self._wake.set()
        return True

    async def notify(self, finish: dict) -> bool:
        """One-shot notification, never replayed or used to release a reservation."""
        if not self.enabled:
            return True
        status, _ = await self._post(finish)
        return 200 <= status < 300

    async def _post(self, finish):
        try:
            data = self._serialize(finish) if self._serialize else finish
            payload = data if isinstance(data, str) else _json(data)
            async with self._session.post(self._url, data=payload.encode("utf-8"),
                                          headers={"Content-Type": "application/json; charset=utf-8"},
                                          allow_redirects=False) as response:
                status = response.status
                if 200 <= status < 300:
                    return status, None
                error = f"HTTP {status}"
        except Exception as exc:
            # URLs, payloads and exception messages can contain credentials or samples.
            status, error = 0, type(exc).__name__
        _log.warning("Callback not acknowledged: %s", error)
        return status, error

    async def reviewed(self, finish: dict, review_id: str) -> str:
        """Explicit human correction, separate from the original device result."""
        job = finish.get("instructionId")
        execution = finish.get("executionId")
        if (finish.get("completion") != "finish" or not _identifier(job)
                or not _identifier(execution) or len(execution) > 4096
                or not _identifier(review_id) or len(review_id) > 128):
            raise ValueError("Reviewed result requires instructionId, executionId and review ID")
        if not self.enabled:
            raise RuntimeError("Callbacks disabled")
        async with self._gate:
            self._check()
            payload = _json(finish)
            digest = _hash(payload)
            if self.durable:
                key = "review:" + review_id
                prior = self._store.records.get(key)
                if prior:
                    if prior.get("digest") != digest or prior["supersedesDeliveryId"] != execution:
                        raise RuntimeError("Review ID conflict")
                    if prior["state"] == "failed":
                        await self.retry_failed(key)
                    return prior["state"]
                self._store.review(job, key, execution, payload, digest)
                self._wake.set()
                return "pending"
            if review_id in self._reviews:
                if self._reviews[review_id] != digest:
                    raise RuntimeError("Review ID conflict")
                return "sent"
            if len(self._reviews) >= self._capacity or (
                    execution not in self._reviewed_executions
                    and len(self._reviewed_executions) >= self._capacity):
                raise RuntimeError("Review capacity exceeded")
            self._reviewed_executions.add(execution)
            if not await self.notify(finish):
                raise RuntimeError("Reviewed callback not acknowledged")
            self._reviews[review_id] = digest
            return "sent"

    async def retry_failed(self, key: str):
        self._check()
        r = self._store.records.get(key) if self.durable else None
        if not r or r["state"] != "failed":
            raise RuntimeError("Only failed callbacks with known results may be retried")
        r.update(state="pending", attempts=0, nextAttempt=0, lastError=None)
        self._store.save(r)
        self._wake.set()

    async def _deliver(self):
        store = self._store
        while self._started:
            self._wake.clear()
            delay = 30
            try:
                store.recover()
                for r in list(store.records.values()):
                    if not self.is_storage_healthy:
                        break
                    if r["state"] != "pending":
                        continue
                    if r["nextAttempt"] <= time.time():
                        if not store.begin_attempt(r):
                            continue
                        status, error = await self._post(json.loads(r["payload"]))
                        if r["state"] == "superseded":
                            continue
                        store.end_attempt(r, status, error)
                    if r["state"] == "pending":
                        delay = min(delay, r["nextAttempt"] - time.time())
            except (OSError, RuntimeError):
                delay = 1
            if not self.is_storage_healthy:
                delay = 1
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.001, delay))
            except asyncio.TimeoutError:
                pass


def _identifier(value):
    return isinstance(value, str) and bool(value.strip())


def _json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _record(job, delivery_id):
    return dict(instructionId=job, deliveryId=delivery_id, state="running",
                attempts=0, nextAttempt=0, payload=None, lastError=None, supersedesDeliveryId=None)


def _key(record):
    return record["deliveryId"] if record["deliveryId"] is not None else record["instructionId"]


class _Outbox:
    """Single event-loop writer. No state transition yields halfway through a commit."""

    def __init__(self, options, device_id, url, wake):
        self._wake = wake
        directory = options.get("directory", "./callback-outbox")
        self.root = Path(directory)
        self.capacity = options.get("maxRecords", 10000)
        self.limit = options.get("maxAttempts", 10)
        self.delay = options.get("retryDelayMs", 1000)
        self.ceiling = options.get("maxRetryDelayMs", 300000)
        self.forever = options.get("retryUntilAcknowledged", False)
        if (not str(directory).strip() or not 1 <= self.capacity <= 1000000
                or not 1 <= self.limit <= 100 or not 100 <= self.delay <= self.ceiling <= 86400000
                or not isinstance(self.forever, bool)):
            raise ValueError("Invalid callback.durable configuration")
        # Keep credentials and query strings out of the ownership file.
        self.owner = {"format": "ciai-python-1", "target": _hash(_json([device_id, url]))}
        self.lease = None
        self.records = {}
        self.dirty = set()
        self.healthy = False

    def open(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.lease = (self.root / ".lock").open("a+b")
        try:
            self.lease.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner = self.root / ".owner.json"
            files = list(self.root.glob("*.delivery.json"))
            if owner.exists():
                if owner.is_symlink() or json.loads(owner.read_text("utf-8")) != self.owner:
                    raise RuntimeError("Outbox owner or callback target changed")
            elif files:
                raise RuntimeError("Outbox owner missing")
            else:
                self._write(owner, self.owner)
            if len(files) > self.capacity:
                raise RuntimeError("Existing callback records exceed capacity")
            self.records.clear()
            self.dirty.clear()
            for path in files:
                if path.is_symlink():
                    raise RuntimeError("Outbox record may not be a symbolic link")
                r = json.loads(path.read_text("utf-8"))
                self._validate(path, r)
                self.records[_key(r)] = r
            for r in self.records.values():
                if r["supersedesDeliveryId"]:
                    self._supersede(r)
                if r["state"] == "running":
                    r.update(state="uncertain", lastError="No persisted terminal result; review required")
                    self.save(r)
            self.healthy = True
        except BaseException as exc:
            self.lease.close()
            if isinstance(exc, (KeyError, TypeError, ValueError, OSError, AttributeError)):
                raise RuntimeError("Outbox locked, unreadable or corrupt") from exc
            raise

    def _validate(self, path, r):
        job, key, state = r["instructionId"], _key(r), r["state"]
        original = r["supersedesDeliveryId"]
        if (not _identifier(job) or not _identifier(key) or path != self._path(key)
                or key in self.records or state not in ("running", "uncertain", "pending",
                                                       "failed", "superseded", "sent")
                or not isinstance(r["attempts"], int) or r["attempts"] < 0
                or not 0 <= r["nextAttempt"] < 1e12
                or state in ("pending", "failed") and not r["payload"]
                or original is not None and (not key.startswith("review:") or not _identifier(original))):
            raise RuntimeError("Invalid outbox record")
        if r["payload"] is not None:
            data = json.loads(r["payload"])
            if (data["instructionId"] != job or data["completion"] not in ("finish", "error")
                    or original and (data.get("executionId") != original or data["completion"] != "finish"
                                     or r["digest"] != _hash(r["payload"]))
                    or not original and r["deliveryId"] and data.get("executionId") != key):
                raise RuntimeError("Mismatched callback identity")

    def _path(self, key):
        return self.root / (_hash(key) + ".delivery.json")

    def _write(self, path, data):
        fd, name = tempfile.mkstemp(dir=self.root, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(_json(data).encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, path)
            if os.name != "nt":
                directory = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)

    def save(self, r):
        key = _key(r)
        try:
            self._write(self._path(key), r)
            self.dirty.discard(key)
        except OSError as exc:
            self.dirty.add(key)
            self._pause()
            raise RuntimeError("Callback persistence failed") from exc

    def _pause(self):
        if self.healthy:
            self.healthy = False
            self._wake()
            _log.error("Callback persistence failed; new admissions paused")

    def recover(self):
        if self.healthy:
            return
        for key in list(self.dirty):
            self.save(self.records[key])
        # A reviewed result may have been saved before a crash or disk failure,
        # but not its supersession marker. Restore the fence before any POST.
        for r in self.records.values():
            if r["supersedesDeliveryId"]:
                self._supersede(r)
        self._write(self.root / ".owner.json", self.owner)
        self.healthy = True
        _log.info("Callback storage recovered")

    def close(self):
        try:
            self.recover()
        except (OSError, RuntimeError):
            _log.error("Unpersisted callback results at shutdown; manual review required")
        finally:
            self.healthy = False
            self.lease.close()

    def add(self, r):
        if len(self.records) >= self.capacity:
            raise RuntimeError("Callback capacity exceeded")
        key = _key(r)
        try:
            self.save(r)
        except RuntimeError:
            if r["state"] == "running":
                self.dirty.discard(key)
            else:
                self.records[key] = r
            raise
        self.records[key] = r

    def release(self, key):
        try:
            self._path(key).unlink()
        except OSError as exc:
            self._pause()
            raise RuntimeError("Could not release callback reservation") from exc
        del self.records[key]

    def review(self, job, key, execution, payload, digest):
        original = self.records.get(execution)
        if (key == execution or original and (original["instructionId"] != job
                                             or original["supersedesDeliveryId"])):
            raise RuntimeError("Review execution conflict")
        r = _record(job, key)
        r.update(state="pending", payload=payload, digest=digest, supersedesDeliveryId=execution)
        self.add(r)
        self._supersede(r)

    def _supersede(self, r):
        original = self.records.get(r["supersedesDeliveryId"])
        if not original:
            return
        if original["instructionId"] != r["instructionId"] or original["supersedesDeliveryId"]:
            raise RuntimeError("Review execution conflict")
        if original["state"] not in ("sent", "superseded"):
            original.update(state="superseded", lastError="Replaced by reviewed callback")
            self.save(original)

    def begin_attempt(self, r):
        if not self.forever and r["attempts"] >= self.limit:
            r["state"] = "failed"
            self.save(r)
            return False
        delay = min(self.ceiling, self.delay * 2 ** min(20, r["attempts"]))
        r.update(attempts=r["attempts"] + 1, nextAttempt=time.time() + delay / 1000)
        self.save(r)
        return True

    def end_attempt(self, r, status, error):
        r["lastError"] = error
        if 200 <= status < 300:
            r.update(state="sent", payload=None)
        elif not self.forever and (r["attempts"] >= self.limit
                                   or status not in (0, 408, 429) and status < 500):
            r["state"] = "failed"
        self.save(r)
