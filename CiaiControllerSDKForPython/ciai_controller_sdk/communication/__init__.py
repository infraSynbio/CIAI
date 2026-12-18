"""Async transports for single and named CIAI device connections."""
from .http import HttpCommunication
from .manager import ConnectionManager
from .registry import (
    CommunicationFactory, CommunicationProviderRegistry, effective_max_concurrency,
    validate_http, validate_process, validate_serial, validate_tcp,
)
from .streams import ProcessCommunication, SerialCommunication, TcpCommunication

CommunicationProviderRegistry.register("tcp", TcpCommunication, validate_tcp)
CommunicationProviderRegistry.register("serial", SerialCommunication, validate_serial)
for _name in ("http", "https"):
    CommunicationProviderRegistry.register(_name, HttpCommunication, validate_http)
for _name in ("process", "legacy-process", "dll-process"):
    CommunicationProviderRegistry.register(_name, ProcessCommunication, validate_process)

__all__ = [
    "CommunicationFactory", "CommunicationProviderRegistry", "ConnectionManager",
    "HttpCommunication", "ProcessCommunication", "SerialCommunication", "TcpCommunication",
    "effective_max_concurrency",
]
