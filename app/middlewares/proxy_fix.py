"""Trust the client address and scheme that the platform's proxy reports.

Render terminates TLS and forwards plain HTTP, appending one hop to
``X-Forwarded-For`` and setting ``X-Forwarded-Proto``. Without this, every
request looks like it comes from Render's edge over http: the rate limiter
would put all visitors in one bucket, and the CSRF cookie would lose its
Secure flag.

Only the right-most ``x_for`` hops are trusted -- those the proxy itself
appended. Anything further left is client-supplied and forgeable; trusting it
would let a caller pick their own rate-limit bucket.

The RFC 7239 ``Forwarded`` header is deliberately ignored. Render does not
set or strip it, so its value is whatever the client sent.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

_SCHEMES = {"http": ("http", "ws"), "https": ("https", "wss")}


def _pick_hop(value: str | None, hops: int) -> str | None:
    """The ``hops``-th entry from the right, or None if there aren't that many."""
    if not value or hops <= 0:
        return None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    return parts[-hops] if len(parts) >= hops else None


def _strip_port(host: str) -> str:
    """``[::1]:80`` -> ``::1``; ``1.2.3.4:80`` -> ``1.2.3.4``; bare IPv6 unchanged."""
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


class ProxyFix:
    def __init__(self, app: ASGIApp, *, x_for: int = 1, x_proto: int = 1) -> None:
        if x_for < 0 or x_proto < 0:
            raise ValueError("x_for and x_proto must be >= 0")
        self.app = app
        self.x_for = x_for
        self.x_proto = x_proto

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            client = _pick_hop(headers.get("x-forwarded-for"), self.x_for)
            if client:
                port = scope["client"][1] if scope.get("client") else 0
                scope["client"] = (_strip_port(client), port)
            proto = _pick_hop(headers.get("x-forwarded-proto"), self.x_proto)
            if proto and proto.lower() in _SCHEMES:
                http_scheme, ws_scheme = _SCHEMES[proto.lower()]
                scope["scheme"] = http_scheme if scope["type"] == "http" else ws_scheme
        await self.app(scope, receive, send)
