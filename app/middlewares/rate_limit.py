"""Per-client sliding-window rate limiting, with per-path overrides.

A request to an overridden path is counted only against that path's own
budget, in its own bucket, and not against the site-wide one. Override keys
are exact paths and are checked against the app's registered routes on the
first request, so a typo fails loudly instead of silently never matching.

The client is identified by ``scope["client"]``, which ProxyFix has already
corrected to the real caller. Buckets live in process memory: each worker
counts on its own, so N workers allow up to N times the configured limit.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass

from fastapi.routing import iter_route_contexts
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

State = dict[str, float]


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int
    reset: int


class SlidingWindow:
    """Allow ``limit`` requests per ``window`` seconds.

    Approximates a true sliding window from two fixed-window counters: the
    previous window's count, weighted by how much of it still overlaps the
    last ``window`` seconds, plus the current window's count.
    """

    __slots__ = ("limit", "window")

    def __init__(self, limit: int, window: int = 60) -> None:
        if limit < 1 or window < 1:
            raise ValueError("limit and window must both be >= 1")
        self.limit = limit
        self.window = window

    def evaluate(self, state: State | None, now: float) -> tuple[RateLimitResult, State, float]:
        """Count one request. Returns the verdict, the new state and its lifetime."""
        current = int(now // self.window)
        if state is not None and state["window"] == current:
            previous, count = state["prev"], state["curr"]
        elif state is not None and state["window"] == current - 1:
            previous, count = state["curr"], 0.0
        else:
            previous, count = 0.0, 0.0

        overlap = 1 - (now % self.window) / self.window
        allowed = previous * overlap + count < self.limit
        if allowed:
            count += 1
        reset = self.window - int(now) % self.window
        result = RateLimitResult(
            allowed=allowed,
            limit=self.limit,
            remaining=max(0, int(self.limit - (previous * overlap + count))),
            retry_after=0 if allowed else max(1, reset),
            reset=reset,
        )
        return result, {"window": current, "prev": previous, "curr": count}, self.window * 2


class RateLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        strategy: SlidingWindow,
        overrides: dict[str, SlidingWindow] | None = None,
        max_keys: int = 100_000,
    ) -> None:
        self.app = app
        self.strategy = strategy
        self.overrides = dict(overrides or {})
        self.max_keys = max_keys
        self._states: dict[str, tuple[State, float]] = {}
        self._overrides_checked = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self._overrides_checked:
            self._check_overrides(scope)

        path = scope["path"]
        client = self._client_key(scope)
        override = self.overrides.get(path)
        if override is not None:
            result = self._evaluate(f"{path}\x00{client}", override)
        else:
            result = self._evaluate(client, self.strategy)

        if not result.allowed:
            response = PlainTextResponse(
                "Too Many Requests",
                status_code=429,
                headers={"Retry-After": str(result.retry_after), **_limit_headers(result)},
            )
            await response(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(_limit_headers(result))
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _check_overrides(self, scope: Scope) -> None:
        app = scope.get("app")
        routes = getattr(app, "routes", None)
        if routes is None:
            return
        # FastAPI keeps included routers as nested nodes in app.routes;
        # iter_route_contexts flattens them to their full, prefixed paths.
        known = {context.path for context in iter_route_contexts(routes)}
        unknown = sorted(path for path in self.overrides if path not in known)
        if unknown:
            raise ValueError(f"rate-limit overrides name paths with no route: {unknown}")
        self._overrides_checked = True

    def _evaluate(self, key: str, strategy: SlidingWindow) -> RateLimitResult:
        # No await between the read and the write, so concurrent requests on
        # the event loop cannot interleave here.
        now = time.time()
        entry = self._states.get(key)
        state = entry[0] if entry is not None and entry[1] > now else None
        result, new_state, ttl = strategy.evaluate(state, now)
        if key not in self._states and len(self._states) >= self.max_keys:
            self._evict(now)
        self._states[key] = (new_state, now + ttl)
        return result

    def _evict(self, now: float) -> None:
        for key in [k for k, (_, expires) in self._states.items() if expires <= now]:
            del self._states[key]
        if len(self._states) >= self.max_keys:
            del self._states[next(iter(self._states))]

    @staticmethod
    def _client_key(scope: Scope) -> str:
        client = scope.get("client")
        if client and client[0]:
            return f"host:{client[0]}"
        user_agent = Headers(scope=scope).get("user-agent", "")
        if user_agent:
            return "ua:" + hashlib.sha256(user_agent.encode("utf-8", "replace")).hexdigest()[:16]
        return f"anon:{uuid.uuid4().hex}"


def _limit_headers(result: RateLimitResult) -> dict[str, str]:
    return {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
        "X-RateLimit-Reset": str(result.reset),
    }
