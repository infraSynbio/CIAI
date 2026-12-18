"""Async driver base. Only explicit handlers can perform device work."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import inspect
import json
import logging
import threading
from typing import get_args, get_type_hints
from uuid import uuid4

from .communication import ConnectionManager
from .config import DeviceConfiguration
from .declarations import Registry
from .invoke import invoke
from .models import (DriverEvent, Finish, GetReturn, HeartBeatInfo, HeartBeatStatus,
                     Result, convert, wire)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Execution:
    execution_id: str
    instruction_id: str | None
    nest_id: str | None
    function_name: str
    cancellation: threading.Event = field(default_factory=threading.Event)

    @classmethod
    def create(cls, data):
        return cls(uuid4().hex, data.instruction_id, data.nest_id, data.function_name)

    def check_cancelled(self):
        if self.cancellation.is_set():
            raise RuntimeError("Instruction cancelled")


@dataclass(frozen=True)
class CompletionObservation:
    completion: str
    error_msg: str | None
    instruction_id: str | None
    nest_id: str | None


@dataclass(frozen=True)
class FunctionExecutionObservation:
    execution_id: str
    instruction_id: str | None
    nest_id: str | None
    function_name: str
    phase: str
    progress: float | None = None
    finish: CompletionObservation | None = None
    observed_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _set_argument(method, raw):
    param = next(iter(inspect.signature(method).parameters))
    target = get_type_hints(method).get(param, str)
    if type(None) in get_args(target):
        if raw is None or not raw.strip():
            return None
        target = next(t for t in get_args(target) if t is not type(None))
    if target in (str, object):
        return raw
    if isinstance(target, type) and issubclass(target, Enum):
        for member in target:
            if member.name.casefold() == raw.casefold():
                return member
        return target(raw)
    if target is bool:
        return {"true": True, "false": False}[raw.strip().casefold()]
    if target in (float, int):
        return convert(target(raw), target)
    return convert(json.loads(raw), target, numeric_strings=True)


class DeviceDriverBase:
    requires_idle_function_admission = False

    def __init__(self, configuration=None):
        self.configuration = (configuration if isinstance(configuration, DeviceConfiguration)
                              else DeviceConfiguration(configuration or {"communicationType": "DLL"}))
        self._registry = Registry(self)
        self.connections = ConnectionManager(self.configuration)
        self.is_initialized = False
        self._resources = asyncio.BoundedSemaphore(self.driver_attribute["functionalResources"])
        self.device_call_resources = self.configuration.get("deviceCallResources", 1)
        self._calls = asyncio.BoundedSemaphore(self.device_call_resources)
        self._active = {}
        self._context = ContextVar("execution", default=None)
        self._warnings = ContextVar("warnings", default=None)
        self.event_handlers = []
        self._reviews = None

    async def initialize(self):
        await self.connections.initialize()
        self.is_initialized = True
        return True

    async def disconnect(self):
        self.is_initialized = False
        await self.connections.close()

    @property
    def is_connected(self):
        return self.connections.is_connected

    def get_communication(self, name=None):
        return self.connections.get(name)

    @property
    def communication(self):
        return self.get_communication()

    async def execute_device_call(self, action, *, timeout=None):
        if timeout is None:
            timeout = self.configuration.get("deviceCallTimeoutMs", 30000) / 1000
        await asyncio.wait_for(self._calls.acquire(), timeout)
        try:
            return await invoke(action)
        finally:
            self._calls.release()

    async def execute_connection_call(self, name, action, *, idempotent=False):
        return await self.connections.execute(name, action, idempotent=idempotent)

    async def execute_connected_read(self, name, action):
        return await self.connections.execute_connected_read(name, action)

    async def _communicate(self, method, *args):
        async def call(link):
            return await getattr(link, method)(*args)
        return await self.execute_connection_call(None, call)

    async def send(self, data):
        return await self._communicate("send", data)

    async def receive(self):
        return await self._communicate("receive")

    async def send_and_receive(self, data):
        return await self._communicate("send_and_receive", data)

    async def send_and_read_exact(self, data, length):
        return await self._communicate("send_and_read_exact", data, length)

    async def send_and_read_until(self, data, delimiter, max_length):
        return await self._communicate("send_and_read_until", data, delimiter, max_length)

    def get_register_info(self):
        return Result.success(self._registry.info())

    def get_dynamic_equipment_nests(self):
        return []

    def get_heart_beat(self):
        status = HeartBeatStatus.NORMAL
        if not self.is_initialized:
            status = HeartBeatStatus.MONITORING
        elif not self.is_connected:
            status = HeartBeatStatus.EQUIPMENT_ABNORMAL
        elif self._resources.locked():
            status = HeartBeatStatus.MONITORING
        return Result.success(HeartBeatInfo(status))

    async def can_accept_function(self, data):
        return True

    def serialize_function_callback(self, finish):
        return finish

    @property
    def reviewed_function_callbacks_available(self):
        return self._reviews is not None

    async def report_reviewed_function_result(self, finish, review_id):
        if self._reviews is None:
            return Result.failed("Callback disabled")
        try:
            state = await self._reviews(wire(finish), review_id)
            return Result.success("Sent" if state == "sent" else "Queued")
        except (ValueError, RuntimeError, OSError) as exc:
            return Result.failed(str(exc))

    @property
    def current_execution(self):
        return self._context.get()

    def cancel_instruction(self, instruction_id):
        execution = self._active.get(instruction_id)
        if execution:
            execution.cancellation.set()
        return execution is not None

    def on_function_execution_observed(self, observation):
        """Override for lightweight, synchronous phase monitoring."""

    def _observe(self, execution, phase, progress=None, finish=None):
        outcome = None
        if finish:
            outcome = CompletionObservation(finish.completion, finish.error_msg,
                                            finish.instruction_id, finish.nest_id)
        observation = FunctionExecutionObservation(
            execution.execution_id, execution.instruction_id, execution.nest_id,
            execution.function_name, phase, progress, outcome)
        try:
            self.on_function_execution_observed(observation)
        except Exception:
            _log.exception("Function observer failed")

    def publish_event(self, type, message=None, data=None, progress=None):
        ctx = self.current_execution
        event = DriverEvent(type, ctx and ctx.instruction_id, ctx and ctx.nest_id,
                            progress, message, data)
        for fn in tuple(self.event_handlers):
            try:
                fn(event)
            except Exception:
                _log.exception("Event handler failed")

    def report_progress(self, progress, message=None, data=None):
        self.publish_event("progress", message, data, progress)
        if self.current_execution:
            self._observe(self.current_execution, "Progress", progress)

    async def report_function_warning(self, message, result_output=None):
        ctx, queue = self.current_execution, self._warnings.get()
        if queue is not None and ctx:
            await queue.put(Finish("warn", message, ctx.instruction_id, ctx.nest_id,
                                   result_output, ctx.execution_id))

    async def _execute_observed(self, data, execution, warnings):
        token = self._context.set(execution)
        warning_token = self._warnings.set(warnings)
        try:
            return await self.execute_function(data)
        finally:
            self._context.reset(token)
            self._warnings.reset(warning_token)

    async def execute_function(self, data):
        if not self.is_initialized:
            return Result.failed("Device not initialized")
        if data.function_name not in self._registry.methods["function"]:
            return Result.failed(f"Unknown function: {data.function_name}")
        ctx = self.current_execution or Execution.create(data)
        self._observe(ctx, "WaitingResource")
        try:
            await asyncio.wait_for(self._resources.acquire(), 30)
        except asyncio.TimeoutError:
            return Result.failed("Resource timeout")
        token = self._context.set(ctx)
        try:
            if ctx.instruction_id:
                if ctx.instruction_id in self._active:
                    return Result.failed("Instruction already executing")
                self._active[ctx.instruction_id] = ctx
            self._observe(ctx, "Executing")
            return await self._dispatch("function", data.function_name, data)
        finally:
            if self._active.get(ctx.instruction_id) is ctx:
                del self._active[ctx.instruction_id]
            self._context.reset(token)
            self._resources.release()

    async def _dispatch(self, kind, name, data):
        if not self.is_initialized:
            return Result.failed("Device not initialized")
        entry = self._registry.methods[kind].get(name)
        if entry is None:
            return Result.failed(f"Unknown {kind}: {name}")
        try:
            method = entry[0]
            arg = _set_argument(method, data.set_value) if kind == "set" else data
            value = await invoke(method, arg)
            if isinstance(value, Result):
                return value
            if kind in ("operation", "set"):
                return Result.success(True if value is None else value)
            if value is None:
                value = Finish.success()
            if not isinstance(value, Finish):
                return Result.failed("Expected Finish")
            return Result.success(value)
        except Exception as exc:
            return Result.failed(f"{kind} {name}: {exc}")

    async def execute_operation(self, data):
        return await self._dispatch("operation", data.operation_name, data)

    async def execute_enter_exit(self, data):
        return await self._dispatch("enterAndExit", data.enter_or_exit_name, data)

    async def execute_set(self, items):
        if not items:
            return Result.failed("Empty settings")
        for item in items:
            result = await self._dispatch("set", item.set_name, item)
            if not result.is_success:
                return result
            if result.data is False:
                return Result.failed(f"Setting rejected: {item.set_name}")
        return Result.success(True)

    async def get_status(self):
        if not self.is_initialized:
            return Result.failed("Device not initialized")
        values = []
        for name, (method, _) in self._registry.methods["get"].items():
            try:
                value = await invoke(method)
                text = "" if value is None else str(value)
            except Exception as exc:
                text = f"Error: {exc}"
            values.append(GetReturn(name, text))
        return Result.success(values)
