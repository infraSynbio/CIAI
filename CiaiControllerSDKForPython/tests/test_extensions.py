import asyncio

from ciai_controller_sdk import (FunctionData, Result, CommonCode, device_function, convert)
from test_core import Demo
from test_models import Params


def test_results_and_numeric_string_parameters():
    assert Result.timeout().code == CommonCode.TIMEOUT
    assert Result.parameters_missing().code == CommonCode.PARAMETERS_MISSING
    assert Result.server_error().code == CommonCode.SERVER_ERROR
    assert Result.unauthorized().code == CommonCode.UNAUTHORIZED
    assert FunctionData("m", function_param={"rowCount":"5"}).require_param(Params) == Params(5)


def test_cancel_and_timeout():
    class Device(Demo):
        @device_function("slow")
        async def slow(self, data):
            self.report_progress(.1)
            self.current_execution.check_cancelled()

    async def run():
        d = Device()
        await d.initialize()
        d.event_handlers.append(lambda event: d.cancel_instruction(event.instruction_id))
        result = await d.execute_function(FunctionData("slow", "i"))
        assert not result.is_success and "cancelled" in result.message
        assert not d.cancel_instruction("i")
        gate = asyncio.Event()
        task = asyncio.create_task(d.execute_device_call(gate.wait))
        await asyncio.sleep(.01)
        try:
            await d.execute_device_call(lambda: 1, timeout=.02)
            assert False, "Timeout expected"
        except asyncio.TimeoutError:
            pass
        gate.set()
        await task
        assert await d.execute_device_call(lambda: 2) == 2
        await d.disconnect()
    asyncio.run(run())
