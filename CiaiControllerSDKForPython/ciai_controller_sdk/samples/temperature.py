"""Minimal example with typed parameters and synchronous handlers."""
from dataclasses import dataclass
from pathlib import Path
from ciai_controller_sdk import (DeviceDriverBase, Finish, ResultOutput, device_driver,
                                 device_function, device_get, run_driver)


@dataclass
class Label:
    sample_name: str


@device_driver("温度模拟器")
class TemperatureDriver(DeviceDriverBase):
    @device_get("temperature", "温度", unit="℃")
    def temperature(self):
        return self.configuration.get_extra_setting("temperature", 25.0, float)

    @device_function("read", "读取模拟温度")
    def read(self, data):
        label = data.require_param(Label)
        return Finish.success([ResultOutput(label.sample_name, self.temperature())])


if __name__ == "__main__":
    run_driver(TemperatureDriver, Path(__file__).with_suffix(".yml"))
