"""Preflight checks run without opening ports, spawning adapters or invoking factories."""
from __future__ import annotations

import math
import threading
from pathlib import Path
from urllib.parse import urlsplit


def _key(value):
    return value.strip().casefold() if isinstance(value, str) else ""


def effective_max_concurrency(config: dict) -> int:
    if _key(config.get("type")) in {"tcp", "serial", "modbus", "modbus-tcp", "modbus-rtu"}:
        return 1
    return config.get("maxConcurrency", 1)


def _integer(config, field, minimum=1):
    value = config.get(field, minimum)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")


def _common(config):
    if not _key(config.get("name", "default")):
        raise ValueError("name must not be blank")
    for field in ("timeoutMs", "readTimeoutMs", "writeTimeoutMs", "connectTimeoutMs",
                  "resourceWaitTimeoutMs", "maxConcurrency"):
        _integer(config, field)
    for field in ("retryCount", "retryDelayMs"):
        _integer(config, field, 0)
    factor = config.get("retryBackoff", 2)
    if type(factor) not in (int, float) or not math.isfinite(factor) or factor < 1:
        raise ValueError("retryBackoff must be a finite number >= 1")
    for field in ("default", "required", "connectOnStart", "dtrEnable", "rtsEnable",
                  "discardInputBeforeWrite"):
        if field in config and type(config[field]) is not bool:
            raise ValueError(f"{field} must be boolean")
    if not isinstance(config.get("resourceGroup", ""), str):
        raise ValueError("resourceGroup must be a string")
    for field in ("headers", "environment"):
        pairs = config.get(field, {})
        if not isinstance(pairs, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in pairs.items()):
            raise ValueError(f"{field} must map strings to strings")


def validate_tcp(config):
    if not _key(config.get("host")):
        raise ValueError("host is required")
    _integer(config, "port")
    if config.get("port", 0) not in range(1, 65536):
        raise ValueError("port must be between 1 and 65535")


def validate_http(config):
    url = config.get("baseUrl")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in ("http", "https") and parsed.hostname and
                not any(c.isspace() for c in url) and parsed.port != 0):
            return
    except (TypeError, ValueError, AttributeError):
        pass
    raise ValueError("baseUrl must be a valid HTTP or HTTPS URL")


PARITY = {"none": "N", "even": "E", "odd": "O", "mark": "M", "space": "S"}
ENCODINGS = {"utf-8": "utf-8", "utf8": "utf-8", "ascii": "ascii", "latin1": "latin1",
             "iso-8859-1": "latin1", "unicode": "utf-16-le", "utf16": "utf-16-le",
             "utf-16": "utf-16-le"}
SOFTWARE = {"xonxoff", "xon/xoff", "software", "both", "rtscts+xonxoff"}
HARDWARE = {"rtscts", "rts/cts", "hardware", "both", "rtscts+xonxoff"}


def validate_serial(config):
    if not _key(config.get("serialPort", config.get("port"))):
        raise ValueError("serialPort is required")
    _integer(config, "baudRate")
    _integer(config, "dataBits", 5)
    if config.get("dataBits", 8) > 8:
        raise ValueError("dataBits must be between 5 and 8")
    if type(config.get("stopBits")) is bool or config.get("stopBits", 1) not in (1, 1.5, 2):
        raise ValueError("stopBits must be 1, 1.5 or 2")
    for field, options in (("parity", PARITY), ("encoding", ENCODINGS),
                           ("flowControl", SOFTWARE | HARDWARE | {"none"})):
        if field in config and _key(config[field]) not in options:
            raise ValueError(f"{field} is unsupported")


def validate_process(config):
    executable = config.get("executable")
    if not _key(executable):
        raise ValueError("executable is required")
    if ("/" in executable or "\\" in executable) and not Path(executable).is_file():
        raise ValueError("executable does not exist")
    directory = config.get("workingDirectory")
    if directory is not None and (not isinstance(directory, str) or not Path(directory).is_dir()):
        raise ValueError("workingDirectory does not exist")
    args = config.get("arguments", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("arguments must be a list of strings")
    if _key(config.get("architecture", "auto")) not in ("auto", "x86", "x64", "arm64"):
        raise ValueError("architecture must be auto, x86, x64 or arm64")
    if _key(config.get("apartmentState", "mta")) not in ("sta", "mta"):
        raise ValueError("apartmentState must be STA or MTA")
    _integer(config, "shutdownTimeoutMs")


class CommunicationProviderRegistry:
    """Register a synchronous factory and optional no-I/O validator before startup."""
    _providers = {}
    _lock = threading.Lock()

    @classmethod
    def register(cls, type_name, factory, validator=None, *, replace=False):
        key = _key(type_name)
        if not key or not callable(factory) or (validator is not None and not callable(validator)):
            raise ValueError("Expected type name and callable provider")
        with cls._lock:
            if not replace and key in cls._providers:
                raise ValueError(f"Provider already registered: {key}")
            cls._providers[key] = factory, validator

    @classmethod
    def is_registered(cls, type_name):
        return _key(type_name) in cls._providers

    @classmethod
    def validate(cls, config):
        key = _key(config.get("type"))
        if key not in cls._providers:
            raise ValueError(f"type is not registered: {key}")
        factory, validator = cls._providers[key]
        _common(config)
        if validator is not None:
            validator(config)
        return factory

    @classmethod
    def create(cls, config):
        factory = cls.validate(config)
        return factory(config)


def single_config(device):
    kind = _key(device.get("communicationType"))
    if kind == "dll":
        return None
    if kind not in ("http", "serial", "tcp"):
        raise ValueError("communicationType must be TCP, Serial, HTTP or DLL")
    config = dict(device.get(kind, {}), name="default", type=kind)
    config.setdefault("timeoutMs", 30000 if kind == "http" else 5000)
    config["resourceWaitTimeoutMs"] = device.get("deviceCallTimeoutMs", 30000)
    config["maxConcurrency"] = device.get("deviceCallResources", 1)
    return config


class CommunicationFactory:
    """Legacy single-connection YAML, with no communication object for DLL."""
    @staticmethod
    def create(device):
        config = single_config(device)
        return None if config is None else CommunicationProviderRegistry.create(config)
