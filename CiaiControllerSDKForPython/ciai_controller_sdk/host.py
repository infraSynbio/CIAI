"""Seven-route CIAI HTTP(S) host with asynchronous function admission."""
import argparse
import asyncio
import json
import logging
from pathlib import Path
import ssl

from aiohttp import web

from .callback import CallbackManager
from .config import load_config, validate_config
from .driver import Execution
from .invoke import invoke
from .models import (CommonCode, EnterOrExitData, Finish, FunctionData, OperationData,
                     Result, SetData, convert, wire)
from .tls import build_ssl_context, verify_peer

_log = logging.getLogger(__name__)
_READ = {"/Info": "get_register_info", "/Get": "get_status", "/HeartBeat": "get_heart_beat"}
_WRITE = {
    "/Function": (FunctionData, "function_name", None),
    "/Operation": (OperationData, "operation_name", "execute_operation"),
    "/Set": (list[SetData], None, "execute_set"),
    "/EnterAndExit": (EnterOrExitData, "enter_or_exit_name", "execute_enter_exit"),
}


def _response(result, status=200):
    return web.Response(status=status, content_type="application/json", charset="utf-8",
                        text=json.dumps(wire(result), ensure_ascii=False, allow_nan=False))


def _reject(status, message, code=CommonCode.FAILED):
    return _response(Result.failed(message, code), status)


def _invalid_number(value):
    raise ValueError("Non-finite number")


