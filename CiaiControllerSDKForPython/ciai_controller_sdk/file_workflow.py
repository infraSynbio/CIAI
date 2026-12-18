"""Constrained file exchange for devices that publish results on disk."""
from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path


class FileWorkflow:
    def __init__(self, root_directory: str | Path):
        if not root_directory or not str(root_directory).strip():
            raise ValueError("A file root is required")
        self.root_directory = Path(root_directory).resolve()
        self.root_directory.mkdir(parents=True, exist_ok=True)

    def resolve(self, relative_path: str | Path) -> Path:
        if not relative_path or not str(relative_path).strip() or Path(relative_path).anchor:
            raise ValueError("A relative file path is required")
        path = (self.root_directory / relative_path).resolve()
        if self.root_directory not in path.parents:
            raise ValueError("Path escapes the file root")
        return path

    async def write_atomic(self, relative_path: str | Path, data: bytes) -> None:
        def write():
            target = self.resolve(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            stream = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
            temporary = Path(stream.name)
            try:
                with stream:
                    stream.write(data)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)

        await asyncio.to_thread(write)

    async def wait_for_stable_file(self, relative_path: str | Path, timeout_ms: int,
                                   stable_ms: int = 500) -> Path:
        if timeout_ms <= 0 or stable_ms < 0:
            raise ValueError("Expected positive timeout and non-negative stable period")
        clock = asyncio.get_running_loop().time
        deadline = clock() + timeout_ms / 1000
        previous = None
        since = clock()
        while clock() < deadline:
            path = self.resolve(relative_path)
            try:
                stat = await asyncio.to_thread(path.stat)
                signature = stat.st_size, stat.st_mtime_ns, stat.st_ino
            except FileNotFoundError:
                signature = None
            if signature != previous:
                previous, since = signature, clock()
            if signature is not None and clock() - since >= stable_ms / 1000 and path.is_file():
                return path
            await asyncio.sleep(min(.1, max(.005, stable_ms / 1000), max(0, deadline - clock())))
        raise asyncio.TimeoutError("Timed out waiting for a stable file")
