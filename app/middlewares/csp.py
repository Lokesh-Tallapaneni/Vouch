"""Content-Security-Policy from a directive mapping.

A route's own ``Content-Security-Policy`` header wins; ``/redoc`` relies on
that to allow its nonce'd inline style.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def render_policy(policy: Mapping[str, str | Sequence[str]]) -> str:
    """``{"img-src": ["'self'", "data:"]}`` -> ``img-src 'self' data:``."""
    segments = []
    for directive, sources in policy.items():
        values = [sources] if isinstance(sources, str) else list(sources)
        segments.append(" ".join([directive, *values]))
    return "; ".join(segments)


class CSPMiddleware:
    def __init__(self, app: ASGIApp, *, policy: Mapping[str, str | Sequence[str]]) -> None:
        if not policy:
            raise ValueError("CSPMiddleware needs at least one directive")
        self.app = app
        self.value = render_policy(policy)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("Content-Security-Policy", self.value)
            await send(message)

        await self.app(scope, receive, send_with_policy)
