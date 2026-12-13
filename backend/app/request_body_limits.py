"""Bounded request-body handling for local analysis endpoints."""

from collections.abc import Callable
import json
from typing import Any

from app.services.resource_limiter import MediaResourceLimiter


MAX_HIGHLIGHT_REQUEST_BODY_BYTES = 32 * 1024 * 1024
MAX_SMALL_API_REQUEST_BODY_BYTES = 1 * 1024 * 1024
HIGHLIGHT_ANALYSIS_CONCURRENCY = 1


class HighlightRequestBodyLimitMiddleware:
    """Read and cap highlight requests before FastAPI decodes their JSON bodies."""

    def __init__(
        self,
        app: Callable[..., Any],
        max_bytes: int = MAX_HIGHLIGHT_REQUEST_BODY_BYTES,
        limiter: MediaResourceLimiter | None = None,
        paths: tuple[str, ...] = ("/video/highlights",),
        limiter_paths: tuple[str, ...] = ("/video/highlights",),
        path_limits: dict[str, int] | None = None,
    ) -> None:
        if max_bytes < 1:
            raise ValueError("Request-body limit must be positive.")
        self.app = app
        self.max_bytes = max_bytes
        self.limiter = limiter or MediaResourceLimiter(HIGHLIGHT_ANALYSIS_CONCURRENCY)
        self.paths = frozenset(paths)
        self.limiter_paths = frozenset(limiter_paths)
        self.path_limits = dict(path_limits or {})
        if any(path not in self.paths or limit < 1 for path, limit in self.path_limits.items()):
            raise ValueError("Path-specific request limits must target a configured path and be positive.")

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in self.paths
        ):
            await self.app(scope, receive, send)
            return

        if scope.get("path") not in self.limiter_paths:
            await self._receive_and_dispatch(scope, receive, send)
            return

        with self.limiter.try_acquire() as acquired:
            if not acquired:
                detail = (
                    "Highlight analysis is busy. Try again shortly."
                    if scope.get("path") == "/video/highlights"
                    else "Subtitle or render request processing is busy. Try again shortly."
                )
                await self._reject(send, 429, detail)
                return
            await self._receive_and_dispatch(scope, receive, send)

    async def _receive_and_dispatch(self, scope: dict, receive: Callable, send: Callable) -> None:
        path = scope.get("path")
        max_bytes = self.path_limits.get(path, self.max_bytes)
        detail = (
            "Highlight request body is too large."
            if path == "/video/highlights"
            else "Request body is too large."
        )
        if self._declared_length_exceeds_limit(scope.get("headers", []), max_bytes):
            await self._reject(send, 413, detail)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue

            chunk = message.get("body", b"")
            if len(body) + len(chunk) > max_bytes:
                await self._reject(send, 413, detail)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        buffered_body = bytes(body)
        body.clear()
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": buffered_body,
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay_receive, send)

    def _declared_length_exceeds_limit(
        self,
        headers: list[tuple[bytes, bytes]],
        max_bytes: int | None = None,
    ) -> bool:
        limit = str(self.max_bytes if max_bytes is None else max_bytes).encode("ascii")
        for name, value in headers:
            if name.lower() != b"content-length":
                continue
            for raw_length in value.split(b","):
                raw_length = raw_length.strip()
                if not raw_length or not raw_length.isdigit():
                    continue
                normalized = raw_length.lstrip(b"0") or b"0"
                if len(normalized) > len(limit) or (
                    len(normalized) == len(limit) and normalized > limit
                ):
                    return True
        return False

    @staticmethod
    async def _reject(send: Callable, status_code: int, detail: str) -> None:
        body = json.dumps({"detail": detail}, separators=(",", ":")).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body, "more_body": False})
