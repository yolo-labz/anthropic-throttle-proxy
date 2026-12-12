"""Deterministic mock inference provider with fault injection.

The mock is the oracle of the black-box acceptance matrix: every assertion about what a
gateway did is made against what the mock saw (arrivals, concurrency, aborted streams),
never against what the gateway reports about itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import time

from aiohttp import web

MODES = {"ok", "slow", "exhausted", "rate", "auth", "hang", "stream_fail"}


class MockProvider:
    def __init__(self, name: str) -> None:
        self.name = name
        self.mode = "ok"
        self.slow_s = 1.5
        self.stream_events = 5
        self.stream_interval_s = 0.05
        self.fail_after_events = 3
        self.arrivals: list[dict] = []
        self.inflight = 0
        self.max_inflight = 0
        self.aborted = 0
        self.completed = 0
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, handler_cancellation=True)
        await self._runner.setup()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        await web.SockSite(self._runner, listener).start()
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def reset_counters(self) -> None:
        self.arrivals.clear()
        self.max_inflight = self.inflight
        self.aborted = 0
        self.completed = 0

    @staticmethod
    def _error(status: int, kind: str, message: str) -> web.Response:
        return web.json_response({"type": "error", "error": {"type": kind, "message": message}}, status=status)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        if request.method != "POST":
            return web.json_response({"mock": self.name})
        raw = await request.read()
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        credential = request.headers.get("authorization") or request.headers.get("x-api-key") or ""
        self.arrivals.append(
            {
                "t": time.monotonic(),
                "path": request.path,
                "credential": hashlib.sha256(credential.encode()).hexdigest()[:12],
                "marker": (body.get("metadata") or {}).get("marker"),
            }
        )
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            mode = self.mode
            if mode == "exhausted":
                return self._error(429, "rate_limit_error", "token plan allowance exhausted (2056)")
            if mode == "rate":
                return self._error(429, "rate_limit_error", "rate limit exceeded(TPM) (1039)")
            if mode == "auth":
                return self._error(401, "authentication_error", "invalid api key")
            if mode == "hang":
                await asyncio.sleep(3600)
            if mode == "slow":
                await asyncio.sleep(self.slow_s)
            if body.get("stream"):
                return await self._stream(request, fail=mode == "stream_fail")
            self.completed += 1
            return web.json_response(
                {
                    "type": "message",
                    "content": [{"type": "text", "text": f"{self.name} result"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            )
        except (asyncio.CancelledError, ConnectionResetError):
            self.aborted += 1
            raise
        finally:
            self.inflight -= 1

    async def _stream(self, request: web.Request, *, fail: bool) -> web.StreamResponse:
        response = web.StreamResponse(headers={"content-type": "text/event-stream", "cache-control": "no-cache"})
        await response.prepare(request)
        await response.write(b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n')
        for index in range(self.stream_events):
            if fail and index >= self.fail_after_events:
                request.transport.abort()  # upstream dies after partial delivery
                raise ConnectionResetError
            payload = {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": f"{self.name}-{index};"},
            }
            await response.write(b"event: content_block_delta\ndata: " + json.dumps(payload).encode() + b"\n\n")
            await asyncio.sleep(self.stream_interval_s)
        await response.write(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
        await response.write_eof()
        self.completed += 1
        return response
