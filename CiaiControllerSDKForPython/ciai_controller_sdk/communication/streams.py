"""Serialized byte-stream transactions. Never reuse a partially consumed session."""
from __future__ import annotations

import asyncio
import contextlib
import os
import struct

from .registry import ENCODINGS, HARDWARE, PARITY, SOFTWARE, _key

_MAX_FRAME = 1024 * 1024


class _Channel:
    def __init__(self, config: dict):
        self.config = config
        self._lock = asyncio.Lock()
        self._read_timeout = config.get("readTimeoutMs", config.get("timeoutMs", 10000)) / 1000
        self._write_timeout = config.get("writeTimeoutMs", config.get("timeoutMs", 10000)) / 1000
        self._connect_timeout = config.get("connectTimeoutMs", config.get("timeoutMs", 5000)) / 1000

    async def connect(self):
        async with self._lock:
            if not self.is_connected:
                await self._close()
                await self._open()
            return True

    async def disconnect(self):
        async with self._lock:
            await self._close()

    async def _transaction(self, data=None, read=None, *args):
        async with self._lock:
            try:
                if data is not None:
                    if not self.is_connected:
                        raise ConnectionError("Not connected")
                    await asyncio.wait_for(self._write(data), self._write_timeout)
                if read is not None:
                    return await asyncio.wait_for(read(*args), self._read_timeout)
                return True
            except BaseException:
                await self._close()
                raise

    async def send(self, data: bytes) -> bool:
        return await self._transaction(bytes(data))

    async def receive(self) -> bytes:
        return await self._transaction(None, self._receive)

    async def send_and_receive(self, data: bytes) -> bytes:
        return await self._transaction(bytes(data), self._receive)


class _FramedChannel(_Channel):
    def __init__(self, config):
        super().__init__(config)
        self._buffer = bytearray()

    async def _receive(self):
        if not self._buffer:
            return await self._chunk()
        return self._take(len(self._buffer))

    def _take(self, count):
        data = bytes(self._buffer[:count])
        del self._buffer[:count]
        return data

    async def _frame(self, limit, delimiter):
        start = 0
        while True:
            if delimiter:
                found = self._buffer.find(delimiter, start, limit)
                if found != -1:
                    return self._take(found + len(delimiter))
                start = max(0, len(self._buffer) - len(delimiter) + 1)
            if len(self._buffer) >= limit:
                if delimiter:
                    raise ValueError("Frame exceeds max_length")
                return self._take(limit)
            self._buffer.extend(await self._chunk())

    async def read_exact(self, length: int) -> bytes:
        return await self.send_and_read_exact(None, length)

    async def send_and_read_exact(self, data: bytes | None, length: int) -> bytes:
        if type(length) is not int or length < 1:
            raise ValueError("Expected positive frame length")
        return await self._transaction(data, self._frame, length, None)

    async def read_until(self, delimiter: bytes | int, max_length: int = _MAX_FRAME) -> bytes:
        return await self.send_and_read_until(None, delimiter, max_length)

    async def send_and_read_until(self, data: bytes | None, delimiter: bytes | int,
                                  max_length: int = _MAX_FRAME) -> bytes:
        delimiter = bytes([delimiter]) if isinstance(delimiter, int) else bytes(delimiter)
        if not delimiter or type(max_length) is not int or max_length < len(delimiter):
            raise ValueError("Invalid delimiter or max_length")
        return await self._transaction(data, self._frame, max_length, delimiter)


class TcpCommunication(_FramedChannel):
    _writer = _reader = None

    @property
    def is_connected(self):
        return bool(self._writer and not self._writer.is_closing() and not self._reader.at_eof())

    async def _open(self):
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.config["host"], self.config["port"]), self._connect_timeout)

    async def _write(self, data):
        self._writer.write(data)
        await self._writer.drain()

    async def _chunk(self):
        if self._reader is None:
            raise ConnectionError("TCP not connected")
        data = await self._reader.read(8192)
        if not data:
            raise EOFError("TCP peer closed the connection")
        return data

    async def _close(self):
        self._buffer.clear()
        if self._writer:
            self._writer.close()
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(self._writer.wait_closed(), self._write_timeout)
            self._writer = self._reader = None