class DriverHost:
    """Use one instance per lifecycle. Pass a YAML path or a prevalidated mapping."""

    validate_configuration = staticmethod(validate_config)

    def __init__(self, driver_factory, config="application.yml"):
        cfg = config if isinstance(config, dict) else load_config(config)
        self.server = cfg.get("server", {})
        self.driver = driver_factory(cfg["device"])
        self.callbacks = CallbackManager(
            cfg.get("callback", {}), cfg["device"].get("deviceId"),
            idempotency_capacity=self.server.get("idempotencyCapacity", 10000),
            serialize_finish=self.driver.serialize_function_callback)
        self._queue = asyncio.Queue(self.server.get("functionQueueCapacity", 100))
        self._workers = []
        self._active = self._outstanding = 0
        self._checking = self._maintenance = self._closing = False
        self._runner = None
        self._timeout = self.server.get("shutdownTimeoutMs", 30000) / 1000

    async def start(self):
        if self._runner or self._closing:
            raise RuntimeError("Create a new host for each start")
        tls = build_ssl_context(self.server) if self.server.get("useHttps") else None
        host, port = self.server.get("host", "localhost"), self.server.get("port", 8080)
        app = web.Application(client_max_size=self.server.get("maxRequestBodyBytes", 1048576) + 1)
        app.router.add_route("*", "/{path:.*}", self._request)
        self._runner = web.AppRunner(app, shutdown_timeout=self._timeout, access_log=None)
        try:
            await self.callbacks.start()
            if self.callbacks.enabled:
                self.driver._reviews = self.callbacks.reviewed
            if not await self.driver.initialize():
                raise RuntimeError("Driver initialization failed")
            await self._runner.setup()
            self._workers = [asyncio.create_task(self._worker(), name=f"ciai-function-{i}")
                             for i in range(self.driver.driver_attribute["functionalResources"])]
            await web.TCPSite(self._runner, host, port, ssl_context=tls).start()
            port = self._runner.addresses[0][1]
            address = f"[{host}]" if ":" in host else host
            self.url = f"{'https' if tls else 'http'}://{address}:{port}"
            return self
        except BaseException:
            await self.close()
            raise

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *exc):
        await self.close()

    async def try_enter_maintenance(self, is_device_safe):
        if self._closing or self._maintenance or self._active or self._outstanding:
            return False
        self._maintenance = True
        accepted = False
        try:
            accepted = bool(await invoke(is_device_safe))
            return accepted
        finally:
            self._maintenance = accepted

    async def wait_idle(self):
        await self._queue.join()

    async def close(self):
        if self._closing:
            return
        self._closing = True
        try:
            if self._runner:
                await self._runner.cleanup()
            try:
                await asyncio.wait_for(self.wait_idle(), self._timeout)
            except asyncio.TimeoutError:
                _log.warning("Shutdown timed out; unfinished reservations require review")
        finally:
            for task in self._workers:
                task.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
            self.driver._reviews = None
            try:
                await self.driver.disconnect()
            finally:
                await self.callbacks.close()

    async def _request(self, request):
        if self._closing or self._maintenance:
            return _reject(503, "Driver in maintenance")
        if self._active >= self.server.get("maxConcurrentRequests", 100):
            return _reject(429, "Too many requests")
        self._active += 1
        try:
            if self.server.get("useHttps"):
                verify_peer(self.server, request.transport.get_extra_info("ssl_object"))
            path = request.path
            if path not in _READ and path not in _WRITE:
                return _reject(404, "Not found")
            if request.method != ("GET" if path in _READ else "POST"):
                return _reject(405, "Method not allowed")
            if path in _READ:
                return _response(await invoke(getattr(self.driver, _READ[path])))
            model, key, method = _WRITE[path]
            try:
                payload = await request.read()
                if len(payload) > self.server.get("maxRequestBodyBytes", 1048576):
                    return _reject(413, "Request body too large")
                body = json.loads(payload, parse_constant=_invalid_number)
                data = convert(body, model)
                if not data or (key and not getattr(data, key)):
                    return _reject(400, "Missing request parameters")
            except (ValueError, RecursionError, OverflowError):
                return _reject(400, "Invalid request JSON")
            if path == "/Function":
                return await self._admit(data)
            return _response(await getattr(self.driver, method)(data))
        except web.HTTPRequestEntityTooLarge:
            return _reject(413, "Request body too large")
        except ssl.SSLCertVerificationError:
            return _reject(403, "Untrusted client certificate", CommonCode.UNAUTHORIZED)
        except Exception:
            _log.exception("Request failed")
            return _reject(500, "Server Error", CommonCode.SERVER_ERROR)
        finally:
            self._active -= 1

    async def _admit(self, data):
        idle = self.driver.requires_idle_function_admission
        if idle:
            if self._checking or self._outstanding:
                return _reject(429, "Device busy; not accepted")
            self._checking = True
        try:
            if idle and not await invoke(self.driver.can_accept_function, data):
                return _reject(429, "Device not ready; not accepted")
            if self._closing:
                return _reject(503, "Driver stopping")
            ctx = Execution.create(data)
            delivery = ctx.execution_id if idle else None
            try:
                if not await self.callbacks.reserve(ctx.instruction_id, delivery):
                    return _response(Result.success("Function already accepted"))
                if self._queue.full():
                    await self.callbacks.release_unstarted(ctx.instruction_id, delivery)
                    return _reject(429, "Function queue full; not accepted")
            except ValueError:
                return _reject(400, "Durable callback requires instructionId")
            except (RuntimeError, OSError):
                return _reject(503, "Callback storage unavailable; not accepted")
            self._outstanding += 1
            self._queue.put_nowait((data, ctx, delivery))
            self.driver._observe(ctx, "Accepted")
            return _response(Result.success("Function accepted"))
        finally:
            if idle:
                self._checking = False

    async def _worker(self):
        while True:
            data, ctx, delivery = await self._queue.get()
            try:
                while not self.callbacks.is_storage_healthy:
                    if self._closing:
                        return
                    await asyncio.sleep(.25)
                finish = await self._execute(data, ctx)
                finish.instruction_id = ctx.instruction_id
                if finish.nest_id is None:
                    finish.nest_id = ctx.nest_id
                if delivery:
                    finish.execution_id = delivery
                self.driver._observe(ctx, "Completed", finish=finish)
                if not await self.callbacks.complete(wire(finish), delivery):
                    _log.warning("Callback not acknowledged: %s", ctx.execution_id)
            except Exception:
                _log.exception("Function worker failure: %s", ctx.execution_id)
            finally:
                self._outstanding -= 1
                self._queue.task_done()

    async def _execute(self, data, ctx):
        queue = asyncio.Queue(32)

        async def send_warnings():
            while (warning := await queue.get()) is not None:
                try:
                    await self.callbacks.notify(wire(warning))
                except Exception:
                    _log.exception("Warning callback failure")

        sender = asyncio.create_task(send_warnings())
        try:
            try:
                result = await self.driver._execute_observed(data, ctx, queue)
                if not result.is_success:
                    finish = Finish.error(result.message)
                elif isinstance(result.data, Finish) and result.data.completion in ("finish", "error"):
                    finish = result.data
                else:
                    finish = Finish.error("Missing terminal result")
            except Exception as exc:
                finish = Finish.error(str(exc))
            await queue.put(None)
            await sender
            return finish
        finally:
            if not sender.done():
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)


def run_driver(driver_factory, default_config="application.yml"):
    """CLI for a Python driver entry point. Validation and export never open connections."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path(default_config))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--validate", action="store_true")
    modes.add_argument("--export-info", type=Path)
    args = parser.parse_args()
    if args.validate:
        report = validate_config(args.config)
        for warning in report.warnings:
            print("Warning:", warning)
        if not report.is_valid:
            parser.error("; ".join(report.errors))
        print("Configuration OK")
        return
    host = DriverHost(driver_factory, args.config)
    if args.export_info:
        content = json.dumps(wire(host.driver.get_register_info()), ensure_ascii=False, indent=2)
        with args.export_info.open("x", encoding="utf-8") as f:
            f.write(content)
        return

    async def serve():
        async with host:
            print(f"CIAI listening at {host.url}", flush=True)
            await asyncio.Event().wait()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
