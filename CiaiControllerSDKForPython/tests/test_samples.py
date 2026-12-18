import asyncio
import json
from pathlib import Path

import aiohttp
import yaml

from ciai_controller_sdk import DriverHost, FunctionData, SetData, EnterOrExitData, validate_config
from ciai_controller_sdk.samples.spark import SparkDriver
from ciai_controller_sdk.samples.temperature import TemperatureDriver


package = Path(__file__).parents[1] / "ciai_controller_sdk"


def test_examples():
    async def run():
        for name, cls in [("spark", SparkDriver), ("temperature", TemperatureDriver)]:
            cfg = package / "samples" / (name + ".yml")
            assert validate_config(cfg).is_valid
            host = DriverHost(cls, cfg)
            host.server["port"] = 0
            async with host as h, aiohttp.ClientSession(h.url) as c:
                info = (await (await c.get("/Info")).json())["data"]
                assert info["basicInfo"]["equipmentIcon"].startswith("data:image/png;base64,")
                assert info["advancedInfo"]["equipmentFunctions"]
                assert (await c.get("/HeartBeat")).status == 200
        assert validate_config(package / "samples/durable.yml").is_valid
    asyncio.run(run())


def test_spark():
    async def run():
        d = SparkDriver()
        await d.initialize()
        try:
            for action in ["enter", "exit"]:
                r = await d.execute_enter_exit(EnterOrExitData("gate", {"action":action}))
                assert r.data.completion == "finish"
            assert (await d.execute_set([SetData("target_temperature", "25")])).is_success
            for name in ("absorbance", "fluorescence", "shaking"):
                result = await d.execute_function(FunctionData(name, "1", function_param={"plateType":"384"}))
                assert result.data.completion == "finish"
                outputs = {x.name: x.result_data for x in result.data.result_output}
                if name != "shaking":
                    assert len(json.loads(outputs["measurementData"])["wells"]) == 384
        finally:
            await d.disconnect()
    asyncio.run(run())


def test_packaged_api_matches_repo():
    root = package.parents[1]
    api = package / "spec/ciai-driver-api.openapi.yaml"
    document = yaml.safe_load(api.read_text("utf-8"))
    assert len(document["paths"]) == 7
    internal = root / "spec" / api.name
    if internal.is_file():
        # The SDK includes optional request extensions beyond the base contract.
        base = yaml.safe_load(internal.read_text("utf-8"))
        assert document["paths"] == base["paths"]
        for name, schema in base["components"]["schemas"].items():
            actual = document["components"]["schemas"][name]
            assert set(schema.get("properties", {})) <= set(actual.get("properties", {}))
            assert schema.get("required", []) == actual.get("required", [])
    public = root / "openapi/ciai-2.0.yaml"
    if public.is_file():
        # The public contract is OpenAPI 3.1; compare the seven paths and HTTP verbs.
        def routes(doc):
            return {(path, verb) for path, verbs in doc["paths"].items() for verb in verbs}
        assert routes(document) == routes(yaml.safe_load(public.read_text("utf-8")))


def test_delivery_demo():
    from ciai_controller_sdk.samples.delivery_demo import demo
    assert asyncio.run(demo()) == (2, 1)
