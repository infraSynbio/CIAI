"""CIAI wire models. User-owned dictionaries keep their original keys."""
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from enum import Enum, IntEnum
import math
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints


def _key(f):
    first, *rest = f.name.split("_")
    return f.metadata.get("wire", first + "".join(x.capitalize() for x in rest))


def wire(obj):
    if is_dataclass(obj):
        return {_key(f): wire(getattr(obj, f.name)) for f in fields(obj)
                if not f.metadata.get("omit_null") or getattr(obj, f.name) is not None}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: wire(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [wire(item) for item in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


def convert(value, target_type, *, numeric_strings=False):
    """Decode typed parameters without silently truncating numbers or coercing bool to int."""
    t = target_type
    origin, args = get_origin(t), get_args(t)

    def decode(v, kind):
        return convert(v, kind, numeric_strings=numeric_strings)

    if numeric_strings and t in (float, int) and isinstance(value, str):
        value = t(value)
    if t in (Any, object, None):
        return value
    if origin in (UnionType, Union):
        for choice in args:
            try:
                return decode(value, choice)
            except ValueError:
                pass
    elif origin is list and isinstance(value, list):
        return [decode(x, args[0]) for x in value]
    elif origin is dict and isinstance(value, dict):
        return {decode(k, args[0]): decode(v, args[1]) for k, v in value.items()}
    elif is_dataclass(t) and isinstance(value, dict):
        lookup = {str(k).casefold(): v for k, v in value.items()}
        hints = get_type_hints(t)
        kwargs = {}
        for f in fields(t):
            keys = {_key(f).casefold(), f.name.casefold()} & lookup.keys()
            if not keys or not f.init:
                continue
            if len(keys) > 1:
                raise ValueError(f"Ambiguous field: {_key(f)}")
            v = lookup[keys.pop()]
            if f.metadata.get("identifier") and type(v) is int:
                v = str(v)
            try:
                kwargs[f.name] = decode(v, hints[f.name])
            except ValueError as exc:
                raise ValueError(f"{_key(f)}: {exc}") from exc
        try:
            return t(**kwargs)
        except TypeError as exc:
            raise ValueError(f"Invalid or missing fields for {t.__name__}: {exc}") from exc
    elif t is float and type(value) in (int, float):
        if math.isfinite(value):
            return float(value)
    elif type(value) is t:
        return value
    elif isinstance(t, type) and issubclass(t, Enum):
        return t(value)
    raise ValueError(f"Expected {t}")


def _required(value, t):
    if value is None:
        raise ValueError("Missing parameters")
    return convert(value, t, numeric_strings=True)


class CommonCode:
    SUCCESS = "message.common.success"
    FAILED = "message.common.failed"
    TIMEOUT = "message.common.timeout"
    UNAUTHORIZED = "message.common.unauthorized"
    SERVER_ERROR = "message.common.server.error"
    PARAMETERS_MISSING = "message.common.parameters.missing"


@dataclass
class Result:
    code: str
    message: str
    data: Any = None

    @property
    def is_success(self):
        return self.code == CommonCode.SUCCESS

    @classmethod
    def success(cls, data=None, message="Success"):
        return cls(CommonCode.SUCCESS, message, data)

    @classmethod
    def failed(cls, message="Failed", code=CommonCode.FAILED):
        return cls(code, message)

    @classmethod
    def unauthorized(cls):
        return cls.failed("Unauthorized", CommonCode.UNAUTHORIZED)

    @classmethod
    def timeout(cls):
        return cls.failed("Timeout", CommonCode.TIMEOUT)

    @classmethod
    def server_error(cls, message="Server Error"):
        return cls.failed(message, CommonCode.SERVER_ERROR)

    @classmethod
    def parameters_missing(cls, message="Parameters Missing"):
        return cls.failed(message, CommonCode.PARAMETERS_MISSING)


@dataclass
class Labware:
    labware_name: str | None = field(default=None, metadata={"wire": "LabwareName"})
    capacity: str | None = None
    capacity_row: int = 0
    capacity_column: int = 0


def _optional():
    return field(default=None, metadata={"omit_null": True})


@dataclass
class EnterOrExitData:
    enter_or_exit_name: str | None = None
    enter_or_exit_value: Any = None
    transport_type: str | None = _optional()
    instruction_id: str | None = _optional()

    def require_value(self, t=dict):
        return _required(self.enter_or_exit_value, t)


@dataclass
class FunctionData:
    function_name: str = ""
    instruction_id: str | None = None
    nest_id: str | None = field(default=None, metadata={"identifier": True})
    function_param: Any = None
    labware_info: Labware | None = None
    equipment_name: str | None = None
    user_id: str | None = None
    task_id: str | None = None
    task_name: str | None = _optional()
    cell_id: str | None = _optional()
    enter_or_exit_data_list: list[EnterOrExitData] | None = _optional()

    def require_param(self, t=dict):
        return _required(self.function_param, t)


@dataclass
class OperationData:
    operation_name: str = ""
    operation_param: Any = None

    def require_param(self, t=dict):
        return _required(self.operation_param, t)


@dataclass
class SetData:
    set_name: str
    set_value: str | None = None


@dataclass
class GetReturn:
    get_name: str
    get_value: str


@dataclass
class ResultOutput:
    name: str
    result_data: Any


@dataclass
class Finish:
    completion: str
    error_msg: str | None = None
    instruction_id: str | None = None
    nest_id: str | None = None
    result_output: list[ResultOutput] | None = None
    execution_id: str | None = _optional()

    @classmethod
    def success(cls, result_output=None):
        return cls("finish", result_output=result_output)

    @classmethod
    def error(cls, message):
        return cls("error", message)


class HeartBeatStatus(IntEnum):
    NORMAL = 0
    DRIVER_ABNORMAL = 1
    DRIVER_OVERTIME = 2
    EQUIPMENT_ABNORMAL = 3
    EQUIPMENT_ERROR = 4
    EQUIPMENT_OVERTIME = 5
    MONITORING = 6


@dataclass
class HeartBeatInfo:
    heart_beat_status: HeartBeatStatus
    heart_beat_time: datetime = field(default_factory=datetime.now)


@dataclass
class DriverEvent:
    type: str
    instruction_id: str | None = None
    nest_id: str | None = None
    progress: float | None = None
    message: str | None = None
    data: Any = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class EquipmentNest:
    nest_name: str
    labware_type: str = ""
    nest_postures: str = ""
    post_enter_form_json_structure: str = ""
    pre_enter_form_json_structure: str = ""
    post_exit_form_json_structure: str = ""
    pre_exit_form_json_structure: str = ""
    nest_accessibility: int = 1
    nest_description: str = ""
    nest_height: float = 0
    nest_coordinate: str = ""
    nest_column_order: int = 0
    nest_column_co: int | None = None
    nest_layer_co: int | None = None
    type_only: int = 0
    nest_is_destination: int = 0
    transition_nest: str = ""
