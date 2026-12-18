"""Connection lifecycle and resource budgets are scoped to one driver."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from ..invoke import invoke as _call
from .registry import CommunicationProviderRegistry, _key, effective_max_concurrency, single_config

_log = logging.getLogger(__name__)


@dataclass
class _Entry:
    config: dict
    communication: object
    gate: asyncio.BoundedSemaphore
    lifecycle: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def connect(self, *, reconnect=False):
        async with self.lifecycle:
            if reconnect:
                await self.communication.disconnect()
            if not self.communication.is_connected:
                if await self.communication.connect() is False or not self.communication.is_connected:
                    raise ConnectionError(f"Cannot connect: {self.config['name']}")


class ConnectionManager:
    def __init__(self, device: dict):
        self._initialized = False
        configs = device.get("connections")
        if not configs:
            single = single_config(device)
            configs = {"default": single} if single else {}
        groups = {}
        self._entries = {}
        self.default_name = None
        self.names = tuple(configs)
        for name, values in configs.items():
            if _key(name) in self._entries:
                raise ValueError(f"Duplicate connection: {name}")
            config = dict(values, name=name)
            comm = CommunicationProviderRegistry.create(config)
            if config.get("default"):
                if self.default_name is not None:
                    raise ValueError("Multiple default connections")
                self.default_name = name
            size = effective_max_concurrency(config)
            group = _key(config.get("resourceGroup"))
            if group and group in groups:
                limit, gate = groups[group]
                if limit != size:
                    raise ValueError(f"Conflicting maxConcurrency for resourceGroup {group}")
            else:
                gate = asyncio.BoundedSemaphore(size)
                if group:
                    groups[group] = size, gate
            self._entries[_key(name)] = _Entry(config, comm, gate)
        if self.default_name is None:
            self.default_name = next(iter(configs), None)

    @property
    def is_connected(self):
        return self._initialized and all(
            entry.communication.is_connected for entry in self._entries.values()
            if entry.config.get("required", True) and entry.config.get("connectOnStart", True))

    def _entry(self, name):
        return self._entries[_key(self.default_name if name is None else name)]

    def get(self, name=None):
        if not self._entries and name is None:
            return None
        return self._entry(name).communication

    async def initialize(self):
        if self.is_connected:
            return
        try:
            for entry in self._entries.values():
                if entry.config.get("connectOnStart", True):
                    try:
                        await entry.connect()
                    except Exception:
                        if entry.config.get("required", True):
                            raise
                        _log.warning("Optional connection unavailable: %s", entry.config["name"])
                        await entry.communication.disconnect()
            self._initialized = True
        except BaseException:
            await self.close()
            raise

    async def close(self):
        self._initialized = False
        for entry in reversed(self._entries.values()):
            try:
                async with entry.lifecycle:
                    await entry.communication.disconnect()
            except Exception:
                _log.warning("Disconnect failed: %s", entry.config["name"])

    async def execute(self, name, action, *, idempotent=False):
        """An explicit opt-in and a configured retryCount are both required to replay."""
        return await self._execute(name, action, observe=False, idempotent=idempotent)

    async def execute_connected_read(self, name, action):
        """Observe under the same budget without initiating a connection or replay."""
        return await self._execute(name, action, observe=True)

    async def _execute(self, name, action, observe, idempotent=False):
        entry = self._entry(name)
        config = entry.config
        await asyncio.wait_for(entry.gate.acquire(), config.get("resourceWaitTimeoutMs", 30000) / 1000)
        try:
            if not self._initialized:
                raise ConnectionError("Connection manager not initialized")
            if observe:
                if not entry.communication.is_connected:
                    raise ConnectionError("Read requires an existing connection")
                return await _call(action, entry.communication)
            retries = config.get("retryCount", 0) if idempotent is True else 0
            delay = config.get("retryDelayMs", 200) / 1000
            for attempt in range(retries + 1):
                if not self._initialized:
                    raise ConnectionError("Connection manager closed")
                await entry.connect(reconnect=attempt > 0)
                try:
                    return await _call(action, entry.communication)
                except Exception:
                    if attempt == retries or not self._initialized:
                        raise
                    await asyncio.sleep(delay)
                    delay = min(2147483, delay * config.get("retryBackoff", 2))
        finally:
            entry.gate.release()
