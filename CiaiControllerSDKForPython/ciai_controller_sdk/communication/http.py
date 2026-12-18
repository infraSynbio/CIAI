"""HTTP client readiness is independent of availability of the device's root path."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

import aiohttp


@dataclass(frozen=True)
class HttpResponse:
    """Buffered response; the underlying connection is already released."""
    status: int
    headers: Mapping[str, str]
    body: bytes


class HttpCommunication:
    def __init__(self, config: dict):
        self.base_url = config["baseUrl"].rstrip("/")
        self.timeout = config.get("connectTimeoutMs", config.get("timeoutMs", 5000))
        self._headers = config.get("headers", {})
        self._session = None

    @property
    def is_connected(self):
        return self._session is not None and not self._session.closed

    async def connect(self):
        if not self.is_connected:
            self._session = aiohttp.ClientSession(
                headers=self._headers, timeout=aiohttp.ClientTimeout(total=self.timeout / 1000))
        return True

    async def disconnect(self):
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def request(self, method: str, endpoint: str = "", body=None,
                      headers=None, content_type=None) -> bytes:
        return await self._request(method, endpoint, body, headers, content_type, raw=False)

    async def request_raw(self, method: str, endpoint: str = "", body=None,
                          headers=None, content_type=None) -> HttpResponse:
        return await self._request(method, endpoint, body, headers, content_type, raw=True)

    async def post_raw(self, endpoint, json_content) -> HttpResponse:
        return await self.request_raw("POST", endpoint, json_content, content_type="application/json")

    async def _request(self, method, endpoint, body, headers, content_type, raw):
        if not self.is_connected:
            raise ConnectionError("HTTP client not ready")
        url = self.base_url + ("/" + endpoint.lstrip("/") if endpoint else "")
        headers = dict(headers or {})
        if content_type:
            headers["Content-Type"] = content_type
        async with self._session.request(method, url, data=body, headers=headers,
                                         allow_redirects=False) as response:
            if raw:
                return HttpResponse(response.status, response.headers, await response.read())
            if not 200 <= response.status < 300:
                raise aiohttp.ClientResponseError(response.request_info, response.history,
                                                  status=response.status, message=response.reason,
                                                  headers=response.headers)
            return await response.read()

    async def send(self, data: bytes) -> bool:
        await self.send_and_receive(data)
        return True

    async def receive(self) -> bytes:
        return await self.request("GET")

    async def send_and_receive(self, data: bytes) -> bytes:
        return await self.request("POST", body=data, content_type="application/json")

    async def get(self, endpoint) -> str:
        return (await self.request("GET", endpoint)).decode()

    async def delete(self, endpoint) -> str:
        return (await self.request("DELETE", endpoint)).decode()

    async def post(self, endpoint, json_content) -> str:
        return (await self.request("POST", endpoint, json_content, content_type="application/json")).decode()

    async def put(self, endpoint, json_content) -> str:
        return (await self.request("PUT", endpoint, json_content, content_type="application/json")).decode()

    async def patch(self, endpoint, json_content) -> str:
        return (await self.request("PATCH", endpoint, json_content, content_type="application/json")).decode()
