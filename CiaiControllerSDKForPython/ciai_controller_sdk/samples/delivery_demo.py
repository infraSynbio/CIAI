"""Run a complete loopback demo, with the receiver deliberately failing once."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from ciai_controller_sdk import DriverHost, load_config
from .spark import SparkDriver


async def demo():
    posts = []
    executions = []

    async def receiver(request):
        result = await request.json()
        posts.append(result)
        status = 503 if len(posts) == 1 else 204
        print(f"POST /finish: {result['instructionId']} {result['completion']} -> {status}")
        return web.Response(status=status)

    app = web.Application()
    app.router.add_post("/finish", receiver)
    async with TestServer(app) as server:
        with TemporaryDirectory() as folder:
            config = load_config(Path(__file__).with_name("durable.yml"))
            config["server"]["port"] = 0
            config["callback"]["url"] = str(server.make_url("/finish"))
            config["callback"]["durable"]["directory"] = folder
            async with DriverHost(SparkDriver, config) as host:
                host.driver.on_function_execution_observed = lambda o: executions.append(o.phase)
                async with ClientSession(host.url) as client:
                    for _ in range(2):
                        async with client.post("/Function", json={
                            "functionName": "absorbance", "instructionId": "demo-1",
                            "nestId": "1", "functionParam": {"plateType": "96"}
                        }) as response:
                            response.raise_for_status()
                            print((await response.json())["data"])
                for _ in range(200):
                    if host.callbacks.snapshot()[0]["state"] == "sent":
                        break
                    await asyncio.sleep(.05)
                else:
                    raise TimeoutError("No acknowledgement")
    counts = len(posts), executions.count("Executing")
    if counts != (2, 1) or posts[0] != posts[1] or posts[0]["completion"] != "finish":
        raise RuntimeError("Unexpected delivery or execution")
    print("Confirmed: 2 callback attempts, 1 simulated execution.")
    return counts


if __name__ == "__main__":
    asyncio.run(demo())
