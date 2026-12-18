import asyncio
import json
import pytest
from ciai_controller_sdk.declarations import (
    device_driver, device_function, device_operation, device_get, device_set,
    device_nest, device_enter_exit,
)
from ciai_controller_sdk.driver import DeviceDriverBase
from ciai_controller_sdk.models import FunctionData, OperationData, SetData, Finish, Result, EquipmentNest


@device_driver("测试", name_en="Demo")
class Demo(DeviceDriverBase):
    n = 0

    @device_function("run", form_json=[{"name": "x"}])
    async def run(self, data: FunctionData):
        self.report_progress(0.5)
        assert self.current_execution.instruction_id == data.instruction_id
        assert self.get_heart_beat().data.heart_beat_status == 6
        if data.function_param:
            await data.function_param.wait()
        return Finish.success()

    @device_operation("stop")
    def stop(self, data):
        return Result.success(False)

    @device_set("n")
    def set_n(self, value: int):
        self.n = value
        return value > 0

    @device_get("n")
    def get_n(self):
        return self.n

    @device_enter_exit("gate")
    def gate(self, data):
        return Finish.success()

    @device_nest(order=1)
    def nest(self):
        return EquipmentNest("A")

    def get_dynamic_equipment_nests(self):
        return [EquipmentNest("B")]


def test_info():
    info = Demo().get_register_info().data
    assert info["basicInfo"]["canE_Stop"] == 1
    adv = info["advancedInfo"]
    assert [n["nestName"] for n in adv["equipmentNests"]] == ["A", "B"]
    assert json.loads(adv["equipmentFunctions"][0]["functionFormJsonStructure"]) == [{"name":"x"}]
    assert adv["equipmentEnterAndExit"]["enterAndExitName"] == "gate"


@pytest.mark.parametrize("dec", [device_function("run"), device_get("bad"),
                                 device_function("bad", form_json="{"), device_enter_exit("other")])
def test_bad_declaration(dec):
    class Bad(Demo):
        @dec
        def other(self, data):
            pass
    with pytest.raises(ValueError):
        Bad()


def test_execution():
    async def run():
        d = Demo()
        assert not (await d.get_status()).is_success
        assert await d.initialize()
        events = []
        d.event_handlers.append(events.append)
        assert (await d.execute_function(FunctionData("run", "1"))).is_success
        assert events[0].instruction_id == "1" and events[0].progress == 0.5
        assert d.current_execution is None
        assert d.get_heart_beat().data.heart_beat_status == 0
        assert (await d.execute_operation(OperationData("stop"))).data is False
        assert not (await d.execute_set([SetData("n", "0")])).is_success
        assert (await d.execute_set([SetData("n", "42")])).is_success
        assert d.n == 42 and (await d.get_status()).data[0].get_value == "42"
        assert not (await d.execute_function(FunctionData("unknown"))).is_success
        await d.disconnect()
    asyncio.run(run())
