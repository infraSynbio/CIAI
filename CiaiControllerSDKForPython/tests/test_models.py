import json
from pathlib import Path
from dataclasses import dataclass

import pytest

from ciai_controller_sdk.models import (
    FunctionData, OperationData, SetData, EnterOrExitData, Finish, Result, convert, wire,
)


def test_golden_contract():
    fixture = json.loads((Path(__file__).parents[1] / "ciai_controller_sdk/spec/fixtures/fluent-console-protocol.json").read_text("utf-8"))
    for key, cls in zip(("function", "operation", "set", "enterAndExit", "finish"),
                        (FunctionData, OperationData, SetData, EnterOrExitData, Finish)):
        actual = wire(convert(fixture[key], cls))
        assert {k: actual[k] for k in fixture[key]} == fixture[key]
    assert wire(Result.success(False)) == dict(code="message.common.success", data=False, message="Success")


@dataclass
class Params:
    row_count: int


def test_typed_parameters_and_ids():
    data = convert({"functionName": "x", "nestId": 9223372036854775807,
                    "functionParam": {"rowCount": 3},
                    "enterOrExitDataList": [{"EnterOrExitValue": {"a": 2}}]}, FunctionData)
    assert data.nest_id == "9223372036854775807"
    assert data.require_param(Params).row_count == 3
    assert data.enter_or_exit_data_list[0].enter_or_exit_value == {"a": 2}
    for value in (1.2, False, []):
        with pytest.raises(ValueError):
            convert({"nestId": value}, FunctionData)
    with pytest.raises(ValueError):
        convert([{"rowCount": True}], list[Params])
    with pytest.raises(ValueError):
        FunctionData("test").require_param(Params)
