"""Protocol simulator: deterministic synthetic values, never controls an instrument."""
import asyncio
from datetime import datetime
import json
from pathlib import Path

from ciai_controller_sdk import (
    DeviceDriverBase, EquipmentNest, Finish, FunctionData, ResultOutput, device_driver,
    device_enter_exit, device_function, device_get, device_nest, device_operation,
    device_set, run_driver,
)


def number(name, label, default):
    return {"key": name, "description": {"label": label, "type": "int", "default": default}}


def choice(name, label, *options):
    return {"key": name, "description": {"label": label, "type": "select", "options": options}}


plate = choice("plateType", "板类型", "96", "384")


@device_driver("酶标仪（模拟）", name_en="MicroplateReader", model="Spark", manufacturer="Tecan")
class SparkDriver(DeviceDriverBase):
    loaded = False
    temperature = 25.0
    state = "idle"

    @device_function("absorbance", "吸光度测量", "Absorbance", form_json={"nest": [
        number("wavelength", "波长(nm)", 450),
        choice("readMode", "读取模式", "normal", "fast", "precise"), plate]})
    async def absorbance(self, data: FunctionData):
        return await self._simulate(data, wavelength=450, readMode="normal", plateType="96")

    @device_function("fluorescence", "荧光测量", "Fluorescence", form_json={"nest": [
        number("excitation", "激发波长(nm)", 485), number("emission", "发射波长(nm)", 535),
        choice("gain", "增益", "auto", "low", "medium", "high"), plate]})
    async def fluorescence(self, data: FunctionData):
        return await self._simulate(data, excitation=485, emission=535, gain="auto", plateType="96")

    @device_function("shaking", "振荡", "Shaking", form_json={"nest": [
        number("duration", "持续时间(秒)", 30), choice("intensity", "强度", "low", "medium", "high"),
        choice("mode", "模式", "linear", "orbital")]})
    async def shaking(self, data: FunctionData):
        return await self._simulate(data, duration=30, intensity="medium", mode="orbital")

    async def _simulate(self, data, **defaults):
        args = {} if data.function_param is None else data.require_param()
        params = {k: args.get(k, v) for k, v in defaults.items()}
        self.state = data.function_name
        try:
            self.report_progress(0, "模拟开始")
            await asyncio.sleep(.05)
            self.current_execution.check_cancelled()
            outputs = [ResultOutput(k, str(v)) for k, v in params.items()]
            if "plateType" in params:
                size = str(params["plateType"])
                if size not in ("96", "384"):
                    return Finish.error("Unsupported simulated plate")
                width = 12 if size == "96" else 24
                wells = {f"{chr(65 + i // width)}{1 + i % width}": i / 1000 for i in range(int(size))}
                outputs.append(ResultOutput("measurementData", json.dumps(dict(params, wells=wells))))
                outputs.append(ResultOutput("timestamp", datetime.now().isoformat(timespec="seconds")))
            else:
                outputs.append(ResultOutput("actualDuration", str(params["duration"])))
            self.report_progress(1, "模拟结束")
            return Finish.success(outputs)
        finally:
            self.state = "idle"

    @device_operation("plate_in", "入板", "Plate In")
    async def plate_in(self, data):
        if self.loaded or self.state != "idle":
            return False
        self.loaded = True
        return True

    @device_operation("plate_out", "出板", "Plate Out")
    async def plate_out(self, data):
        if not self.loaded or self.state != "idle":
            return False
        self.loaded = False
        return True

    @device_operation("self_check", "自检", "Self Check")
    def self_check(self, data):
        return self.is_initialized

    @device_operation("reset", "复位", "Reset")
    async def reset(self, data):
        if self.state != "idle":
            return False
        self.loaded = False
        self.temperature = 25.0
        return True

    @device_get("status", "当前状态")
    def status(self):
        return self.state

    @device_get("plate_loaded", "是否已载板")
    def plate_loaded(self):
        return str(self.loaded).lower()

    @device_get("temperature", "当前温度", unit="℃")
    def get_temperature(self):
        return f"{self.temperature:.1f}"

    @device_set("target_temperature", "目标温度", unit="℃")
    def set_temperature(self, value: float):
        if not 20 <= value <= 50:
            return False
        self.temperature = value
        return True

    @device_enter_exit("gate", "进出板")
    async def gate(self, data):
        action = data.require_value().get("action")
        handler = {"enter": self.plate_in, "exit": self.plate_out}.get(action)
        if not handler or not await handler(data):
            return Finish.error("Invalid action or simulated plate state")
        return Finish.success()

    @device_nest(order=1)
    def plate_reader(self):
        return EquipmentNest("PlateReader1_1", "MP96,MP384,PCR96,PCR384", "0",
                             nest_description="酶标仪功能位1-1", nest_height=100,
                             nest_coordinate="1-1", nest_column_order=1, nest_column_co=1,
                             nest_layer_co=1, type_only=1, nest_is_destination=1)


def main():
    run_driver(SparkDriver, Path(__file__).with_suffix(".yml"))


if __name__ == "__main__":
    main()