class SerialCommunication(_FramedChannel):
    _port = None

    @property
    def is_connected(self):
        return bool(self._port and self._port.is_open)

    async def _open(self):
        import serial  # optional dependency; preflight never imports a hardware backend

        c = self.config
        flow = _key(c.get("flowControl", "none"))
        self.encoding = ENCODINGS[_key(c.get("encoding", "utf-8"))]
        self._port = serial.serial_for_url(
            c.get("serialPort", c.get("port")), do_not_open=True,
            baudrate=c.get("baudRate", 9600), bytesize=c.get("dataBits", 8),
            parity=PARITY[_key(c.get("parity", "none"))], stopbits=c.get("stopBits", 1),
            timeout=min(self._read_timeout, .05), write_timeout=self._write_timeout,
            xonxoff=flow in SOFTWARE, rtscts=flow in HARDWARE)
        self._port.dtr = c.get("dtrEnable", False)
        self._port.rts = c.get("rtsEnable", False)
        await asyncio.to_thread(self._port.open)

    async def _write(self, data):
        if self.config.get("discardInputBeforeWrite", False):
            self._buffer.clear()
            await asyncio.to_thread(self._port.reset_input_buffer)
        if await asyncio.to_thread(self._port.write, data) != len(data):
            raise OSError("Incomplete serial write")

    async def _chunk(self):
        if not self.is_connected:
            raise ConnectionError("Serial port not open")
        port = self._port

        def read():
            return port.read(min(port.in_waiting or 1, 8192))

        while True:
            data = await asyncio.to_thread(read)
            if data:
                return data

    async def _close(self):
        self._buffer.clear()
        if self._port:
            await asyncio.to_thread(self._port.close)
            self._port = None

    async def send_command(self, command: str) -> bool:
        return await self.send(command.encode(self.encoding))

    async def receive_response(self) -> str:
        return (await self.receive()).decode(self.encoding)

    async def send_and_receive_string(self, command: str) -> str:
        return (await self.send_and_receive(command.encode(self.encoding))).decode(self.encoding)


class ProcessCommunication(_Channel):
    """Legacy adapter frames: little-endian signed length plus opaque payload."""
    _MAX_SIZE = 64 * 1024 * 1024
    _process = None
    stderr_tail = b""

    @property
    def is_connected(self):
        return self._process is not None and self._process.returncode is None

    async def _open(self):
        c = self.config
        pipe = asyncio.subprocess.PIPE
        self._process = await asyncio.wait_for(asyncio.create_subprocess_exec(
            c["executable"], *c.get("arguments", []), stdin=pipe, stdout=pipe, stderr=pipe,
            cwd=c.get("workingDirectory") or None,
            env={**os.environ, **c.get("environment", {})}), self._connect_timeout)
        self.stderr_tail = b""
        self._stderr_task = asyncio.create_task(self._drain(self._process.stderr))

    async def _drain(self, stream):
        while chunk := await stream.read(4096):
            self.stderr_tail = (self.stderr_tail + chunk)[-16384:]

    async def _write(self, data):
        if len(data) > self._MAX_SIZE:
            raise ValueError("Adapter request too large")
        stdin = self._process.stdin
        stdin.write(struct.pack("<i", len(data)))
        stdin.write(data)
        await stdin.drain()

    async def _receive(self):
        if self._process is None:
            raise ConnectionError("Adapter not connected")
        stdout = self._process.stdout
        size, = struct.unpack("<i", await stdout.readexactly(4))
        if not 0 <= size <= self._MAX_SIZE:
            raise ValueError(f"Invalid adapter frame length: {size}")
        return await stdout.readexactly(size)

    async def _close(self):
        process, self._process = self._process, None
        if process is None:
            return
        process.stdin.close()
        timeout = self.config.get("shutdownTimeoutMs", 5000) / 1000
        try:
            await asyncio.wait_for(process.wait(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await asyncio.wait_for(process.wait(), 2)
        finally:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stderr_task, 1)
