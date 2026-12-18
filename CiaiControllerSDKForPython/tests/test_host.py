import asyncio
import aiohttp
import aiohttp.test_utils
from aiohttp import web

from ciai_controller_sdk.host import DriverHost
from ciai_controller_sdk.models import Finish
from test_core import Demo, device_function


class Sim(Demo):
    def __init__(self, config):
        super().__init__(config)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.phases = []
        self.count = 0

    def on_function_execution_observed(self, observation):
        self.phases.append(observation.phase)

    @device_function("act")
    async def act(self, data):
        self.count += 1
        self.started.set()
        await self.release.wait()
        if data.function_param == "warn":
            await self.report_function_warning("attention")
        if data.function_param == "fail":
            raise ValueError("bad")
        return Finish.success()


def cfg(**options):
    return {"device": {"deviceId": "sim", "communicationType": "DLL"},
            "server": {"host": "127.0.0.1", "port": 0, **options}}


def job(i):
    return {"functionName": "act", "instructionId": str(i)}


def test_http():
    async def run():
        async with DriverHost(Sim, cfg(functionQueueCapacity=1, maxRequestBodyBytes=120)) as h:
            async with aiohttp.ClientSession(h.url) as c:
                for url in ("/Get", "/Info", "/HeartBeat"):
                    assert (await (await c.get(url)).json())["code"] == "message.common.success"
                assert (await c.get("/info")).status == 404
                assert (await c.get("/Function")).status == 405
                for bad in (None, "{}", "{"):
                    assert (await c.post("/Function", data=bad)).status == 400
                assert (await c.post("/Function", data="x"*121)).status == 413
                assert (await c.post("/Set", json=[])).status == 400
                await c.post("/Set", json=[{"setName":"n","setValue":"8"}])
                assert h.driver.n == 8
                for path, body in [("/Operation", {"operationName":"stop"}),
                                   ("/EnterAndExit", {"enterOrExitName":"gate"})]:
                    assert (await (await c.post(path, json=body)).json())["code"].endswith(".success")
                assert (await c.post("/Function", json=job(1))).status == 200
                await asyncio.wait_for(h.driver.started.wait(), 2)
                assert not await h.try_enter_maintenance(lambda: True)
                assert (await c.post("/Function", json=job(2))).status == 200
                assert (await c.post("/Function", json=job(3))).status == 429
                h.driver.release.set()
                await h.wait_idle()
                for n in (1, 2, 3):
                    assert (await c.post("/Function", json=job(n))).status == 200
                await h.wait_idle()
                assert h.driver.count == 3
                assert h.driver.phases.count("Completed") == 3
                assert await h.try_enter_maintenance(lambda: True)
                assert (await c.get("/Get")).status == 503
    asyncio.run(run())


def test_idle_only():
    async def run():
        async with DriverHost(Sim, cfg()) as h:
            h.driver.requires_idle_function_admission = True
            async with aiohttp.ClientSession(h.url) as c:
                assert (await c.post("/Function", json=job(1))).status == 200
                assert (await c.post("/Function", json=job(1))).status == 429
                h.driver.release.set()
                await h.wait_idle()
                assert (await c.post("/Function", json=job(1))).status == 200
                await h.wait_idle()
                assert h.driver.count == 2
    asyncio.run(run())


def test_real_restart(tmp_path):
    async def run():
        received = []
        acknowledge = False
        async def endpoint(request):
            received.append(await request.json())
            return web.Response(status=204 if acknowledge else 503)
        app = web.Application()
        app.router.add_post("/finish", endpoint)
        async with aiohttp.test_utils.TestServer(app) as receiver:
            settings = cfg()
            settings["callback"] = dict(enabled=True, url=str(receiver.make_url("/finish")),
                durable=dict(enabled=True, directory=str(tmp_path), retryUntilAcknowledged=True,
                             maxAttempts=1, retryDelayMs=100, maxRetryDelayMs=100))
            async with DriverHost(Sim, settings) as h:
                h.driver.release.set()
                async with aiohttp.ClientSession(h.url) as c:
                    assert (await c.post("/Function", json={"functionName":"act"})).status == 400
                    assert (await c.post("/Function", json=dict(job(1), functionParam="warn"))).status == 200
                await h.wait_idle()
                for _ in range(100):
                    if len(received) >= 3:
                        break
                    await asyncio.sleep(.02)
                assert [x["completion"] for x in received[:3]] == ["warn", "finish", "finish"]
            acknowledge = True
            async with DriverHost(Sim, settings) as h:
                async with aiohttp.ClientSession(h.url) as c:
                    assert (await c.post("/Function", json=job(1))).status == 200
                for _ in range(100):
                    if h.callbacks.snapshot()[0]["state"] == "sent":
                        break
                    await asyncio.sleep(.02)
                assert h.callbacks.snapshot()[0]["state"] == "sent"
                assert h.driver.count == 0
                assert received[-1]["instructionId"] == "1"
    asyncio.run(run())
