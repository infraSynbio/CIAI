"""Hardware-free application.yml loading and diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import yaml


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_SERVER = dict(host="localhost", port=8080, useHttps=False, maxConcurrentRequests=100,
               maxRequestBodyBytes=1048576, functionQueueCapacity=100,
               idempotencyCapacity=10000, shutdownTimeoutMs=30000,
               allowReplaceCertificateBinding=False)
_DURABLE = dict(enabled=False, directory="./callback-outbox", maxRecords=10000,
                maxAttempts=10, retryDelayMs=1000, maxRetryDelayMs=300000,
                retryUntilAcknowledged=False)
_DEVICE_FIELDS = {"deviceId", "communicationType", "deviceCallResources", "deviceCallTimeoutMs",
                  "connections", "settings", "tcp", "http", "serial"}


class _Loader(yaml.SafeLoader):
    """Expand scalar data only. Secrets cannot inject YAML syntax."""

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError(f"YAML: duplicate key near line {node.start_mark.line + 1}")
        return result

    def construct_scalar(self, node):
        def replace(match):
            value = os.environ.get(match[1], match[2])
            if value is None:
                raise ValueError(f"YAML line {node.start_mark.line + 1}: missing environment variable {match[1]}")
            return value

        value = super().construct_scalar(node)
        if not isinstance(value, str) or not _ENV.search(value):
            return value
        expanded = _ENV.sub(replace, value)
        if not node.style and _ENV.fullmatch(value):
            if expanded.lower() in ("true", "false"):
                return expanded.lower() == "true"
            if re.fullmatch(r"-?[0-9]{1,18}", expanded):
                return int(expanded)
        return expanded


@dataclass(frozen=True)
class ConfigurationValidationReport:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def is_valid(self):
        return not self.errors

    @property
    def has_warnings(self):
        return bool(self.warnings)

    def throw_if_invalid(self):
        if self.errors:
            raise ValueError("\n".join(self.errors))


class DeviceConfiguration(dict):
    def __init__(self, *args, configuration_directory=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.configuration_directory = Path(configuration_directory or ".").resolve()

    def resolve_path(self, value):
        if not value or not str(value).strip():
            return value
        return str((self.configuration_directory / value).resolve())

    def get_extra_setting(self, key, default=None, target_type=None):
        current = {k: v for k, v in self.items() if k not in _DEVICE_FIELDS}
        current.update(self.get("settings", {}))
        for part in key.split("."):
            if not isinstance(current, dict):
                return default
            current = next((v for k, v in current.items() if str(k).casefold() == part.casefold()), None)
            if current is None:
                return default
        if target_type is None:
            return current
        from .models import convert
        try:
            return convert(current, target_type)
        except (ValueError, TypeError):
            raise ValueError(f"device.settings.{key}: incompatible type") from None

    def get_required_extra_setting(self, key, target_type=None):
        value = self.get_extra_setting(key, target_type=target_type)
        if value is None:
            raise ValueError(f"device.settings.{key}: required")
        return value


def _mapping(value, path, errors):
    if not isinstance(value, dict) or not all(isinstance(k, str) and k.strip() for k in value):
        errors.append(f"{path}: expected an object with non-empty string keys")
        return {}
    return dict(value)


def _integer(value, path, errors, minimum=1, maximum=2147483647):
    if type(value) is not int or not minimum <= value <= maximum:
        errors.append(f"{path}: expected integer in {minimum}..{maximum}")
        return False
    return True


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _section(root, name, path, defaults, errors, extra=()):
    data = _mapping(root.get(name, {}), path, errors)
    for k in data.keys() - defaults.keys() - set(extra):
        errors.append(f"{path}.{k}: unknown field")
    data = defaults | data
    for k, default in defaults.items():
        if type(default) is bool and type(data[k]) is not bool:
            errors.append(f"{path}.{k}: expected boolean")
        if isinstance(default, str) and not _text(data[k]):
            errors.append(f"{path}.{k}: expected non-empty string")
    root[name] = data
    return data


def _server(cfg, device, errors):
    error_count = len(errors)
    server = _section(cfg, "server", "server", _SERVER, errors,
                      ("certificate", "trustStore", "clientAuth", "ssl"))
    for k, v in _SERVER.items():
        if type(v) is int:
            _integer(server[k], f"server.{k}", errors, maximum=65535 if k == "port" else 2147483647)
    auth = _section(server, "clientAuth", "server.clientAuth",
                    dict(enabled="clientAuth" in server, mode="need" if "clientAuth" in server else "none"),
                    errors, ("trustedThumbprints", "trustedIssuers"))
    if str(auth["mode"]).lower() not in ("need", "want", "none"):
        errors.append("server.clientAuth.mode: expected none, want or need")
    _section(server, "ssl", "server.ssl", dict(protocol="TLSv1.2"), errors, ("enabledProtocols", "ciphers"))
    for name in ("certificate", "trustStore"):
        if name in server:
            entry = _section(server, name, f"server.{name}", dict(type="PKCS12"), errors,
                             ("path", "password", "alias"))
            if _text(entry.get("path")):
                entry["path"] = device.resolve_path(entry["path"])
            else:
                errors.append(f"server.{name}.path: required")
    if server["useHttps"] and len(errors) == error_count:
        from .tls import build_ssl_context
        try:
            build_ssl_context(server)
        except ValueError as exc:
            errors.append(str(exc))


def _callback(cfg, device, errors):
    cb = _section(cfg, "callback", "callback", dict(enabled=False, timeoutMs=30000), errors,
                  ("url", "durable"))
    _integer(cb["timeoutMs"], "callback.timeoutMs", errors)
    if cb["enabled"] or cb.get("url"):
        url = cb.get("url")
        try:
            if not _text(url) or re.search(r"\s", url):
                raise ValueError
            uri = urlsplit(url)
            if uri.scheme not in ("http", "https") or not uri.hostname or uri.port == 0:
                raise ValueError
        except ValueError:
            errors.append("callback.url: expected absolute HTTP(S) URL")
    d = _section(cb, "durable", "callback.durable", _DURABLE, errors)
    if _text(d["directory"]):
        d["directory"] = device.resolve_path(d["directory"])
    if d["enabled"]:
        if not cb["enabled"]:
            errors.append("callback.enabled: required for durable delivery")
        if not _text(device.get("deviceId")):
            errors.append("device.deviceId: required for durable delivery")
    _integer(d["maxRecords"], "callback.durable.maxRecords", errors, 1, 1000000)
    _integer(d["maxAttempts"], "callback.durable.maxAttempts", errors, 1, 100)
    if _integer(d["retryDelayMs"], "callback.durable.retryDelayMs", errors, 100, 86400000):
        _integer(d["maxRetryDelayMs"], "callback.durable.maxRetryDelayMs", errors, d["retryDelayMs"], 86400000)


def _validate_provider(connection, path, errors):
    from .communication import CommunicationProviderRegistry
    try:
        CommunicationProviderRegistry.validate(connection)
    except (ValueError, TypeError, KeyError) as exc:
        # Never echo configuration values from a third-party provider.
        field = str(exc).split(" ", 1)[0]
        if field in connection or field in ("host", "port", "baseUrl", "type", "serialPort", "executable"):
            path += "." + field
        errors.append(f"{path}: invalid connection configuration")


def _connections(device, errors, warnings):
    kind = str(device.get("communicationType", "")).lower()
    if "communicationType" in device and kind not in ("tcp", "http", "serial", "dll"):
        errors.append("device.communicationType: expected TCP, HTTP, Serial or DLL")
    if "connections" not in device:
        if not kind:
            errors.append("device.communicationType: required without connections")
        if kind in ("tcp", "http", "serial"):
            path = "device." + kind
            data = _mapping(device.get(kind), path, errors)
            timeout = data.setdefault("timeoutMs", 30000 if kind == "http" else 5000)
            _integer(timeout, path + ".timeoutMs", errors)
            device[kind] = data
            conn = dict(data, name="default", type=kind)
            if kind == "serial":
                conn["serialPort"] = conn.pop("port", None)
            for field in ("connectTimeoutMs", "readTimeoutMs", "writeTimeoutMs"):
                conn.setdefault(field, timeout)
            _validate_provider(conn, path, errors)
        return

    from .communication import effective_max_concurrency
    connections = _mapping(device["connections"], "device.connections", errors)
    device["connections"] = connections
    if not connections or len({k.casefold() for k in connections}) != len(connections):
        errors.append("device.connections: expected at least one unique connection name")
    groups = {}
    defaults = 0
    for name, value in connections.items():
        path = "device.connections." + name
        c = connections[name] = _mapping(value, path, errors)
        for field in ("required", "default", "connectOnStart"):
            if type(c.setdefault(field, field != "default")) is not bool:
                errors.append(f"{path}.{field}: expected boolean")
        defaults += c["default"] is True
        if _text(c.get("workingDirectory")):
            c["workingDirectory"] = device.resolve_path(c["workingDirectory"])
        exe = c.get("executable")
        if _text(exe):
            if "/" in exe or "\\" in exe:
                c["executable"] = device.resolve_path(exe)
            elif _text(c.get("workingDirectory")):
                candidate = Path(c["workingDirectory"]) / exe
                if candidate.is_file():
                    c["executable"] = str(candidate)
        _validate_provider(dict(c, name=name), path, errors)
        if not _integer(c.setdefault("maxConcurrency", 1), path + ".maxConcurrency", errors):
            continue
        if not _text(c.get("type")):
            continue
        limit = effective_max_concurrency(c)
        if limit == 1 and c["maxConcurrency"] > 1:
            warnings.append(f"{path}.maxConcurrency: single-channel protocol always uses 1")
        group = c.get("resourceGroup", "")
        if not isinstance(group, str):
            errors.append(f"{path}.resourceGroup: expected string")
        elif group.strip() and groups.setdefault(group.strip().casefold(), limit) != limit:
            errors.append(f"{path}.maxConcurrency: inconsistent resourceGroup limit")
    if defaults > 1:
        errors.append("device.connections: only one default allowed")


def _read(path):
    errors, warnings = [], []
    try:
        path = Path(path).resolve()
        raw = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_Loader)
        cfg = _mapping(raw, "YAML", errors)
        for name in cfg.keys() - {"server", "device", "callback"}:
            errors.append(f"{name}: unknown section")
        device = cfg["device"] = DeviceConfiguration(_mapping(cfg.get("device"), "device", errors),
                                                     configuration_directory=path.parent)
        device["settings"] = _mapping(device.get("settings", {}), "device.settings", errors)
        for k in device.keys() - _DEVICE_FIELDS:
            device["settings"].setdefault(k, device[k])
        _server(cfg, device, errors)
        _callback(cfg, device, errors)
        if not _text(device.get("deviceId")):
            warnings.append("device.deviceId: stable identifier recommended")
        for field, default in (("deviceCallResources", 1), ("deviceCallTimeoutMs", 30000)):
            _integer(device.setdefault(field, default), "device." + field, errors)
        _connections(device, errors, warnings)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        errors.append("YAML: invalid syntax" + (f" at line {mark.line + 1}" if mark else ""))
    except (OSError, RecursionError, UnicodeError, RuntimeError):
        errors.append("YAML: cannot read configuration or resolve paths")
    except ValueError as exc:
        errors.append(str(exc) if str(exc).startswith("YAML") else "YAML: invalid value")
    return (None if errors else cfg), ConfigurationValidationReport(tuple(errors), tuple(warnings))


def load_config(path="application.yml") -> dict:
    config, report = _read(path)
    report.throw_if_invalid()
    return config


def validate_config(path="application.yml") -> ConfigurationValidationReport:
    return _read(path)[1]
